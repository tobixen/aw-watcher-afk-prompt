"""The dialog side of passive activities: the "Call/video" button, per-absence
split lines, and Escape as the quick way to snooze a prompt that comes mid-call.

Needs a display; skipped without one (`make test` runs them under xvfb-run).
"""

import time
import tkinter as tk
from datetime import UTC, datetime, timedelta

import pytest

import aw_watcher_afk_prompt.dialog as aw_dialog
import aw_watcher_afk_prompt.split_dialog as split_dialog
from aw_watcher_afk_prompt.split_dialog import ActivityLine, SplitActivityDialog, ask_split_activities

try:
    aw_dialog.get_root()  # importing is display-free; these tests are not
except tk.TclError:  # pragma: no cover - depends on the test environment
    pytest.skip("No display available", allow_module_level=True)

START = datetime(2026, 6, 7, 12, 0, tzinfo=UTC)


@pytest.fixture
def nonmodal(monkeypatch):
    """AWAfkPromptDialog without the modal loop (as in test_dialog_ui)."""
    for name in ("wait_visibility", "grab_set", "wait_window", "wm_deiconify"):
        monkeypatch.setattr(aw_dialog.AWAfkPromptDialog, name, lambda self, *a, **kw: None)  # noqa: ARG005
    created: list[aw_dialog.AWAfkPromptDialog] = []
    yield created
    for window in [*created, *aw_dialog.root.winfo_children()]:
        try:
            window.destroy()
        except tk.TclError:
            pass


def _dialog(created, **kwargs) -> aw_dialog.AWAfkPromptDialog:
    dialog = aw_dialog.AWAfkPromptDialog(title="Test", prompt="What were you doing?", history=[], **kwargs)
    created.append(dialog)
    return dialog


def _buttons(dialog) -> list[str]:
    found = []

    def walk(widget) -> None:
        for child in widget.winfo_children():
            if isinstance(child, tk.ttk.Button):
                found.append(child.cget("text"))
            walk(child)

    walk(dialog)
    return found


def test_escape_snoozes(nonmodal) -> None:
    # A test window is never mapped, so it cannot be sent a key press: check
    # that Escape in the entry reaches the dialog's snooze, and what that does.
    dialog = _dialog(nonmodal)
    assert str(dialog) in dialog.entry.bindtags()
    assert "cancel_with_snooze" in dialog.bind("<Escape>")
    dialog.cancel_with_snooze()
    assert dialog._snoozing
    assert dialog.result is None


def test_no_call_video_button_without_something_to_learn(nonmodal) -> None:
    assert "Call/video…" not in _buttons(_dialog(nonmodal))


def test_call_video_button_learns_the_window_and_fills_in_the_activity(nonmodal, monkeypatch) -> None:
    offered = []

    class FakeTeach:
        def __init__(self, master, pattern, activity) -> None:  # noqa: ARG002
            offered.append((pattern, activity))
            self.result = (pattern, "customer call")

    monkeypatch.setattr(aw_dialog, "TeachPassiveDialog", FakeTeach)
    learned = []
    dialog = _dialog(nonmodal, teach=lambda p, a: learned.append((p, a)), teach_pattern=r"meet\.example\.com")
    assert "Call/video…" in _buttons(dialog)
    dialog.teach_passive()
    assert offered == [(r"meet\.example\.com", "video call")]
    assert learned == [(r"meet\.example\.com", "customer call")]
    assert dialog.entry.get() == "customer call"


def test_a_refused_pattern_is_reported_and_nothing_filled_in(nonmodal, monkeypatch) -> None:
    class FakeTeach:
        def __init__(self, *a) -> None:  # noqa: ARG002
            self.result = ("([", "video call")

    errors = []
    monkeypatch.setattr(aw_dialog, "TeachPassiveDialog", FakeTeach)
    monkeypatch.setattr(aw_dialog.messagebox, "showerror", lambda *a, **k: errors.append(a))
    dialog = _dialog(nonmodal, teach=lambda p, a: "Bad pattern", teach_pattern="x")  # noqa: ARG005
    dialog.teach_passive()
    assert errors
    assert dialog.entry.get() == ""


@pytest.fixture
def modal(monkeypatch) -> list:
    """Run the split dialog's loop invisibly; hooks run once it is built (as in test_split_dialog_timeout)."""
    monkeypatch.setattr(split_dialog, "_drafts", {})
    hooks: list = []

    def run(self, *a, **kw) -> None:  # noqa: ARG001
        for hook in hooks:
            hook(self)
        deadline = time.monotonic() + 3
        while self.winfo_exists() and time.monotonic() < deadline:
            self.update()
            time.sleep(0.005)
        if self.winfo_exists():
            self.cancel()
            pytest.fail("split dialog was still open after 3 s")

    for name in ("wait_visibility", "grab_set", "deiconify", "wm_deiconify"):
        monkeypatch.setattr(SplitActivityDialog, name, lambda self, *a, **kw: None)  # noqa: ARG005
    monkeypatch.setattr(SplitActivityDialog, "wait_window", run)
    return hooks


def test_split_starts_with_one_line_per_absence(modal) -> None:
    lines = [
        ActivityLine("video call", START, 12),
        ActivityLine("video call", START + timedelta(minutes=12), 20),
    ]
    seen = []
    modal.append(lambda d: seen.append([(a.description, a.start_time, a.duration_minutes) for a in d.activities]))
    modal.append(lambda d: d.ok())
    result = ask_split_activities("t", "p", START, 32 * 60.0, [], parent=aw_dialog.get_root(), initial_lines=lines)
    assert seen == [[("video call", START, 12), ("video call", START + timedelta(minutes=12), 20)]]
    assert [a.description for a in result] == ["video call", "video call"]


def test_the_suggested_activity_is_filled_in_while_the_dialog_is_open(monkeypatch) -> None:
    # The real modal loop: the entry must hold the suggestion while the user sees it,
    # and answering must not touch the destroyed dialog afterwards.
    for name in ("wait_visibility", "grab_set"):
        monkeypatch.setattr(aw_dialog.AWAfkPromptDialog, name, lambda self, *a, **kw: None)  # noqa: ARG005
    seen = []

    def answer() -> None:
        for window in aw_dialog.root.winfo_children():
            if isinstance(window, aw_dialog.AWAfkPromptDialog):
                seen.append(window.entry.get())
                window.entry.insert(tk.END, " with Acme")
                window.ok()
                return
        aw_dialog.root.after(50, answer)

    aw_dialog.root.after(50, answer)
    result = aw_dialog.ask_string("t", "p", [], initial_value="video call")
    assert seen == ["video call"]
    assert result == "video call with Acme"
