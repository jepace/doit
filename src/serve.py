#!/usr/bin/env python3
"""
doit — Task manager web server (multi-user)

Usage:
  cp config.json.example config.json   # fill in settings
  python3 src/serve.py               # http://127.0.0.1:8080
"""

import functools
import logging
import logging.config
import math
import os
import re
import secrets
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

try:
    from flask import (Flask, g, abort, flash, redirect, render_template,
                       request, send_from_directory, session, url_for)
    from werkzeug.middleware.proxy_fix import ProxyFix
except ImportError:
    sys.exit("Error: flask not installed. Run: pip install flask")

sys.path.insert(0, str(Path(__file__).parent))

from config import cfg_get, cfg_bool, cfg_int
from task_manager import (read_tasks, write_tasks, get_all_contexts,
                          get_all_projects, get_tasks_file, get_archive_file,
                          append_to_archive, write_archive, DATA_DIR,
                          _write_text_atomic, sort_tasks, compute_group_headers)
from user_store import (UserStore, get_user_lock, is_valid_user_id,
                        EmailTakenError)
from mailer import (send_verification_email, send_reset_email,
                    send_account_exists_email)

REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.config.dictConfig({
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)-8s %(name)s — %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        }
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
            "stream": "ext://sys.stdout",
        }
    },
    "root": {"level": "INFO", "handlers": ["console"]},
    # Quiet down werkzeug's per-request lines — we keep auth/admin events instead
    "loggers": {
        "werkzeug": {"level": "WARNING", "propagate": True},
    },
})

log = logging.getLogger("doit")

app = Flask(__name__, template_folder="templates")

_secret_file = DATA_DIR / ".secret"
_secret = cfg_get("server", "secret")
if _secret:
    app.secret_key = _secret
elif _secret_file.exists():
    app.secret_key = _secret_file.read_text().strip()
    try:
        os.chmod(_secret_file, 0o600)
    except OSError:
        pass
else:
    _key = os.urandom(24).hex()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _secret_file.write_text(_key)
    os.chmod(_secret_file, 0o600)
    app.secret_key = _key

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=cfg_bool("server", "https"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=cfg_int("server", "session_days", 30)),
    # Cap request bodies. Without this a single authenticated request could
    # write an arbitrarily large task straight into the user's tasks.md and
    # exhaust disk — reachable by anyone, since registration is open.
    MAX_CONTENT_LENGTH=cfg_int("server", "max_request_bytes", 1_048_576),
)

# Per-field caps applied on top of MAX_CONTENT_LENGTH.
MAX_TASK_TEXT  = 2_000     # a single task line (description + inline tags)
MAX_NOTES_LEN  = 20_000    # a task's note body (legitimately multi-line)
MAX_FIELD_LEN  = 500       # due/context/priority/etc. single-value fields
MAX_BULK_IDS   = 500       # task_ids accepted in one bulk-update call

# Trust X-Forwarded-For / -Proto only when actually behind a reverse proxy;
# a directly reachable server that trusted them would let any client forge
# its IP and dodge every per-IP rate limit. Defaults to the https flag for
# backwards compatibility with existing configs (https meant "behind nginx").
if cfg_bool("server", "behind_proxy", cfg_bool("server", "https")):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# ---------------------------------------------------------------------------
# CSRF helpers
# ---------------------------------------------------------------------------

def generate_csrf() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return session["csrf_token"]


def validate_csrf() -> bool:
    session_token = session.get("csrf_token", "")
    if not session_token:
        return False
    # JSON endpoints send the token as a request header; forms send it as a field.
    if request.is_json:
        client_token = request.headers.get("X-CSRF-Token", "")
    else:
        client_token = request.form.get("_csrf_token", "")
    if not client_token:
        return False
    return secrets.compare_digest(client_token, session_token)


@app.before_request
def csrf_protect():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # Bearer-token routes never consult the session cookie, so a cross-site
    # request can't ride on the user's login — CSRF doesn't apply. Without this
    # exemption, a client that happened to also hold a browser session (or a
    # stray cookie) would be rejected for lacking a CSRF token it can't have.
    if request.path.startswith(("/api/", "/mcp")):
        return
    # No session = no authenticated user; let require_login handle the redirect.
    if not session.get("csrf_token"):
        return
    if not validate_csrf():
        abort(403)


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

_rate_limit: dict[str, list[float]] = {}
_rate_limit_lock = threading.Lock()
_RATE_LIMIT_MAX_KEYS = 10_000


def _check_rate_limit(key: str, max_requests: int, window_seconds: int) -> bool:
    """Returns True if request is allowed, False if over limit."""
    now = time.time()
    with _rate_limit_lock:
        timestamps = _rate_limit.get(key, [])
        timestamps = [t for t in timestamps if now - t < window_seconds]
        if len(timestamps) >= max_requests:
            _rate_limit[key] = timestamps
            return False
        timestamps.append(now)
        _rate_limit[key] = timestamps
        # Prune stale keys to prevent unbounded growth from spoofed IPs
        if len(_rate_limit) > _RATE_LIMIT_MAX_KEYS:
            cutoff = now - 3600
            stale = [k for k, ts in _rate_limit.items() if not ts or ts[-1] < cutoff]
            for k in stale:
                del _rate_limit[k]
        return True


def _rate_limit_peek(key: str, max_requests: int, window_seconds: int) -> bool:
    """Like _check_rate_limit() but doesn't record a hit."""
    now = time.time()
    with _rate_limit_lock:
        recent = [t for t in _rate_limit.get(key, []) if now - t < window_seconds]
        return len(recent) < max_requests


def _ip() -> str:
    # request.remote_addr is already the real client IP in both cases: when
    # behind a proxy, ProxyFix has rewritten it from X-Forwarded-For.
    return request.remote_addr or "unknown"


