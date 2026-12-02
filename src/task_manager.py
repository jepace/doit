#!/usr/bin/env python3
"""
Task manager for wiki/tasks.md. Parses, filters, and updates tasks.
"""

import calendar
import textwrap
import hashlib
import os
import re
import secrets
import sys
from pathlib import Path
from datetime import date, datetime, timedelta

sys.path.insert(0, str(Path(__file__).parent))

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR  = REPO_ROOT / "data"



def _new_id() -> str:
    """Generate a short random task ID (6 hex chars)."""
    return secrets.token_hex(3)


def get_tasks_file(user_id: str) -> Path:
    """Return the tasks.md path for the given user."""
    return DATA_DIR / user_id / "tasks.md"


def get_archive_file(user_id: str) -> Path:
    """Return the archive.md path for the given user.

    Completed history lives in its own file so that (a) it is never parsed or
    rewritten by ordinary edits to active tasks, and (b) it isn't shipped to
    the browser on every page load.
    """
    return DATA_DIR / user_id / "archive.md"


ARCHIVE_HEADER = "# Archive\n\n## Archive\n\n"


def _write_text_atomic(path: Path, content: str) -> None:
    """Write content to path via a temp file so a crash never leaves a partial write."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


class Task:
    """Represents a single task with all its metadata."""

    def __init__(self, line, line_num, raw_notes=""):
        self.line_num = line_num
        self.raw_notes = raw_notes
        self.section = None

        match = re.match(r'^(\s*)- \[([x ])\] (.+)$', line)
        if not match:
            self.indent = ""
            self.complete = False
            self.description = ""
            self.tags = {}
            return

        self.indent = match.group(1)
        self.complete = match.group(2) == 'x'
        rest = match.group(3)

        # Split description from tags
        tag_pattern = r'#\w+(?::[^\s]*)?'
        tag_matches = list(re.finditer(tag_pattern, rest))

        if tag_matches:
            self.description = rest[:tag_matches[0].start()].strip()
            tags_text = rest[tag_matches[0].start():]
        else:
            self.description = rest.strip()
            tags_text = ""

        # Parse tags — keys stored WITHOUT colon: '#p' -> 'high'
        self.tags = {}
        for m in re.finditer(tag_pattern, tags_text):
            tag_full = m.group(0)
            if ':' in tag_full:
                key, val = tag_full.split(':', 1)
                self.tags[key] = val.lstrip(':')  # strip extra colons from old corrupted data
            else:
                self.tags[tag_full] = None  # e.g. '#star': None

    def to_line(self):
        """Reconstruct markdown task line."""
        checkbox = 'x' if self.complete else ' '
        # Sort tags; put #id last so it doesn't clutter the readable part
        tags_str = ' '.join(
            f"{k}:{v}" if v is not None else k
            for k, v in sorted(self.tags.items(), key=lambda kv: (kv[0] == '#id', kv[0]))
        )
        line = f"{self.indent}- [{checkbox}] {self.description}"
        if tags_str:
            line += f" {tags_str}"
        return line

    # ── Properties — keys WITHOUT colon ──────────────────────
    @property
    def who(self):        return who_of(self.description)

    @property
    def id(self):         return self.tags.get('#id')

    @property
    def due(self):        return self.tags.get('#due')

    @property
    def priority(self):   return self.tags.get('#p')

    @property
    def context(self):    return self.tags.get('#ctx')

    @property
    def project(self):    return self.tags.get('#proj')

    @property
    def status(self):     return self.tags.get('#s')

    @property
    def recurrence(self): return self.tags.get('#rep')

    @property
    def start(self):      return self.tags.get('#start')

    @property
    def notes(self):
        # Dedent: stored note lines carry a structural indent. Stripping only
        # the outer whitespace left every line but the first indented.
        return textwrap.dedent(self.raw_notes).strip('\n').rstrip()

    # ── Setters — keys WITHOUT colon ─────────────────────────
    def _set(self, key, val):
        if val:
            self.tags[key] = val
        else:
            self.tags.pop(key, None)

    @property
    def content_hash(self) -> str:
        """Short hash of the rendered task line — used for optimistic concurrency checks."""
        return hashlib.md5(self.to_line().encode()).hexdigest()[:8]

    def set_id(self, val):         self._set('#id', val)
    def set_due(self, val):
        # Remember postponements (an open task's due date pushed later) so
        # write_tasks() can log them for the stats page. Pulling a date in, or
        # setting one for the first time, isn't a postponement.
        old = self.due
        if old and val and val > old and not self.complete:
            self.__dict__.setdefault('_postponed', []).append((old, val))
        self._set('#due', val)
    def set_priority(self, val):   self._set('#p', val)
    def set_context(self, val):    self._set('#ctx', val)
    def set_project(self, val):    self._set('#proj', val)
    def set_status(self, val):     self._set('#s', val)
    def set_recurrence(self, val): self._set('#rep', val)
    def set_start(self, val):      self._set('#start', val)
    def set_notes(self, val):      self.raw_notes = val

    def complete_task(self):
        self.complete = True
        self.tags['#done'] = datetime.now().strftime('%Y-%m-%d')

    def reopen_task(self):
        self.complete = False
        self.tags.pop('#done', None)

    def get_next_recurrence(self):
        """If task is recurring, return a new Task for the next occurrence."""
        if not self.recurrence or not self.complete:
            return None

        rep = self.recurrence.lower()

        # Weekday recurrence: e.g. "fri" or "mon,wed,fri".
        # Always relative to the completion date — advance to the next
        # occurrence of the nearest listed weekday (strictly after today).
        WEEKDAYS = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3,
                    'fri': 4, 'sat': 5, 'sun': 6}
        parts = [p.strip() for p in rep.split(',') if p.strip()]
        if parts and all(p in WEEKDAYS for p in parts):
            today = datetime.now().date()
            targets = {WEEKDAYS[p] for p in parts}
            # days ahead to the next matching weekday (1..7, never 0/today)
            ahead = min((wd - today.weekday()) % 7 or 7 for wd in targets)
            next_due = today + timedelta(days=ahead)
            return self._build_next_occurrence(next_due)

        # Parse recurrence: e.g. "1d", "1w+", "2m", etc.
        match = re.match(r'^(\d+)([dwmy])(\+?)$', rep)
        if not match:
            return None

        count = int(match.group(1))
        unit = match.group(2)
        relative = match.group(3) == '+'  # '+' means relative to completion date

        # Get base date
        if relative:
            base = datetime.now().date()
        else:
            try:
                base = datetime.fromisoformat(self.due).date() if self.due else datetime.now().date()
            except ValueError:
                base = datetime.now().date()

        # Calculate next due date
        if unit == 'd':
            next_due = base + timedelta(days=count)
        elif unit == 'w':
            next_due = base + timedelta(weeks=count)
        elif unit == 'm':
            # Month calculation
            month = base.month + count
            year = base.year
            while month > 12:
                month -= 12
                year += 1
            try:
                next_due = base.replace(year=year, month=month)
            except ValueError:  # Day doesn't exist in target month — clamp to last day
                overflow_month = month + 1
                overflow_year  = year
                if overflow_month > 12:
                    overflow_month = 1
                    overflow_year += 1
                next_due = date(overflow_year, overflow_month, 1) - timedelta(days=1)
        elif unit == 'y':
            next_due = base.replace(year=base.year + count)
        else:
            return None

        return self._build_next_occurrence(next_due)

    def _build_next_occurrence(self, next_due):
        """Create a fresh, incomplete copy of this task due on next_due."""
        next_task = Task("", -1)
        next_task.indent = self.indent
        next_task.complete = False
        next_task.description = self.description
        next_task.tags = self.tags.copy()
        next_task.tags.pop('#done', None)  # Remove done tag
        next_task.tags['#id'] = _new_id()  # Fresh identity for new occurrence
        next_task.tags['#due'] = next_due.isoformat()
        next_task.section = self.section
        next_task.raw_notes = self.raw_notes  # Preserve notes from completed task

        return next_task


def read_tasks(tasks_file: Path):
    """Read all tasks from the given tasks file."""
    if not tasks_file.exists():
        return []

    lines = tasks_file.read_text(encoding='utf-8').split('\n')
    tasks = []
    current_section = None
    i = 0

    while i < len(lines):
        line = lines[i]

        if line.startswith('##'):
            current_section = line.lstrip('#').strip()
            i += 1
            continue

        if re.match(r'^\s*- \[[x ]\]', line):
            notes_lines = []
            i += 1
            while i < len(lines):
                nxt = lines[i]
                # Only break on top-level (non-indented) task lines so that
                # indented checkboxes (subtasks) are preserved as note content.
                if re.match(r'^##', nxt) or re.match(r'^- \[[x ]\]', nxt):
                    break
                if nxt and nxt[0] in ' \t' and nxt.strip():
                    notes_lines.append(nxt)
                    i += 1
                elif not nxt.strip():
                    # A blank line is part of the notes only if more indented
                    # note text follows it — notes may contain paragraph
                    # breaks, and the writer emits those as empty lines.
                    # Ending the notes at the first blank line used to drop
                    # everything after it on the next save.
                    j = i
                    while j < len(lines) and not lines[j].strip():
                        j += 1
                    if j < len(lines) and lines[j][:1] in (' ', '\t') \
                            and not re.match(r'^##', lines[j]):
                        notes_lines.extend(lines[i:j])
                        i = j
                    else:
                        break
                else:
                    break

            task = Task(line, len(tasks), '\n'.join(notes_lines))
            task.section = current_section
            if not task.id:
                task.tags['#id'] = _new_id()  # ephemeral until next write_tasks
            tasks.append(task)
        else:
            i += 1

    return tasks


def _render_task_lines(task: 'Task') -> list[str]:
    """Render a task and its notes as a list of lines."""
    lines = [task.to_line()]
    if task.raw_notes.strip():
        for note_line in task.raw_notes.split('\n'):
            if note_line.strip() and note_line[:1] not in (' ', '\t'):
                note_line = '  ' + note_line
            lines.append(note_line)
    return lines


def _lookup_task(line: str, task_count: int,
                 id_map: dict, pos_map: dict) -> 'Task | None':
    """Find the Task object for a file line using #id tag (stable) or position (fallback)."""
    m = re.search(r'#id:([a-f0-9]+)', line)
    if m:
        return id_map.get(m.group(1))
    return pos_map.get(task_count)


