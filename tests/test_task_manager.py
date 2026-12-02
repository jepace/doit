"""
Unit tests for task_manager.py — parsing, serialization, and recurrence.
"""

import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from task_manager import Task, read_tasks, write_tasks


# ---------------------------------------------------------------------------
# Task parsing
# ---------------------------------------------------------------------------

class TestTaskParsing:
    def test_basic_open_task(self):
        t = Task("- [ ] Buy milk", 0)
        assert t.description == "Buy milk"
        assert t.complete is False
        assert t.tags == {}

    def test_basic_complete_task(self):
        t = Task("- [x] Done thing", 0)
        assert t.complete is True
        assert t.description == "Done thing"

    def test_all_tags(self):
        t = Task("- [ ] Task #p:high #due:2026-06-01 #ctx:work #proj:alpha #rep:1w #start:2026-05-01", 0)
        assert t.priority == "high"
        assert t.due == "2026-06-01"
        assert t.context == "work"
        assert t.project == "alpha"
        assert t.recurrence == "1w"
        assert t.start == "2026-05-01"

    def test_star_tag_no_value(self):
        t = Task("- [ ] Important #star", 0)
        assert "#star" in t.tags
        assert t.tags["#star"] is None

    def test_no_description_only_tags(self):
        t = Task("- [ ] #p:high #due:2026-01-01", 0)
        assert t.description == ""
        assert t.priority == "high"

    def test_indented_task(self):
        t = Task("  - [ ] Nested task", 0)
        assert t.indent == "  "
        assert t.description == "Nested task"

    def test_invalid_line_returns_empty(self):
        t = Task("not a task line", 0)
        assert t.description == ""
        assert t.complete is False
        assert t.tags == {}

    def test_double_colon_corruption_stripped(self):
        # Old corrupted data: #p::high
        t = Task("- [ ] Task #p::high", 0)
        assert t.priority == "high"

    def test_description_with_hash_in_text(self):
        # Hash in description text (not a tag) should be part of description
        t = Task("- [ ] Fix issue #123 in code #p:low", 0)
        # #123 matches tag pattern but has no colon value — stored as bare tag
        assert t.priority == "low"

    def test_notes_stored(self):
        t = Task("- [ ] Task", 0, raw_notes="  a note\n  another")
        assert "a note" in t.notes
        assert "another" in t.notes

    def test_section_defaults_none(self):
        t = Task("- [ ] Task", 0)
        assert t.section is None


# ---------------------------------------------------------------------------
# Serialization round-trip
# ---------------------------------------------------------------------------

class TestRoundTrip:
    def test_open_task(self):
        line = "- [ ] Buy milk #due:2026-06-01 #p:low"
        t = Task(line, 0)
        assert t.to_line() == line

    def test_complete_task(self):
        line = "- [x] Done #done:2026-05-01 #p:high"
        t = Task(line, 0)
        assert t.to_line() == line

    def test_tags_sorted_alphabetically(self):
        t = Task("- [ ] Task #p:high #due:2026-01-01 #ctx:work", 0)
        result = t.to_line()
        # Tags should appear in sorted order
        assert result.index("#ctx") < result.index("#due") < result.index("#p")

    def test_star_tag_round_trip(self):
        line = "- [ ] Task #star"
        t = Task(line, 0)
        assert "#star" in t.to_line()

    def test_indented_round_trip(self):
        line = "  - [ ] Nested #p:medium"
        t = Task(line, 0)
        assert t.to_line() == line


# ---------------------------------------------------------------------------
# Setters
# ---------------------------------------------------------------------------