def _base_url() -> str:
    return cfg_get("server", "base_url", f"http://127.0.0.1:{cfg_int('server', 'port', 8080)}")


def _safe_next(url: str) -> str:
    """Return url only if it's a safe same-site relative path, else the home page.

    Must start with a single '/' and contain no backslashes: browsers normalise
    '\\' to '/', so values like '\\\\evil.com' or '/\\evil.com' would otherwise
    be treated as protocol-relative URLs and redirect off-site.
    """
    from urllib.parse import urlparse
    if not url or not url.startswith("/") or url.startswith("//"):
        return url_for("tasks")
    if "\\" in url or "\x00" in url:
        return url_for("tasks")
    parsed = urlparse(url)
    if parsed.scheme or parsed.netloc:
        return url_for("tasks")
    return url


@app.after_request
def security_headers(resp):
    """Baseline hardening headers. The UI uses inline <script>/<style> blocks,
    so the CSP allows 'unsafe-inline' for those but still pins every other
    source to 'self' and blocks framing and plugin/base-tag tricks."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", "; ".join([
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "object-src 'none'",
    ]))
    if cfg_bool("server", "https"):
        resp.headers.setdefault("Strict-Transport-Security",
                                "max-age=31536000; includeSubDomains")
    return resp


# ---------------------------------------------------------------------------
# User context
# ---------------------------------------------------------------------------

@app.before_request
def load_user():
    g.user = None
    user_id = session.get("user_id")
    if user_id:
        user = UserStore.get_user(user_id)
        # session_gen is bumped on password change/reset, 2FA enrollment and
        # email change. Sessions are signed client-side cookies with no server
        # record, so this is what lets those events log out every other
        # browser — otherwise a stolen cookie stayed valid for its full life.
        if (user and not user.get("suspended")
                and session.get("gen", 0) == user.get("session_gen", 0)):
            g.user = user
        else:
            # User deleted or suspended — clear session
            session.clear()


@app.context_processor
def inject_globals():
    # Only generate a CSRF token when a session already exists (authenticated user).
    # Avoid creating sessions (and Set-Cookie) for anonymous visitors.
    csrf_token = generate_csrf() if session.get("user_id") or session.get("csrf_token") else ""
    path   = request.path
    active = ("settings" if path.startswith("/settings")
              else "stats"  if path.startswith("/stats")
              else "admin"  if path.startswith("/admin")
              else "tasks")
    return {"current_user": g.get("user"), "csrf_token": csrf_token, "active": active}


# ---------------------------------------------------------------------------
# Auth decorators
# ---------------------------------------------------------------------------

def require_login(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not g.get("user"):
            return redirect(url_for("auth_login", next=request.full_path.rstrip("?")))
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not g.get("user"):
            return redirect(url_for("auth_login"))
        if not g.user.get("admin"):
            abort(403)
        # Any user_id taken from the URL is untrusted input that ends up in
        # filesystem paths (delete_user() calls shutil.rmtree on it), so
        # reject anything that isn't a canonical UUID before the view runs.
        target_id = kwargs.get("user_id")
        if target_id is not None and not is_valid_user_id(target_id):
            log.warning("admin: rejected malformed user_id %r from %s", target_id, _ip())
            abort(404)
        return f(*args, **kwargs)
    return decorated


@app.template_filter("who_html")
def who_html(description):
    """Escape a task description and wrap its '@Name' in a
    clickable chip. Must keep the text identical (the chip only wraps it):
    inline editing reads the cell's textContent back. Mirrors whoHTML() in JS."""
    from markupsafe import Markup, escape
    from task_manager import _WHO_AT
    text = description or ""
    m = _WHO_AT.search(text)
    if not m:
        return escape(text or "—")
    a, b = m.span(0)
    return Markup('{}<span class="who-chip" data-who="{}">{}</span>{}').format(
        text[:a], m.group(1), text[a:b], text[b:])


def _start_session(user_id: str) -> None:
    """Establish a fresh, fully-authenticated session for user_id."""
    user = UserStore.get_user(user_id) or {}
    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    session["gen"] = user.get("session_gen", 0)
    session["csrf_token"] = secrets.token_hex(32)


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(500)
def internal_error(exc):
    user_id = session.get("user_id", "anonymous")
    log.exception("500 on %s %s (user=%s)", request.method, request.path, user_id)
    return "Internal server error", 500


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if g.get("user"):
        return redirect(url_for("tasks"))
    if not cfg_bool("server", "allow_registration", True):
        return render_template("register.html", error=None, closed=True)
    error = None
    if request.method == "POST":
        ip = _ip()
        if request.form.get("website"):
            # Honeypot tripped — a bot filled in a field real browsers never
            # see or populate. Pretend it worked so the bot doesn't adapt,
            # but don't actually create anything.
            log.info("register: honeypot tripped from %s", ip)
            session["pending_email"] = request.form.get("email", "").strip()
            return redirect(url_for("verify_pending"))
        if not _check_rate_limit(f"register:{ip}", 5, 3600):
            error = "Too many registration attempts. Please try again later."
        else:
            email    = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            confirm  = request.form.get("confirm", "")
            if not email:
                error = "Email is required."
            elif not password:
                error = "Password is required."
            elif len(password) < 8:
                error = "Password must be at least 8 characters."
            elif password != confirm:
                error = "Passwords do not match."
            else:
                try:
                    user = UserStore.create_user(email, password)
                    token = UserStore.create_verify_token(user["id"])
                    base_url = _base_url()
                    ok = send_verification_email(email, token, base_url)
                    if not ok:
                        log.error("register: verification email failed for %s", email)
                    log.info("register: new account %s from %s", email, _ip())
                    session["pending_email"] = email
                    return redirect(url_for("verify_pending"))
                except EmailTakenError:
                    # Don't confirm that the address is registered — that would
                    # make this form an account-existence oracle. Respond exactly
                    # as we do on success and notify the real owner by email
                    # instead, so they aren't left waiting for a mail that a
                    # silent no-op would never send.
                    log.info("register: duplicate email attempt for %s from %s", email, _ip())
                    send_account_exists_email(email, _base_url())
                    session["pending_email"] = email
                    return redirect(url_for("verify_pending"))
                except ValueError as exc:
                    # Malformed email / weak password — describes the submitted
                    # input, not whether an account exists, so safe to echo.
                    log.warning("register: failed for %s from %s — %s", email, _ip(), exc)
                    error = str(exc)
    return render_template("register.html", error=error)