def append_archive_lines(lines: list, archive_file: Path) -> None:
    """Append already-rendered lines to archive.md, creating it if needed.

    A true append — the existing archive is never read or rewritten, so the
    cost of completing a task doesn't grow with the size of your history, and
    routine writes can't corrupt entries they never touch. Order in the file is
    therefore oldest-first; callers that display the archive sort it themselves.
    """
    if not lines:
        return
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    if not archive_file.exists():
        archive_file.write_text(ARCHIVE_HEADER, encoding="utf-8")
    with open(archive_file, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def append_to_archive(tasks: list, archive_file: Path) -> None:
    """Append Task objects to archive.md."""
    lines = []
    for t in tasks:
        lines.extend(_render_task_lines(t))
    append_archive_lines(lines, archive_file)


def insert_task_line(tasks_file: Path, text: str, section: str = "Inbox",
                     notes: str = "") -> str:
    """Insert a new open task at the top of `section`, creating the file or
    section if needed. `text` is the description plus inline tags (no
    checkbox, no #id). Returns the new task's id. Caller holds the user lock."""
    new_id = _new_id()
    if not tasks_file.exists():
        tasks_file.parent.mkdir(parents=True, exist_ok=True)
        tasks_file.write_text("# Tasks\n\n## Inbox\n\n", encoding="utf-8")
    content = tasks_file.read_text(encoding="utf-8")
    block = [f"- [ ] {text} #id:{new_id}"]
    # Keep interior blank lines (paragraph breaks) — read_tasks() now treats
    # them as part of the notes — but not leading/trailing ones.
    for nl in (notes or "").strip("\n").split("\n") if (notes or "").strip() else []:
        block.append("" if not nl.strip() else nl if nl[:1] in (" ", "\t") else "  " + nl)
    new_lines = "\n".join(block)
    section_header = f"## {section}"
    m = re.search(rf"^{re.escape(section_header)}[ \t]*$", content, re.MULTILINE)
    if m:
        insert_pos = m.end()
        content = content[:insert_pos] + f"\n{new_lines}" + content[insert_pos:]
    else:
        content = content.rstrip() + f"\n\n{section_header}\n\n{new_lines}\n"
    _write_text_atomic(tasks_file, content)
    return new_id


def append_to_tasks(lines: list, tasks_file: Path) -> None:
    """Append already-rendered task lines to the end of tasks.md's body."""
    if not lines:
        return
    existing = tasks_file.read_text(encoding="utf-8") if tasks_file.exists() else "# Tasks\n\n## Inbox\n"
    existing = existing.rstrip("\n")
    _write_text_atomic(tasks_file, existing + "\n" + "\n".join(lines) + "\n")


def write_archive(tasks: list, archive_file: Path,
                  tasks_file: Path | None = None) -> list:
    """Rewrite archive.md from `tasks` (the list previously read from it).

    Tasks no longer marked complete are dropped from the archive; if tasks_file
    is given they are appended back into it first, so an interruption leaves the
    task in both files (recoverable) rather than in neither. Tasks absent from
    `tasks` are treated as deleted. Only needed for reopen / edit / delete of
    archived items — completing a task uses the cheap append path instead.
    """
    kept, reopened = [], []
    for t in tasks:
        (kept if t.complete else reopened).extend(_render_task_lines(t))
    # Destination before source.
    if reopened and tasks_file is not None:
        append_to_tasks(reopened, tasks_file)
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    body = ("\n".join(kept) + "\n") if kept else ""
    _write_text_atomic(archive_file, ARCHIVE_HEADER + body)
    return reopened


def write_tasks(tasks, tasks_file: Path, extra_lines: list | None = None,
                archive_file: Path | None = None):
    """Write updated tasks back to the given tasks file.

    Tasks are matched by their #id tag (stable across reorders).
    Tasks without an #id get one assigned now (one-time migration).
    extra_lines: raw lines appended to body before Archive (for new recurrences).

    archive_file: when given, completed tasks are appended there instead of to
    an in-file '## Archive' section, and any legacy '## Archive' block still
    present in tasks_file is migrated out to it. The archive is written before
    tasks_file, so an interrupted move leaves a duplicate (recoverable) rather
    than losing the task. When None, the historical single-file layout is kept.
    """
    if not tasks_file.exists():
        return

    # Ensure every task has a stable ID before we write anything
    for t in tasks:
        if not t.id:
            t.tags['#id'] = _new_id()

    id_map  = {t.id: t       for t in tasks if t.id}
    pos_map = {t.line_num: t for t in tasks}  # fallback for lines with no #id yet

    lines = tasks_file.read_text(encoding='utf-8').split('\n')

    # Split file into body and existing archive section
    archive_start = None
    for idx, line in enumerate(lines):
        if re.match(r'^## Archive\s*$', line, re.IGNORECASE):
            archive_start = idx
            break

    body_lines    = lines[:archive_start] if archive_start is not None else lines
    archive_lines = lines[archive_start + 1:] if archive_start is not None else []

    def _process_section(section_lines, task_count_start, drop_other_lines=False):
        """Rewrite one section's task lines from the in-memory tasks.

        Returns (incomplete_lines, complete_tasks, task_count). Which of those
        two is "kept" depends on the section: in the body, incomplete lines stay
        and complete tasks move to the archive; in an archive section it's the
        other way round. drop_other_lines discards non-task lines (blank lines
        and headers), which is what the archive section wants since it is
        rebuilt from a fixed header.
        """
        out = []
        complete = []
        task_count = task_count_start
        i = 0
        while i < len(section_lines):
            line = section_lines[i]
            if re.match(r'^\s*- \[[x ]\]', line):
                task = _lookup_task(line, task_count, id_map, pos_map)
                if task is not None:
                    if task.complete:
                        complete.append(task)
                    else:
                        out.extend(_render_task_lines(task))
                else:
                    # Task was deleted — omit it
                    pass
                task_count += 1
                i += 1
                # Skip original inline notes (rewritten from task.raw_notes)
                while i < len(section_lines):
                    nxt = section_lines[i]
                    if re.match(r'^##', nxt) or re.match(r'^- \[[x ]\]', nxt):
                        break
                    i += 1
                continue
            if not drop_other_lines:
                out.append(line)
            i += 1
        return out, complete, task_count

    new_body, newly_archived, task_count = _process_section(body_lines, 0)

    if extra_lines:
        new_body.extend(extra_lines)

    # Any '## Archive' section inside tasks_file: still-complete tasks stay
    # archived, ones that were reopened move back into the body.
    reopened_from_archive, still_archived, task_count = _process_section(
        archive_lines, task_count, drop_other_lines=True)
    existing_archive_out = []
    for task in still_archived:
        existing_archive_out.extend(_render_task_lines(task))

    if reopened_from_archive:
        new_body.extend(reopened_from_archive)

    new_archive_entries = []
    for task in newly_archived:
        new_archive_entries.extend(_render_task_lines(task))

    # Assemble
    while new_body and not new_body[-1].strip():
        new_body.pop()

    final_lines = new_body

    if archive_file is not None:
        # Two-file layout. Append completions (and fold out any legacy in-file
        # archive section) BEFORE rewriting tasks_file, so an interruption
        # duplicates a task rather than dropping it.
        append_archive_lines(new_archive_entries + existing_archive_out, archive_file)
        final_lines.append('')
    else:
        has_archive = new_archive_entries or existing_archive_out
        if has_archive:
            final_lines += ['', '## Archive', '']
            final_lines.extend(new_archive_entries)
            final_lines.extend(existing_archive_out)
        else:
            final_lines.append('')

    _write_text_atomic(tasks_file, '\n'.join(final_lines))
    _log_postponements(tasks, tasks_file.parent / HISTORY_NAME)


HISTORY_NAME = "history.jsonl"

# Whose job a task is, when it's someone else's: '@Name' anywhere in the
# description (not inside an email address). A leading 'Foo:' is NOT a person —
# it's commonly a category ('Tech:', 'Health:'). Mirrored by whoOf() in JS.
_WHO_AT     = re.compile(r'(?<![\w@.])@([A-Za-z][\w-]*)')


def who_of(description):
    if not description:
        return None
    m = _WHO_AT.search(description)
    return m.group(1) if m else None


def _log_postponements(tasks, history_file: Path) -> None:
    """Append one JSON line per due-date postponement made in this write.

    Append-only and tiny, so it never slows routine writes. Logged after the
    tasks file is saved: a crash in between loses a stats event, never a task.
    """
    import json
    today = date.today().isoformat()
    lines = []
    for t in tasks:
        for old, new in t.__dict__.pop('_postponed', ()):
            lines.append(json.dumps({"date": today, "type": "postpone", "id": t.id,
                                     "description": t.description,
                                     "from": old, "to": new, "overdue": old < today}))
    if lines:
        with open(history_file, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def read_history(history_file: Path) -> list:
    import json
    out = []
    try:
        with open(history_file, encoding="utf-8") as f:
            for ln in f:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return out


def get_all_contexts(tasks_file: Path):
    return sorted(set(t.context for t in read_tasks(tasks_file) if t.context))

def get_all_projects(tasks_file: Path):
    return sorted(set(t.project for t in read_tasks(tasks_file) if t.project))

def get_all_sections(tasks_file: Path):
    return sorted(set(t.section for t in read_tasks(tasks_file) if t.section))


_PRI_ORDER = {"top": 0, "high": 1, "medium": 2, "low": 3}

class _Desc:
    """Proxy to reverse string comparison for descending sorts."""
    __slots__ = ("s",)
    def __init__(self, s): self.s = s
    def __lt__(self, o): return self.s > o.s
    def __gt__(self, o): return self.s < o.s
    def __eq__(self, o): return self.s == o.s
    def __le__(self, o): return self.s >= o.s
    def __ge__(self, o): return self.s <= o.s

def _col_value(task, col):
    if col == "due":         return task.due or "9999-12-31"
    if col == "priority":    return _PRI_ORDER.get(task.priority or "", 4)
    if col == "context":     return (task.context or "").lower()
    if col == "description": return (task.description or "").lower()
    if col == "start":       return task.start or "9999-12-31"
    return ""

def sort_tasks(tasks: list, prefs: dict) -> list:
    """Return a new list sorted by the user's saved sort prefs (up to 3 levels).

    Mirrors the client-side sortTable() in tasks_view.html, including its
    implicit tiebreak (due->priority, priority->due, else description) so the
    print view — which has no client-side JS re-sort — matches the on-screen
    order exactly.
    """
    levels = [
        (prefs.get("sort_col",  "due"), prefs.get("sort_dir",  "asc")),
        (prefs.get("sort_col2", ""),    prefs.get("sort_dir2", "asc")),
        (prefs.get("sort_col3", ""),    prefs.get("sort_dir3", "asc")),
    ]
    levels = [(col, d) for col, d in levels if col]
    if not levels:
        levels = [("due", "asc")]

    used_cols = {col for col, _ in levels}
    primary_col = levels[0][0]
    if primary_col == "due" and "priority" not in used_cols:
        levels.append(("priority", "asc"))
    elif primary_col == "priority" and "due" not in used_cols:
        levels.append(("due", "asc"))
    elif primary_col not in ("due", "priority") and "description" not in used_cols:
        levels.append(("description", "asc"))

    def key(t):
        parts = []
        for col, d in levels:
            v = _col_value(t, col)
            if d != "asc":
                v = -v if isinstance(v, int) else _Desc(v)
            parts.append(v)
        return tuple(parts)

    return sorted(tasks, key=key)


# ---------------------------------------------------------------------------
# Group headers — mirrors dateGroup()/groupForRow() in tasks_view.html so the
# server can render group headers directly in the initial HTML. Without this,
# the page would render header-less then have JS insert headers a beat later
# (a visible "list redraws" flash) on every load.
# ---------------------------------------------------------------------------

_PRI_LABELS = {0: "⬆ Top", 1: "↑ High", 2: "· Medium", 3: "↓ Low", 4: "No Priority"}
_PRI_CLS    = {0: "grp-pri-top", 1: "grp-pri-high", 2: "grp-pri-medium", 3: "grp-pri-low", 4: "grp-pri-none"}

def _date_group(due: str, today: str) -> dict:
    """Mirrors dateGroup() in tasks_view.html exactly."""
    if not due:
        return {"cls": "grp-none", "label": "No due date"}
    if due < today:
        return {"cls": "grp-overdue", "label": "Overdue"}
    if due == today:
        return {"cls": "grp-today", "label": "Today"}
    today_d = date.fromisoformat(today)
    tomorrow = (today_d + timedelta(days=1)).isoformat()
    if due == tomorrow:
        return {"cls": "grp-tomorrow", "label": "Tomorrow"}
    week = (today_d + timedelta(days=7)).isoformat()
    if due <= week:
        return {"cls": "grp-week", "label": "This week"}

    yr, mo = int(due[0:4]), int(due[5:7])
    this_yr, this_mo = today_d.year, today_d.month
    is_cur_mo  = (yr == this_yr and mo == this_mo)
    is_next_mo = (yr == this_yr and mo == this_mo + 1) or (this_mo == 12 and yr == this_yr + 1 and mo == 1)
    label = f"{calendar.month_name[mo]} {yr}"
    if is_cur_mo or is_next_mo:
        return {"cls": "grp-month", "label": label}
    return {"cls": "grp-future", "label": label}

def _priority_group(task) -> dict:
    v = _PRI_ORDER.get(task.priority or "", 4)
    return {"cls": _PRI_CLS.get(v, "grp-pri-none"), "label": _PRI_LABELS.get(v, "No Priority")}

def _context_group(task) -> dict:
    v = (task.context or "").lower()
    if not v:
        return {"cls": "grp-ctx-none", "label": "No Context"}
    return {"cls": "grp-ctx", "label": v[:1].upper() + v[1:]}

def group_for_task(task, sort_col: str, sort_dir: str, today: str):
    """Which group header (if any) applies to this task. None means the
    current sort isn't grouped (mirrors groupForRow() in tasks_view.html)."""
    if sort_col == "due" and sort_dir == "asc":
        return _date_group(task.due or "", today)
    if sort_col == "priority":
        return _priority_group(task)
    if sort_col == "context":
        return _context_group(task)
    return None

def compute_group_headers(tasks_list: list, sort_col: str, sort_dir: str, today: str) -> dict:
    """Returns {task.id: {"label":..., "cls":...}} marking which tasks should
    have a group header rendered immediately before them. tasks_list must
    already be sorted (e.g. via sort_tasks()). Completed tasks never trigger
    a due-based header transition (mirrors syncTableGroups() in JS), though
    they still occupy their normal sorted position."""
    headers = {}
    last_label = None
    for t in tasks_list:
        if sort_col == "due" and sort_dir == "asc" and t.complete:
            continue
        g = group_for_task(t, sort_col, sort_dir, today)
        if g is None:
            continue
        if g["label"] != last_label:
            headers[t.id] = g
            last_label = g["label"]
    return headers