class TestSetters:
    def test_set_due(self):
        t = Task("- [ ] Task", 0)
        t.set_due("2026-12-31")
        assert t.due == "2026-12-31"

    def test_clear_due(self):
        t = Task("- [ ] Task #due:2026-01-01", 0)
        t.set_due(None)
        assert t.due is None
        assert "#due" not in t.tags

    def test_set_priority(self):
        t = Task("- [ ] Task", 0)
        t.set_priority("top")
        assert t.priority == "top"

    def test_clear_priority(self):
        t = Task("- [ ] Task #p:high", 0)
        t.set_priority(None)
        assert t.priority is None

    def test_complete_task_sets_done_date(self):
        t = Task("- [ ] Task", 0)
        today = date.today().isoformat()
        t.complete_task()
        assert t.complete is True
        assert t.tags.get("#done") == today

    def test_reopen_task_clears_done(self):
        t = Task("- [x] Task #done:2026-05-01", 0)
        t.reopen_task()
        assert t.complete is False
        assert "#done" not in t.tags

    def test_set_notes(self):
        t = Task("- [ ] Task", 0)
        t.set_notes("  a note")
        assert t.raw_notes == "  a note"


# ---------------------------------------------------------------------------
# Recurrence
# ---------------------------------------------------------------------------

class TestRecurrence:
    def _completed_task(self, due: str, rep: str) -> Task:
        t = Task(f"- [ ] Task #due:{due} #rep:{rep}", 0)
        t.complete_task()
        return t

    def test_no_recurrence_returns_none(self):
        t = Task("- [x] Task #done:2026-05-01", 0)
        assert t.get_next_recurrence() is None

    def test_incomplete_task_returns_none(self):
        t = Task("- [ ] Task #rep:1w", 0)
        assert t.get_next_recurrence() is None

    def test_daily_recurrence(self):
        t = self._completed_task("2026-06-01", "1d")
        nxt = t.get_next_recurrence()
        assert nxt is not None
        assert nxt.due == "2026-06-02"
        assert nxt.complete is False

    def test_weekly_recurrence(self):
        t = self._completed_task("2026-06-01", "1w")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2026-06-08"

    def test_two_week_recurrence(self):
        t = self._completed_task("2026-06-01", "2w")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2026-06-15"

    def test_monthly_recurrence(self):
        t = self._completed_task("2026-06-15", "1m")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2026-07-15"

    def test_monthly_end_of_month(self):
        # Jan 31 + 1m → Feb 28 (or 29 on leap year)
        t = self._completed_task("2026-01-31", "1m")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2026-02-28"

    def test_monthly_end_of_month_leap_year(self):
        t = self._completed_task("2024-01-31", "1m")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2024-02-29"

    def test_monthly_crosses_year(self):
        t = self._completed_task("2026-11-15", "2m")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2027-01-15"

    def test_yearly_recurrence(self):
        t = self._completed_task("2026-03-10", "1y")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2027-03-10"

    def test_relative_recurrence_uses_today(self):
        # '+' suffix: next due is relative to completion date (today), not the old due date
        t = self._completed_task("2026-01-01", "7d+")
        today = date.today()
        nxt = t.get_next_recurrence()
        expected = (today + timedelta(days=7)).isoformat()
        assert nxt.due == expected

    def test_fixed_recurrence_uses_due_date(self):
        t = self._completed_task("2026-06-01", "7d")
        nxt = t.get_next_recurrence()
        assert nxt.due == "2026-06-08"

    def test_weekday_recurrence_next_friday(self):
        # Weekday recurrence is relative to completion date (today),
        # advancing to the next occurrence of that weekday (never today).
        t = self._completed_task("2026-06-01", "fri")
        today = date.today()
        ahead = (4 - today.weekday()) % 7 or 7  # 4 = Friday
        expected = (today + timedelta(days=ahead)).isoformat()
        nxt = t.get_next_recurrence()
        assert nxt is not None
        assert nxt.due == expected
        assert date.fromisoformat(nxt.due).weekday() == 4

    def test_weekday_recurrence_skips_today(self):
        # Even if today is the target weekday, advance a full week.
        today = date.today()
        wd = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'][today.weekday()]
        t = self._completed_task("2026-06-01", wd)
        nxt = t.get_next_recurrence()
        assert nxt.due == (today + timedelta(days=7)).isoformat()

    def test_weekday_recurrence_multiple_days(self):
        # Picks the nearest of several listed weekdays.
        t = self._completed_task("2026-06-01", "mon,wed,fri")
        today = date.today()
        targets = {0, 2, 4}
        ahead = min((wd - today.weekday()) % 7 or 7 for wd in targets)
        expected = (today + timedelta(days=ahead)).isoformat()
        nxt = t.get_next_recurrence()
        assert nxt.due == expected
        assert date.fromisoformat(nxt.due).weekday() in targets

    def test_invalid_weekday_returns_none(self):
        t = self._completed_task("2026-06-01", "xyz")
        assert t.get_next_recurrence() is None

    def test_recurrence_clears_done_tag(self):
        t = self._completed_task("2026-06-01", "1w")
        nxt = t.get_next_recurrence()
        assert "#done" not in nxt.tags

    def test_recurrence_preserves_description(self):
        t = self._completed_task("2026-06-01", "1w")
        t.description = "Weekly review"
        nxt = t.get_next_recurrence()
        assert nxt.description == "Weekly review"

    def test_recurrence_preserves_notes(self):
        t = self._completed_task("2026-06-01", "1w")
        t.raw_notes = "  check email first"
        nxt = t.get_next_recurrence()
        assert nxt.raw_notes == "  check email first"

    def test_invalid_recurrence_pattern_returns_none(self):
        t = Task("- [x] Task #rep:invalid #done:2026-05-01", 0)
        assert t.get_next_recurrence() is None