@app.route("/auth/verify/pending")
def verify_pending():
    email = session.get("pending_email") or request.args.get("email", "")
    return render_template("verify_pending.html", email=email)


@app.route("/auth/verify/<token>")
def auth_verify(token):
    user = UserStore.consume_verify_token(token)
    if user is None:
        log.warning("verify: invalid or expired token used")
        return render_template("verify_pending.html", email="",
                               error="This verification link is invalid or has expired.")
    log.info("verify: email verified for %s", user.get("email"))
    session.pop("pending_email", None)
    if user.get("totp_secret"):
        # A verify link proves control of the mailbox, not the second factor.
        # (2FA accounts get here after an email change.) Make them sign in.
        flash("Your email has been verified. Please sign in.")
        return redirect(url_for("auth_login"))
    _start_session(user["id"])
    flash("Your email has been verified. Welcome!")
    return redirect(url_for("tasks"))


@app.route("/auth/resend-verify", methods=["POST"])
def auth_resend_verify():
    email = request.form.get("email", "").strip() or session.get("pending_email", "")
    ip = _ip()
    if email and _check_rate_limit(f"resend:{ip}", 3, 3600) and _check_rate_limit(f"resend:{email}", 3, 3600):
        user = UserStore.get_by_email(email)
        if user and not user.get("verified"):
            token = UserStore.create_verify_token(user["id"])
            base_url = _base_url()
            ok = send_verification_email(email, token, base_url)
            if not ok:
                log.error("resend-verify: email send failed for %s", email)
    session["pending_email"] = email
    return redirect(url_for("verify_pending"))


@app.route("/auth/login", methods=["GET", "POST"])
def auth_login():
    if g.get("user"):
        return redirect(url_for("tasks"))
    error = None
    if request.method == "POST":
        ip = _ip()
        if not _check_rate_limit(f"login:{ip}", 10, 300):
            log.warning("login: rate limit hit from %s", ip)
            error = "Too many login attempts. Please try again later."
        else:
            email    = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            if not email or not password:
                # Blank submissions (bots, autofill) aren't password guesses:
                # don't run auth, count a failure, or log a "login failed".
                return render_template("login.html", error="Enter your email and password.",
                                       next=request.args.get("next", ""))
            # Per-(account, IP) failure budget: stops one attacker guessing a
            # given account without letting them lock its real owner out.
            fail_key = f"loginfail:{email.lower()}:{ip}"
            if not _rate_limit_peek(fail_key, 5, 900):
                log.warning("login: per-account rate limit hit for %s from %s", email, ip)
                return render_template("login.html", error="Too many login attempts. Please try again later.",
                                       next=request.args.get("next", ""))
            user, err = UserStore.authenticate(email, password)
            if not user and err == UserStore.GENERIC_AUTH_ERROR:
                _check_rate_limit(fail_key, 5, 900)
            if user:
                log.info("login: success for %s from %s", email, ip)
                next_url = _safe_next(request.form.get("next") or request.args.get("next", ""))
                if user.get("totp_secret"):
                    session.clear()
                    session["pending_2fa_user_id"] = user["id"]
                    session["pending_2fa_next"] = next_url
                    return redirect(url_for("auth_2fa"))
                _start_session(user["id"])
                return redirect(next_url)
            elif err == "Please verify your email address before signing in.":
                # Don't auto-resend here — that would allow email-bombing unverified
                # accounts via the login form. Direct to the verify page where the
                # user can request a resend with proper rate limiting.
                session["pending_email"] = email
                return redirect(url_for("verify_pending"))
            log.warning("login: failed for %s from %s — %s", email, ip, err)
            error = err
    return render_template("login.html", error=error,
                           next=request.args.get("next", ""))


@app.route("/auth/2fa", methods=["GET", "POST"])
def auth_2fa():
    user_id = session.get("pending_2fa_user_id")
    if not user_id:
        return redirect(url_for("auth_login"))
    error = None
    if request.method == "POST":
        # A TOTP code is only 6 digits and pyotp accepts a +/-1 step window,
        # so without a limit an attacker holding a stolen password could grind
        # the code space. Throttle per-account and per-IP.
        if (not _check_rate_limit(f"2fa:{user_id}", 10, 300)
                or not _check_rate_limit(f"2fa:{_ip()}", 20, 300)):
            log.warning("2fa: rate limit hit for user %s from %s", user_id, _ip())
            return render_template(
                "2fa.html", error="Too many attempts. Please wait and try again.")
        if UserStore.is_locked(user_id):
            return render_template(
                "2fa.html", error="Too many attempts. Please wait and try again.")
        code = request.form.get("code", "").strip()
        if UserStore.verify_totp(user_id, code):
            UserStore.clear_failed_totp(user_id)
            next_url = session.get("pending_2fa_next") or url_for("tasks")
            _start_session(user_id)
            return redirect(next_url)
        UserStore.record_failed_totp(user_id)
        log.warning("2fa: invalid code for user %s from %s", user_id, _ip())
        error = "Invalid code — try again."
    return render_template("2fa.html", error=error)


