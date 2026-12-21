"""The prompt dialogs open centred on the monitor holding the mouse pointer.

simpledialog.Dialog centres a dialog whose parent is not mapped -- and the
watcher's dialogs all hang off the hidden root -- on ``winfo_screenwidth`` x
``winfo_screenheight``.  Under X11 (and XWayland) with several monitors that is
the bounding box of all of them, so the dialog landed on the seam between two
monitors, or on whichever one happened to hold the middle of that box.

The monitor layout and the pointer are faked: the tests run on a single
(Xvfb) screen, and only the arithmetic and the wiring are under test.
"""

import tkinter as tk
from datetime import UTC, datetime

import pytest

import aw_watcher_afk_prompt.dialog as aw_dialog
import aw_watcher_afk_prompt.widgets as aw_widgets
from aw_watcher_afk_prompt.split_dialog import SplitActivityDialog

try:
    aw_dialog.get_root()  # importing is display-free; these tests are not
except tk.TclError:  # pragma: no cover - depends on the test environment
    pytest.skip("No display available", allow_module_level=True)

# A laptop panel on the left, lowered so its top edge is not at y=0, and a
# larger external monitor on the right.
LEFT = (0, 360, 1920, 1080)
RIGHT = (1920, 0, 2560, 1440)


@pytest.fixture
def placed(monkeypatch) -> list[tuple[int, int]]:
    """Build dialogs without the modal wait and without mapping them.

    ``tkinter.Wm.wm_deiconify`` is stubbed at the base class, not on the dialog
    classes as other test modules do it, so that a dialog's own ``wm_deiconify``
    -- where the placement happens -- still runs.  Returns the list of
    positions passed to ``wm_geometry`` as ``+X+Y``; the last one is where the
    dialog would have been shown.
    """
    positions: list[tuple[int, int]] = []
    real_geometry = tk.Wm.wm_geometry

    def spy_geometry(self, newGeometry=None):  # noqa: N803 - tkinter's name
        if newGeometry is not None and newGeometry.startswith("+"):
            x, y = newGeometry[1:].split("+")
            positions.append((int(x), int(y)))
        return real_geometry(self, newGeometry)

    monkeypatch.setattr(tk.Wm, "wm_geometry", spy_geometry)
    monkeypatch.setattr(tk.Wm, "wm_deiconify", lambda self: None)
    for cls in (aw_dialog.AWAfkPromptDialog, aw_dialog.BatchEditDialog, SplitActivityDialog):
        for name in ("wait_visibility", "grab_set", "wait_window"):
            monkeypatch.setattr(cls, name, lambda self, *a, **kw: None)  # noqa: ARG005
    yield positions
    for window in aw_dialog.get_root().winfo_children():
        try:
            window.destroy()
        except tk.TclError:
            pass


def _fake_layout(monkeypatch, monitors, pointer, windowing_system="x11") -> None:
    # raising=False: before the fix there was no such function to replace, and
    # the test should fail on where the dialog went, not on the patching.
    monkeypatch.setattr(aw_widgets, "monitor_geometries", lambda: list(monitors), raising=False)
    monkeypatch.setattr(tk.Misc, "winfo_pointerxy", lambda self: pointer)
    # Tk caches the answer of `tk windowingsystem` in this property.
    monkeypatch.setattr(tk.Misc, "_windowingsystem", windowing_system)


def _centred_on(monitor, window: tk.Misc) -> tuple[int, int]:
    mx, my, mw, mh = monitor
    return mx + (mw - window.winfo_reqwidth()) // 2, my + (mh - window.winfo_reqheight()) // 2


def _screen_centre(window: tk.Misc) -> tuple[int, int]:
    """Where simpledialog puts a dialog whose parent is not mapped."""
    return (
        (window.winfo_screenwidth() - window.winfo_reqwidth()) // 2,
        (window.winfo_screenheight() - window.winfo_reqheight()) // 2,
    )


def _prompt_dialog() -> aw_dialog.AWAfkPromptDialog:
    return aw_dialog.AWAfkPromptDialog(title="Test", prompt="What were you doing?", history=[])