# ---------------------------------------------------------------------------
# read_tasks / write_tasks
# ---------------------------------------------------------------------------

class TestReadWriteTasks:
    def test_read_tasks_empty_file(self, tmp_tasks_file):
        tmp_tasks_file.write_text("", encoding="utf-8")
        tasks = read_tasks(tmp_tasks_file)
        assert tasks == []

    def test_read_tasks_missing_file(self, tmp_tasks_file):
        missing = tmp_tasks_file.parent / "nonexistent.md"
        assert read_tasks(missing) == []

    def test_read_tasks_count(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        assert len(tasks) == 4

    def test_read_tasks_sections(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        sections = [t.section for t in tasks]
        assert "Inbox" in sections
        assert "Work" in sections

    def test_read_tasks_preserves_notes(self, tmp_tasks_file):
        tmp_tasks_file.write_text(
            "# Tasks\n\n## Inbox\n\n- [ ] Task with note\n  this is the note\n",
            encoding="utf-8",
        )
        tasks = read_tasks(tmp_tasks_file)
        assert len(tasks) == 1
        assert "this is the note" in tasks[0].notes

    def test_write_tasks_round_trip(self, tmp_tasks_file):
        original = read_tasks(tmp_tasks_file)
        write_tasks(original, tmp_tasks_file)
        reloaded = read_tasks(tmp_tasks_file)
        assert len(reloaded) == len(original)
        # Order may change (completed tasks move to Archive), so compare by description set
        orig_desc = {t.description for t in original}
        reload_desc = {t.description for t in reloaded}
        assert orig_desc == reload_desc

    def test_write_tasks_modifies_field(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        tasks[0].set_priority("top")
        write_tasks(tasks, tmp_tasks_file)
        reloaded = read_tasks(tmp_tasks_file)
        match = next(t for t in reloaded if t.description == tasks[0].description)
        assert match.priority == "top"

    def test_write_tasks_complete_moves_to_archive(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        target = next(t for t in tasks if not t.complete)
        target.complete_task()
        write_tasks(tasks, tmp_tasks_file)
        reloaded = read_tasks(tmp_tasks_file)
        # Task should still exist but now in Archive section
        match = next((t for t in reloaded if t.description == target.description), None)
        assert match is not None
        assert match.complete is True
        assert match.section == "Archive"

    def test_write_tasks_open_stays_in_place(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        open_task = next(t for t in tasks if not t.complete)
        write_tasks(tasks, tmp_tasks_file)
        reloaded = read_tasks(tmp_tasks_file)
        match = next(t for t in reloaded if t.description == open_task.description)
        assert match.section != "Archive"

    def test_archive_section_created_on_first_completion(self, tmp_tasks_file):
        tmp_tasks_file.write_text(
            "# Tasks\n\n## Inbox\n\n- [ ] Alpha\n- [ ] Beta\n",
            encoding="utf-8",
        )
        tasks = read_tasks(tmp_tasks_file)
        tasks[0].complete_task()
        write_tasks(tasks, tmp_tasks_file)
        content = tmp_tasks_file.read_text()
        assert "## Archive" in content
        reloaded = read_tasks(tmp_tasks_file)
        archived = [t for t in reloaded if t.section == "Archive"]
        assert len(archived) == 1
        assert archived[0].description == "Alpha"

    def test_archive_accumulates_across_writes(self, tmp_tasks_file):
        tmp_tasks_file.write_text(
            "# Tasks\n\n## Inbox\n\n- [ ] First\n- [ ] Second\n- [ ] Third\n",
            encoding="utf-8",
        )
        tasks = read_tasks(tmp_tasks_file)
        tasks[0].complete_task()
        write_tasks(tasks, tmp_tasks_file)

        tasks2 = read_tasks(tmp_tasks_file)
        open_tasks = [t for t in tasks2 if not t.complete]
        open_tasks[0].complete_task()
        write_tasks(tasks2, tmp_tasks_file)

        reloaded = read_tasks(tmp_tasks_file)
        archived = [t for t in reloaded if t.section == "Archive"]
        assert len(archived) == 2

    def test_reopen_task_leaves_archive(self, tmp_tasks_file):
        tmp_tasks_file.write_text(
            "# Tasks\n\n## Inbox\n\n- [ ] A task\n",
            encoding="utf-8",
        )
        tasks = read_tasks(tmp_tasks_file)
        tasks[0].complete_task()
        write_tasks(tasks, tmp_tasks_file)

        tasks2 = read_tasks(tmp_tasks_file)
        archived = next(t for t in tasks2 if t.section == "Archive")
        archived.reopen_task()
        write_tasks(tasks2, tmp_tasks_file)

        reloaded = read_tasks(tmp_tasks_file)
        assert all(t.section != "Archive" for t in reloaded)
        assert any(t.description == "A task" and not t.complete for t in reloaded)

    def test_write_tasks_notes_preserved(self, tmp_tasks_file):
        tmp_tasks_file.write_text(
            "# Tasks\n\n## Inbox\n\n- [ ] Task\n  my note\n",
            encoding="utf-8",
        )
        tasks = read_tasks(tmp_tasks_file)
        tasks[0].set_priority("high")
        write_tasks(tasks, tmp_tasks_file)
        reloaded = read_tasks(tmp_tasks_file)
        assert "my note" in reloaded[0].notes

    def test_line_num_is_index(self, tmp_tasks_file):
        tasks = read_tasks(tmp_tasks_file)
        for i, t in enumerate(tasks):
            assert t.line_num == i

    def test_indented_checkbox_preserved_as_note(self, tmp_tasks_file):
        """M6: indented checkboxes must survive a read/write round-trip as notes."""
        content = (
            "# Tasks\n\n## Inbox\n\n"
            "- [ ] Parent task\n"
            "  - [ ] Subtask one\n"
            "  - [ ] Subtask two\n"
            "- [ ] Other task\n"
        )
        tmp_tasks_file.write_text(content, encoding="utf-8")
        tasks = read_tasks(tmp_tasks_file)
        # Indented checkboxes should be captured as notes, not as extra tasks
        assert len(tasks) == 2
        assert "Subtask one" in tasks[0].raw_notes
        assert "Subtask two" in tasks[0].raw_notes

    def test_indented_checkbox_round_trip(self, tmp_tasks_file):
        """M6: indented checkboxes must not be flattened into top-level tasks."""
        content = (
            "# Tasks\n\n## Inbox\n\n"
            "- [ ] Parent task\n"
            "  - [ ] Subtask\n"
            "- [ ] Sibling task\n"
        )
        tmp_tasks_file.write_text(content, encoding="utf-8")
        tasks = read_tasks(tmp_tasks_file)
        write_tasks(tasks, tmp_tasks_file)
        after = read_tasks(tmp_tasks_file)
        assert len(after) == 2
        assert after[0].description == "Parent task"
        assert after[1].description == "Sibling task"

    def test_write_tasks_extra_lines(self, tmp_tasks_file):
        """M1: extra_lines are appended atomically in the same write."""
        tasks = read_tasks(tmp_tasks_file)
        write_tasks(tasks, tmp_tasks_file, extra_lines=["- [ ] Appended task"])
        after = read_tasks(tmp_tasks_file)
        descriptions = [t.description for t in after]
        assert "Appended task" in descriptions


class TestRecurrenceBadDue:
    """M9: malformed #due must not raise in get_next_recurrence."""

    def test_malformed_due_falls_back_to_today(self):
        from datetime import date
        task = Task("- [ ] Broken due #due:not-a-date #rep:1w", 0)
        task.complete_task()
        next_task = task.get_next_recurrence()
        assert next_task is not None
        # Due date should be today + 7 days (fell back to today as base)
        expected = (date.today() + __import__("datetime").timedelta(weeks=1)).isoformat()
        assert next_task.due == expected

    def test_missing_due_falls_back_to_today(self):
        from datetime import date, timedelta
        task = Task("- [ ] No due #rep:1d", 0)
        task.complete_task()
        next_task = task.get_next_recurrence()
        assert next_task is not None
        assert next_task.due == (date.today() + timedelta(days=1)).isoformat()


class TestWho:
    @pytest.mark.parametrize("desc,who", [
        ("@Rory Get flu shot", "Rory"),
        ("Remind @rory about the flu shot", "rory"),
        ("Rory: Get flu shot", None),          # leading 'Foo:' is a category
        ("Tech: Sync devices", None),
        ("Vista Lucia: Send deposit", None),     # two words — not a name prefix
        ("email bob@example.com the form", None),  # email, not a mention
        ("Buy milk", None),
        ("", None),
    ])
    def test_who_of(self, desc, who):
        from task_manager import who_of
        assert who_of(desc) == who


class TestNotesBlankLines:
    def test_blank_line_in_notes_survives_round_trip(self, tmp_path):
        from task_manager import read_tasks, write_tasks
        f = tmp_path / "tasks.md"
        f.write_text("# Tasks\n\n## Inbox\n\n- [ ] A #id:aa0001\n- [ ] B #id:aa0002\n")
        tasks = read_tasks(f)
        tasks[0].set_notes("First para\n\nSecond para\n\n\nThird")
        write_tasks(tasks, f)
        t = read_tasks(f)
        assert [x.id for x in t] == ["aa0001", "aa0002"]
        import textwrap
        assert textwrap.dedent(t[0].raw_notes).strip("\n").split("\n") == ["First para", "", "Second para", "", "", "Third"]
        assert t[1].notes == ""

    def test_blank_line_before_next_task_not_absorbed(self, tmp_path):
        from task_manager import read_tasks
        f = tmp_path / "tasks.md"
        f.write_text("# Tasks\n\n## Inbox\n\n- [ ] A #id:aa0001\n  note\n\n- [ ] B #id:aa0002\n\n## Work\n\n  stray\n")
        t = read_tasks(f)
        assert t[0].notes == "note" and t[1].notes == ""