@app.route("/auth/2fa/setup", methods=["GET", "POST"])
@require_login
def auth_2fa_setup():
    import pyotp
    user = g.user
    error = None
    # The secret is generated server-side and held in the session for the
    # duration of enrollment. It must NOT be taken from the request: a link
    # like /auth/2fa/setup?secret=<attacker's secret> would otherwise let an
    # attacker enroll a shared secret they also hold, so the victim's "second
    # factor" would no longer be exclusively theirs.
    secret = session.get("pending_totp_secret")
    if not secret:
        secret = UserStore.generate_totp_secret()
        session["pending_totp_secret"] = secret
    if request.method == "POST":
        code = request.form.get("code", "").strip()
        totp = pyotp.TOTP(secret)
        if totp.verify(code.replace(" ", ""), valid_window=1):
            UserStore.enable_totp(user["id"], secret)  # also logs out other sessions
            _start_session(user["id"])
            log.info("2fa: enabled for %s", user["email"])
            return redirect(url_for("settings") + "?2fa=enabled")
        error = "Code didn't match — please try again."
    issuer = "DoIt"
    uri = pyotp.TOTP(secret).provisioning_uri(name=user["email"], issuer_name=issuer)
    import segno, io
    buf = io.BytesIO()
    segno.make(uri, error='m').save(buf, kind='svg', xmldecl=False, nl=False,
                                    border=2, scale=4)
    qr_svg = buf.getvalue().decode()
    return render_template("2fa_setup.html", secret=secret, uri=uri, qr_svg=qr_svg, error=error)


@app.route("/auth/2fa/disable", methods=["POST"])
@require_login
def auth_2fa_disable():
    if not validate_csrf():
        return "CSRF check failed", 403
    if not UserStore.check_password(g.user["id"], request.form.get("current_password", "")):
        return redirect(url_for("settings") + "?2fa=badpw")
    UserStore.disable_totp(g.user["id"])
    log.info("2fa: disabled for %s", g.user["email"])
    return redirect(url_for("settings") + "?2fa=disabled")


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    user = g.get("user")
    if user:
        log.info("logout: %s from %s", user.get("email"), _ip())
    session.clear()
    return redirect(url_for("auth_login"))


@app.route("/auth/forgot", methods=["GET", "POST"])
def auth_forgot():
    submitted = False
    if request.method == "POST":
        ip = _ip()
        if _check_rate_limit(f"forgot:{ip}", 3, 3600):
            email = request.form.get("email", "").strip()
            if email:
                token, user = UserStore.create_reset_token(email)
                if token and user:
                    log.info("password-reset: token issued for %s from %s", email, ip)
                    base_url = _base_url()
                    ok = send_reset_email(email, token, base_url)
                    if not ok:
                        log.error("password-reset: email send failed for %s", email)
        else:
            log.warning("password-reset: rate limit hit from %s", ip)
        # Always show success to avoid enumeration
        submitted = True
    return render_template("forgot_password.html", submitted=submitted)


@app.route("/auth/reset/<token>", methods=["GET", "POST"])
def auth_reset(token):
    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm  = request.form.get("confirm", "")
        if not password:
            error = "Password is required."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            ok = UserStore.consume_reset_token(token, password)
            if ok:
                log.info("password-reset: password changed via token from %s", _ip())
                flash("Password reset successfully. Please sign in.")
                return redirect(url_for("auth_login"))
            log.warning("password-reset: invalid or expired token used from %s", _ip())
            error = "This reset link is invalid or has expired."
    return render_template("reset_password.html", token=token, error=error)


# ---------------------------------------------------------------------------
# Task helpers
# ---------------------------------------------------------------------------

def _get_tasks_file():
    return get_tasks_file(g.user["id"])


def _get_archive_file():
    return get_archive_file(g.user["id"])


def _find_task_by_id(tasks_list: list, task_id: str):
    """Look up a task by its stable #id tag."""
    return next((t for t in tasks_list if t.id == task_id), None)


def _load_for_edit(task_id: str):
    """Locate a task across the active and archive files.

    Returns (task, task_list, in_archive). The active file is checked first so
    that ordinary edits never pay the cost of parsing the archive — only an
    operation on an already-completed task reads archive.md.
    """
    tasks_list = read_tasks(_get_tasks_file())
    task = _find_task_by_id(tasks_list, task_id)
    if task is not None:
        return task, tasks_list, False
    archived = read_tasks(_get_archive_file())
    task = _find_task_by_id(archived, task_id)
    if task is not None:
        return task, archived, True
    return None, tasks_list, False


def _clean_line(value: str, limit: int = MAX_TASK_TEXT) -> str:
    """Collapse a value to a single trimmed, length-capped line.

    tasks.md is line-oriented: a newline inside a task description would let
    the caller forge extra task lines or a bogus '## Archive' section header
    on write, corrupting the structure of their own file. Control characters
    are dropped for the same reason.
    """
    if not isinstance(value, str):
        return ""
    value = value.replace("\r", " ").replace("\n", " ")
    value = "".join(ch for ch in value if ch == "\t" or ord(ch) >= 0x20)
    return value.strip()[:limit]


def _clean_notes(value: str, limit: int = MAX_NOTES_LEN) -> str:
    """Cap a note body. Newlines are preserved — notes are legitimately
    multi-line and write_tasks() indents every note line, so they can't be
    mistaken for task lines or section headers when read back."""
    if not isinstance(value, str):
        return ""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 0x20)
    return value[:limit]


def _add_task(text: str, section: str = "Inbox") -> None:
    from task_manager import insert_task_line
    insert_task_line(_get_tasks_file(), text, section)


