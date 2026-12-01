"""Tests for the daily digest email."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from conftest import TEST_EMAIL


def _send(monkeypatch, today):
    import daily_digest, mailer, user_store as us
    sent = {}
    monkeypatch.setattr(mailer, "send_email",
                        lambda to, subj, text, html: sent.update(text=text, html=html) or True)
    user = us.UserStore.get_by_email(TEST_EMAIL)
    assert daily_digest.send_digest(user, today)
    return user, sent


def test_yesterdays_completions_listed_below(client, monkeypatch):
    import user_store as us
    from task_manager import get_archive_file, get_tasks_file, ARCHIVE_HEADER
    user = us.UserStore.get_by_email(TEST_EMAIL)
    get_tasks_file(user["id"]).write_text(
        "# Tasks\n\n## Inbox\n\n- [ ] Pay <bill> #due:2026-12-01 #id:aa0001\n")
    get_archive_file(user["id"]).write_text(ARCHIVE_HEADER
        + "- [x] Mailed card #done:2026-11-30 #id:bb0001\n"
        + "- [x] Old thing #done:2026-11-20 #id:bb0002\n")
    _, sent = _send(monkeypatch, "2026-12-01")
    h = sent["html"]
    assert "Done yesterday: 1 task" in h and "Mailed card" in h and "Old thing" not in h
    assert h.index("Pay &lt;bill&gt;") < h.index("Done yesterday")   # escaped, list first
    assert "Done yesterday (1)" in sent["text"] and "Pay <bill>" in sent["text"]


def test_no_section_when_nothing_done(client, monkeypatch):
    import user_store as us
    from task_manager import get_tasks_file
    user = us.UserStore.get_by_email(TEST_EMAIL)
    get_tasks_file(user["id"]).write_text("# Tasks\n\n## Inbox\n\n")
    _, sent = _send(monkeypatch, "2026-12-01")
    assert "Done yesterday" not in sent["html"]
    assert "Nothing due today" in sent["text"]