class TestPromptDialogPlacement:
    def test_centred_on_the_monitor_holding_the_pointer(self, monkeypatch, placed) -> None:
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500))

        dialog = _prompt_dialog()

        assert placed[-1] == _centred_on(RIGHT, dialog)

    def test_follows_the_pointer_to_the_other_monitor(self, monkeypatch, placed) -> None:
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(100, 1000))

        dialog = _prompt_dialog()

        assert placed[-1] == _centred_on(LEFT, dialog)

    def test_stays_withdrawn(self, monkeypatch, placed) -> None:  # noqa: ARG002
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500))

        assert _prompt_dialog().wm_state() == "withdrawn"

    def test_without_monitor_information_tkinter_places_it(self, monkeypatch, placed) -> None:
        # No screeninfo, or it found nothing: keep simpledialog's own centring
        # rather than guessing, which is right on a single monitor.
        _fake_layout(monkeypatch, [], pointer=(3000, 500))

        dialog = _prompt_dialog()

        assert placed[-1] == _screen_centre(dialog)

    def test_pointer_on_another_x_screen_tkinter_places_it(self, monkeypatch, placed) -> None:
        # winfo_pointerxy gives (-1, -1) when the pointer is on another screen.
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(-1, -1))

        dialog = _prompt_dialog()

        assert placed[-1] == _screen_centre(dialog)

    def test_not_moved_outside_x11(self, monkeypatch, placed) -> None:
        # The seam problem is X11's; and screeninfo reports physical pixels on
        # Windows, where a DPI-unaware Tk uses scaled ones.
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500), windowing_system="win32")

        dialog = _prompt_dialog()

        assert placed[-1] == _screen_centre(dialog)

    def test_a_mapped_parent_keeps_centre_on_parent(self, monkeypatch, placed) -> None:
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500))
        monkeypatch.setattr(tk.Misc, "winfo_ismapped", lambda self: 1)
        calls = []
        monkeypatch.setattr(aw_widgets, "place_on_pointer_monitor", calls.append, raising=False)

        dialog = _prompt_dialog()

        assert calls == []
        assert placed[-1] != _centred_on(RIGHT, dialog)


class TestSplitDialogPlacement:
    def test_centred_on_the_monitor_holding_the_pointer(self, monkeypatch, placed) -> None:
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500))

        dialog = SplitActivityDialog(
            aw_dialog.get_root(), "Split", "What were you doing?", datetime(2026, 1, 1, 12, tzinfo=UTC), 3600, []
        )

        assert placed[-1] == _centred_on(RIGHT, dialog)


class TestBatchEditDialogPlacement:
    def test_centred_on_the_monitor_holding_the_pointer(self, monkeypatch, placed) -> None:
        _fake_layout(monkeypatch, [LEFT, RIGHT], pointer=(3000, 500))

        dialog = aw_dialog.BatchEditDialog("Edit", [], str)

        assert placed[-1] == _centred_on(RIGHT, dialog)


class TestMonitorAt:
    def test_the_monitor_containing_the_point(self) -> None:
        assert aw_widgets.monitor_at([LEFT, RIGHT], 1920, 0) == RIGHT
        assert aw_widgets.monitor_at([LEFT, RIGHT], 1919, 1439) == LEFT

    def test_the_nearest_monitor_for_a_point_in_a_gap(self) -> None:
        # Above the lowered left monitor, which no monitor covers.
        assert aw_widgets.monitor_at([LEFT, RIGHT], 1800, 10) == RIGHT
        assert aw_widgets.monitor_at([LEFT, RIGHT], 10, 10) == LEFT

    def test_none_without_monitors(self) -> None:
        assert aw_widgets.monitor_at([], 0, 0) is None


class TestCentredOn:
    def test_centred(self) -> None:
        assert aw_widgets.centred_on(RIGHT, 560, 440) == (1920 + 1000, 500)

    def test_a_window_larger_than_the_monitor_keeps_its_top_left_corner_on_it(self) -> None:
        assert aw_widgets.centred_on(LEFT, 2000, 1200) == (0, 360)


class TestMonitorGeometries:
    def test_empty_without_screeninfo(self, monkeypatch) -> None:
        monkeypatch.setattr(aw_widgets, "screeninfo", None)
        assert aw_widgets.monitor_geometries() == []

    def test_empty_when_screeninfo_finds_nothing(self, monkeypatch) -> None:
        class FakeScreeninfo:
            class ScreenInfoError(Exception):
                pass

            @classmethod
            def get_monitors(cls):
                raise cls.ScreenInfoError("No enumerators available")

        monkeypatch.setattr(aw_widgets, "screeninfo", FakeScreeninfo)
        assert aw_widgets.monitor_geometries() == []

    def test_lists_x_y_width_height(self, monkeypatch) -> None:
        class Monitor:
            def __init__(self, x, y, width, height) -> None:
                self.x, self.y, self.width, self.height = x, y, width, height

        class FakeScreeninfo:
            ScreenInfoError = Exception

            @staticmethod
            def get_monitors():
                return [Monitor(*LEFT), Monitor(*RIGHT)]

        monkeypatch.setattr(aw_widgets, "screeninfo", FakeScreeninfo)
        assert aw_widgets.monitor_geometries() == [LEFT, RIGHT]