# ---------------------------------------------------------------------------
# Task routes
# ---------------------------------------------------------------------------

@app.route("/tasks")
def tasks_legacy():
    # Old bookmarks/links — redirect to the canonical root URL.
    return redirect(url_for("tasks"))


@app.route("/favicon.ico")
def favicon():
    # Browsers auto-request /favicon.ico on every page (even ones whose
    # template lacks an explicit <link rel="icon">), so serve it here to
    # keep the tab icon from disappearing on standalone pages like print.
    return send_from_directory(app.static_folder, "favicon.svg",
                               mimetype="image/svg+xml")


@app.route("/")
@require_login
def tasks():
    from datetime import date
    tasks_file   = _get_tasks_file()
    all_tasks    = read_tasks(tasks_file)
    # If any task is missing a stable #id, persist IDs for all tasks now so
    # that content_hash values are stable before the client stores them.
    # Without this, the first write (e.g. completing task A) assigns #id to
    # task B, changing its hash, causing a spurious 409 on the next update.
    if any(not t.id for t in all_tasks):
        with get_user_lock(g.user["id"]):
            write_tasks(all_tasks, tasks_file, archive_file=_get_archive_file())
        all_tasks = read_tasks(tasks_file)
    # Completed history lives in archive.md and is fetched on demand by
    # /tasks/archive, so it is deliberately not loaded or rendered here — it
    # used to be emitted into every page as hidden rows, twice (table + cards),
    # which made page weight grow without bound as the archive grew.
    tasks_list = [t for t in all_tasks if t.section != "Archive"]
    prefs      = UserStore.get_prefs(g.user["id"])
    tasks_list = sort_tasks(tasks_list, prefs)
    # Pre-compute group headers server-side so they render in the initial
    # HTML instead of being inserted by JS a beat after the list first paints
    # (that gap was a visible "list redraws" flash). The client's JS still
    # recomputes on any interactive change (sort click, filter, completion) —
    # this only covers the common "nothing's changed since last save" load.
    group_headers = compute_group_headers(
        tasks_list, prefs.get("sort_col", "due"), prefs.get("sort_dir", "asc"),
        date.today().isoformat())
    return render_template("tasks_view.html", tasks=tasks_list,
                           prefs=prefs,
                           group_headers=group_headers,
                           all_contexts=get_all_contexts(tasks_file),
                           all_projects=get_all_projects(tasks_file))


@app.route("/tasks/archive")
@require_login
def tasks_archive():
    """Completed history, fetched on demand by the 'Show completed' toggle.

    Newest first: archive.md is append-ordered (oldest first) because appending
    is what keeps completion cheap, so the ordering is applied here instead.
    """
    archived = read_tasks(_get_archive_file())
    archived.sort(key=lambda t: (t.tags.get("#done") or "", t.description or ""),
                  reverse=True)
    return {"ok": True, "tasks": [{
        "id":           t.id,
        "content_hash": t.content_hash,
        "description":  t.description,
        "due":          t.due,
        "priority":     t.priority,
        "context":      t.context,
        "recurrence":   t.recurrence,
        "start":        t.start,
        "notes":        t.notes,
        "done":         t.tags.get("#done"),
    } for t in archived]}


@app.route("/stats")
@require_login
def stats_page():
    from datetime import date
    from stats import compute_stats
    from task_manager import read_history, HISTORY_NAME
    data = compute_stats(read_tasks(_get_tasks_file()),
                         read_tasks(_get_archive_file()), date.today(),
                         read_history(_get_tasks_file().parent / HISTORY_NAME))
    return render_template("stats.html", s=data)


@app.route("/tasks/print")
@require_login
def tasks_print():
    from datetime import date
    tasks_file = _get_tasks_file()
    all_tasks  = read_tasks(tasks_file)
    today      = date.today().isoformat()
    printable  = [t for t in all_tasks
                  if t.section != "Archive"
                  and not t.complete
                  and t.due and t.due <= today]
    prefs = UserStore.get_prefs(g.user["id"])
    # Query params carry the live localStorage sort state (set by the print link JS).
    # Fall back to saved prefs if absent.
    def qp(key, fallback): return request.args.get(key) or prefs.get(fallback, "")
    sort_prefs = {
        "sort_col":  qp("sc",  "sort_col")  or "due",
        "sort_dir":  qp("sd",  "sort_dir")  or "asc",
        "sort_col2": qp("sc2", "sort_col2"),
        "sort_dir2": qp("sd2", "sort_dir2") or "asc",
        "sort_col3": qp("sc3", "sort_col3"),
        "sort_dir3": qp("sd3", "sort_dir3") or "asc",
    }
    printable = sort_tasks(printable, sort_prefs)

    # Letter page: 11in − 4cm margins ≈ 933px content. Header ≈ 46px.
    # Each row = 28px → ~30 rows fit on page 1, ~32 on subsequent pages
    # (no header). Round up to an EVEN number of pages so the back side of
    # every sheet is lined too (handy for double-sided printing).
    FIRST_PAGE = 30
    FULL_PAGE  = 31  # 32 rows minus 1 for the "Do It!" header on pages 2+
    n = len(printable)
    if n <= FIRST_PAGE:
        pages = 1
    else:
        pages = 1 + math.ceil((n - FIRST_PAGE) / FULL_PAGE)
    if pages % 2 == 1:
        pages += 1
    capacity = FIRST_PAGE + (pages - 1) * FULL_PAGE
    blank_rows = capacity - n

    return render_template("print.html", tasks=printable,
                           today=today, active="tasks",
                           blank_rows=blank_rows,
                           first_page=FIRST_PAGE, full_page=FULL_PAGE)


@app.route("/tasks/add", methods=["POST"])
@require_login
def tasks_add():
    data    = request.get_json(silent=True) or {}
    text    = _clean_line(data.get("text") or "")
    section = _clean_line(data.get("section") or "Inbox", MAX_FIELD_LEN) or "Inbox"
    if not text:
        return {"error": "Empty task"}, 400
    with get_user_lock(g.user["id"]):
        _add_task(text, section)
    return {"ok": True}


@app.route("/api/quick-add", methods=["POST"])
def api_quick_add():
    """Token-authenticated, no-session endpoint for adding a task with no
    details beyond a due date of today — built for Siri Shortcuts (or any
    other automation) rather than the logged-in browser UI. Not covered by
    the CSRF check (no session cookie is involved), and not by @require_login
    (auth is the bearer token, not the session)."""
    if not _check_rate_limit(f"quickadd:{_ip()}", max_requests=30, window_seconds=60):
        return {"error": "Too many requests"}, 429

    data = request.get_json(silent=True) or {}

    # Accepted from the Authorization header or the request body only — never
    # the query string, which would leak the token into proxy/access logs and
    # browser history.
    auth  = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else (
        data.get("token") or request.form.get("token") or "")
    user = UserStore.get_user_by_api_token(token)
    if not user:
        return {"error": "Invalid or missing token"}, 401

    text = _clean_line(data.get("text") or request.form.get("text") or "")
    if not text:
        return {"error": "Empty task"}, 400

    from datetime import date
    today = date.today().isoformat()
    full_text = f"{text} #due:{today} #start:{today}"

    g.user = user  # _add_task()/_get_tasks_file() key off g.user, same as require_login routes
    with get_user_lock(user["id"]):
        _add_task(full_text, "Inbox")
    return {"ok": True}


@app.route("/tasks/update", methods=["POST"])
@require_login
def tasks_update():
    data      = request.get_json(silent=True) or {}
    task_id   = data.get("task_id")
    field     = data.get("field")
    raw_value = data.get("value", "")
    task_hash = data.get("task_hash", "")

    if task_id is None or field is None:
        return {"error": "missing task_id or field"}, 400

    # Notes keep their newlines (they're written as indented lines); every
    # other field becomes a single capped line so it can't forge task lines
    # or section headers inside tasks.md.
    if field == "notes":
        value = _clean_notes(raw_value)
    elif field == "description":
        value = _clean_line(raw_value)
    else:
        value = _clean_line(raw_value, MAX_FIELD_LEN)

    with get_user_lock(g.user["id"]):
        tasks_file = _get_tasks_file()
        task, tasks_list, in_archive = _load_for_edit(str(task_id))
        if task is None:
            return {"error": "task not found"}, 404

        next_task = None

        # Optimistic concurrency check: if the client sent a hash, verify the task
        # hasn't changed since the page was rendered (e.g. edit in another tab).
        if task_hash and task.content_hash != task_hash:
            log.warning("Hash conflict: task %s field=%s sent=%s have=%s",
                        task_id, field, task_hash, task.content_hash)
            return {"error": "conflict", "message": "Task has changed — please refresh."}, 409

        if field == "description":
            task.description = value
        elif field == "context":
            task.set_context(value if value else None)
        elif field == "due":
            task.set_due(value if value else None)
        elif field == "priority":
            task.set_priority(value if value else None)
        elif field == "project":
            task.set_project(value if value else None)
        elif field == "recurrence":
            task.set_recurrence(value if value else None)
        elif field == "start":
            task.set_start(value if value else None)
        elif field == "status":
            task.set_status(value if value else None)
        elif field == "notes":
            # Same uniform indent as the API, so what's typed is exactly what
            # comes back (nested indentation included).
            from task_api import _to_storage_notes
            task.set_notes(_to_storage_notes(value))
        elif field == "complete":
            if value == "true":
                task.complete_task()
                next_task = task.get_next_recurrence()
            else:
                task.reopen_task()
        else:
            return {"error": "unknown field"}, 400

        extra = []
        if next_task:
            extra.append(next_task.to_line())
            if next_task.raw_notes.strip():
                extra.extend(next_task.raw_notes.split("\n"))

        if in_archive:
            # Editing/reopening an already-archived task: rewrite archive.md,
            # moving it back into tasks.md first if it's no longer complete.
            write_archive(tasks_list, _get_archive_file(), tasks_file)
            if extra:
                from task_manager import append_to_tasks
                append_to_tasks(extra, tasks_file)
        else:
            write_tasks(tasks_list, tasks_file,
                        extra_lines=extra if extra else None,
                        archive_file=_get_archive_file())

    result = {"ok": True, "new_hash": task.content_hash}
    if next_task:
        result["next_task"] = {
            "id":           next_task.id,
            "content_hash": next_task.content_hash,
            "description":  next_task.description,
            "due":          next_task.due,
            "priority":     next_task.priority,
            "context":      next_task.context,
            "recurrence":   next_task.recurrence,
            "start":        next_task.start,
            "notes":        next_task.notes,
        }
    return result


@app.route("/tasks/bulk-update", methods=["POST"])
@require_login
def tasks_bulk_update():
    data        = request.get_json(silent=True) or {}
    action      = data.get("action")
    task_ids    = data.get("task_ids", [])
    value       = _clean_line(data.get("value", ""), MAX_FIELD_LEN)
    task_hashes = data.get("task_hashes", {})  # {task_id (str): hash}

    if action is None:
        return {"error": "missing action"}, 400
    if not isinstance(task_ids, list) or len(task_ids) > MAX_BULK_IDS:
        return {"error": "bad task_ids"}, 400
    if not isinstance(task_hashes, dict):
        return {"error": "bad task_hashes"}, 400

    if action not in ("delete", "set-priority", "set-context", "set-due", "set-project"):
        return {"error": "unknown action"}, 400

    with get_user_lock(g.user["id"]):
        tasks_file   = _get_tasks_file()
        archive_file = _get_archive_file()
        tasks_list   = read_tasks(tasks_file)
        wanted       = {str(tid) for tid in task_ids}

        # Only parse archive.md when some target isn't among the active tasks —
        # bulk actions on active tasks shouldn't pay for the whole history.
        active_ids   = {t.id for t in tasks_list}
        archive_list = read_tasks(archive_file) if (wanted - active_ids) else None

        def _apply(task):
            if action == "set-priority":
                task.set_priority(value if value else None)
            elif action == "set-context":
                task.set_context(value if value else None)
            elif action == "set-due":
                task.set_due(value if value else None)
            elif action == "set-project":
                task.set_project(value if value else None)

        # Optimistic concurrency: verify all affected tasks haven't changed.
        if task_hashes:
            for task_id in task_ids:
                task = (_find_task_by_id(tasks_list, str(task_id))
                        or (_find_task_by_id(archive_list, str(task_id))
                            if archive_list else None))
                expected = task_hashes.get(str(task_id))
                if task and expected and task.content_hash != expected:
                    return {"error": "conflict",
                            "message": "One or more tasks changed — please refresh."}, 409

        if action == "delete":
            tasks_list = [t for t in tasks_list if t.id not in wanted]
            if archive_list is not None:
                archive_list = [t for t in archive_list if t.id not in wanted]
        else:
            for task_id in task_ids:
                task = _find_task_by_id(tasks_list, str(task_id))
                if task is None and archive_list:
                    task = _find_task_by_id(archive_list, str(task_id))
                if task is not None:
                    _apply(task)

        # An archived task that isn't marked complete belongs in tasks.md. Pass
        # it to write_tasks() as extra lines and write tasks.md first
        # (destination before source) — write_archive(..., tasks_file) would
        # append it to tasks.md only for write_tasks() to then overwrite
        # tasks.md from the stale list, losing it from both files.
        moved = []
        if archive_list is not None:
            from task_manager import _render_task_lines
            for t in archive_list:
                if not t.complete:
                    moved.extend(_render_task_lines(t))
            archive_list = [t for t in archive_list if t.complete]
        write_tasks(tasks_list, tasks_file, extra_lines=moved or None,
                    archive_file=archive_file)
        if archive_list is not None:
            write_archive(archive_list, archive_file)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------

@app.route("/settings", methods=["GET", "POST"])
@require_login
def settings():
    user   = g.user
    errors = {}
    success = request.args.get("saved") == "1"
    base_url = _base_url()

    if request.method == "POST":
        action = request.form.get("action")

        if action == "prefs":
            UserStore.save_prefs(
                user["id"],
                theme        = request.form.get("theme",    "system"),
                font_size    = request.form.get("font_size","medium"),
                sort_col     = request.form.get("sort_col",  "due"),
                sort_dir     = request.form.get("sort_dir",  "asc"),
                sort_col2    = request.form.get("sort_col2", ""),
                sort_dir2    = request.form.get("sort_dir2", "asc"),
                sort_col3    = request.form.get("sort_col3", ""),
                sort_dir3    = request.form.get("sort_dir3", "asc"),
                daily_digest = bool(request.form.get("daily_digest")),
            )
            return redirect(url_for("settings", saved="1"))

        elif action == "email":
            new_email = request.form.get("new_email", "").strip().lower()
            if not UserStore.check_password(user["id"], request.form.get("current_password", "")):
                errors["email"] = "Current password is incorrect."
            else:
                try:
                    UserStore.change_email(user["id"], new_email)
                except ValueError as e:
                    errors["email"] = str(e)
                else:
                    UserStore.bump_session_gen(user["id"])  # log out every session
                    token = UserStore.create_verify_token(user["id"])
                    if not send_verification_email(new_email, token, base_url):
                        log.error("settings: verification email failed for %s (user %s)",
                                  new_email, user["id"])
                    session.clear()
                    return redirect(url_for("verify_pending", email=new_email))

        elif action == "password":
            current_pw = request.form.get("current_password", "")
            new_pw     = request.form.get("new_password", "")
            confirm_pw = request.form.get("confirm_password", "")
            if new_pw != confirm_pw:
                errors["password"] = "New passwords do not match."
            else:
                ok, msg = UserStore.change_password(user["id"], current_pw, new_pw)
                if ok:
                    _start_session(user["id"])  # keep this browser; others are logged out
                    return redirect(url_for("settings", saved="1"))
                else:
                    errors["password"] = msg

        elif action == "api_token_generate":
            # Rendered directly (not redirected) so the plaintext token is
            # shown exactly once — it's never stored or shown again after this.
            new_token = UserStore.create_api_token(user["id"])
            user  = UserStore.get_user(user["id"])
            prefs = UserStore.get_prefs(user["id"])
            return render_template("settings.html", user=user, prefs=prefs,
                                   errors=errors, success=False, base_url=base_url,
                                   api_token_plain=new_token)

        elif action == "api_token_revoke":
            UserStore.revoke_api_token(user["id"])
            return redirect(url_for("settings", saved="1"))

        elif action == "agent_token_create":
            scopes = [s for s in ("read", "write", "delete") if request.form.get(f"scope_{s}")]
            try:
                plain, record = UserStore.create_agent_token(
                    user["id"], request.form.get("token_name", ""), scopes)
            except ValueError as e:
                errors["agent"] = str(e)
            else:
                log.info("agent-token: %s created %s %s", user["email"], record["id"], scopes)
                # Rendered (not redirected) so the plaintext is shown exactly once.
                return render_template(
                    "settings.html", user=user, prefs=UserStore.get_prefs(user["id"]),
                    errors=errors, success=False, base_url=base_url,
                    agent_tokens=UserStore.list_agent_tokens(user["id"]),
                    new_agent_token=plain, new_agent_record=record)

        elif action == "agent_token_revoke":
            token_id = request.form.get("token_id", "")
            if UserStore.revoke_agent_token(user["id"], token_id):
                log.info("agent-token: %s revoked %s", user["email"], token_id)
            return redirect(url_for("settings", saved="1") + "#agents")

    prefs = UserStore.get_prefs(user["id"])
    return render_template("settings.html", user=user, prefs=prefs,
                           errors=errors, success=success, base_url=base_url,
                           agent_tokens=UserStore.list_agent_tokens(user["id"]))


@app.route("/settings/export")
@require_login
def settings_export():
    """Download your own data as a zip: active tasks, completed archive, the
    postponement history and display preferences. profile.json is left out on
    purpose — it holds the password hash, 2FA secret and token hashes."""
    import io, zipfile
    from datetime import date
    from flask import send_file
    user_dir = _get_tasks_file().parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("tasks.md", "archive.md", "history.jsonl", "preferences.json"):
            f = user_dir / name
            if f.is_file():
                z.write(f, arcname=name)
    buf.seek(0)
    log.info("export: %s downloaded their data", g.user["email"])
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=f"doit-export-{date.today().isoformat()}.zip")


@app.route("/admin")
@require_admin
def admin_index():
    return redirect(url_for("admin_users"))


@app.route("/admin/users")
@require_admin
def admin_users():
    users = UserStore.list_users()
    # Add task count to each user dict for display
    for u in users:
        u["_task_count"] = UserStore.get_task_count(u["id"])
    users.sort(key=lambda u: u.get("created_at", ""))
    return render_template("admin.html", users=users)


@app.route("/admin/users/<user_id>/suspend", methods=["POST"])
@require_admin
def admin_suspend(user_id):
    user = UserStore.get_user(user_id)
    if user:
        new_state = not user.get("suspended", False)
        UserStore.suspend_user(user_id, new_state)
        action = "suspended" if new_state else "unsuspended"
        log.info("admin: %s %s %s", g.user["email"], action, user["email"])
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/delete", methods=["POST"])
@require_admin
def admin_delete(user_id):
    if request.args.get("confirm") == "yes":
        # Cannot delete self
        if user_id != g.user["id"]:
            target = UserStore.get_user(user_id)
            UserStore.delete_user(user_id)
            log.info("admin: %s deleted user %s", g.user["email"],
                     target["email"] if target else user_id)
    return redirect(url_for("admin_users"))


@app.route("/admin/users/bulk-delete-unverified", methods=["POST"])
@require_admin
def admin_bulk_delete_unverified():
    """One-click cleanup for a batch of bot/scanner sign-ups: removes every
    unverified, non-admin account. Verified accounts and admins are always
    left alone, regardless of how this is called."""
    if request.args.get("confirm") != "yes":
        return redirect(url_for("admin_users"))
    targets = [u for u in UserStore.list_users()
               if not u.get("verified") and not u.get("admin") and u["id"] != g.user["id"]]
    for u in targets:
        UserStore.delete_user(u["id"])
    log.info("admin: %s bulk-deleted %d unverified account(s)", g.user["email"], len(targets))
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/toggle-admin", methods=["POST"])
@require_admin
def admin_toggle_admin(user_id):
    # Cannot demote self
    if user_id == g.user["id"]:
        return redirect(url_for("admin_users"))
    target = UserStore.get_user(user_id)
    UserStore.toggle_admin(user_id)
    if target:
        target_after = UserStore.get_user(user_id)
        new_role = "admin" if target_after and target_after.get("admin") else "user"
        log.info("admin: %s set %s role to %s", g.user["email"], target["email"], new_role)
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/resend-verify", methods=["POST"])
@require_admin
def admin_resend_verify(user_id):
    user = UserStore.get_user(user_id)
    if user and not user.get("verified"):
        token = UserStore.create_verify_token(user_id)
        base_url = _base_url()
        ok = send_verification_email(user["email"], token, base_url)
        if not ok:
            log.error("admin: resend-verify email failed for %s (user %s)", user["email"], user_id)
    return redirect(url_for("admin_users"))


# ---------------------------------------------------------------------------
# AI agent access: REST API (/api/v1) + MCP server (/mcp) — see agent_api.py
# ---------------------------------------------------------------------------

from agent_api import bp as agent_api_bp  # noqa: E402
app.register_blueprint(agent_api_bp)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    host  = cfg_get("server", "host", "127.0.0.1")
    port  = cfg_int("server", "port", 8080)
    debug = cfg_bool("server", "debug", False)

    # Ensure data dir exists
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if not UserStore.list_users():
        log.info("No users yet — register at http://%s:%s/register", host, port)

    log.info("Starting doit on http://%s:%s (debug=%s, data=%s)", host, port, debug, DATA_DIR)
    if debug:
        log.warning("debug=true: using the Werkzeug dev server — never expose this to the internet")
        app.run(host=host, port=port, debug=True)
    else:
        # Werkzeug's built-in server is for development only. waitress is a
        # pure-Python production WSGI server (no compiler needed, works on
        # FreeBSD/Windows) that buffers requests, so slow clients can't tie
        # up worker threads.
        try:
            from waitress import serve as waitress_serve
        except ImportError:
            log.warning("waitress not installed (pip install waitress) — falling back "
                        "to the Werkzeug development server, which isn't meant for production")
            app.run(host=host, port=port)
        else:
            waitress_serve(app, host=host, port=port,
                           threads=cfg_int("server", "threads", 8), ident="doit")
