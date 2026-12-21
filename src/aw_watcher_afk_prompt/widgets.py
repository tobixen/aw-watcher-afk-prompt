"""Reusable UI widgets for aw-watcher-afk-prompt.

This module contains shared widget classes that provide consistent
behavior across all dialogs in the application.
"""

import contextlib
import logging
import re
import tkinter as tk
from collections.abc import Sequence
from tkinter import ttk

try:
    import screeninfo
except ImportError:  # only a dependency on Linux
    screeninfo = None

logger = logging.getLogger(__name__)

# A monitor as (x, y, width, height), in the root window's coordinates.
Geometry = tuple[int, int, int, int]


def flush_closed_windows(widget: tk.Misc) -> None:
    """Send a just-closed dialog's window changes to the display server.

    ``destroy()`` only queues the removal; Tk sends it on the next pass through
    the event loop, and a watcher that closes a dialog and goes back to polling
    never makes one. The window then stays on the screen, mapped and
    unresponsive, with nobody left to read its events. Any live widget will do
    as the argument — the flush is per interpreter, not per window.

    Swallows the TclError from a display server that has gone away meanwhile,
    since this runs where an exception would replace a more interesting one.
    """
    with contextlib.suppress(tk.TclError):
        widget.update_idletasks()


def monitor_geometries() -> list[Geometry]:
    """Every monitor's (x, y, width, height), or [] when that cannot be found out.

    Tk itself only knows the size of the whole X screen, which with several
    monitors is the box around all of them; screeninfo asks RandR/Xinerama for
    the monitors in it.
    """
    if screeninfo is None:
        return []
    try:
        return [(m.x, m.y, m.width, m.height) for m in screeninfo.get_monitors()]
    except screeninfo.ScreenInfoError:
        logger.debug("Could not list the monitors", exc_info=True)
        return []


def monitor_at(monitors: Sequence[Geometry], x: int, y: int) -> Geometry | None:
    """The monitor containing the point, else the one nearest to it (None if there are none)."""

    def distance_squared(monitor: Geometry) -> int:
        mx, my, mw, mh = monitor
        dx = max(mx - x, 0, x - (mx + mw - 1))
        dy = max(my - y, 0, y - (my + mh - 1))
        return dx * dx + dy * dy

    return min(monitors, key=distance_squared, default=None)


def centred_on(monitor: Geometry, width: int, height: int) -> tuple[int, int]:
    """Top-left corner of a width x height window centred on the monitor.

    A window larger than the monitor is moved so its top-left corner -- the
    title bar -- stays on it.
    """
    mx, my, mw, mh = monitor
    x = max(mx, min(mx + (mw - width) // 2, mx + mw - width))
    y = max(my, min(my + (mh - height) // 2, my + mh - height))
    return x, y


def place_on_pointer_monitor(window: tk.Toplevel) -> bool:
    """Move a not yet shown window to the centre of the monitor holding the pointer.

    Only done under X11, where Tk centres on the box around all monitors.
    Elsewhere Tk already picks a sensible spot, and on Windows screeninfo's
    physical pixels would not match a DPI-unaware Tk's scaled ones.

    Returns False, leaving the window where it was, when not under X11, when the
    monitors cannot be listed or when the pointer is not on this X screen.
    """
    if window._windowingsystem != "x11":
        return False
    monitors = monitor_geometries()
    if not monitors:
        return False
    try:
        x, y = window.winfo_pointerxy()
        if (x, y) == (-1, -1):  # the pointer is on another X screen
            return False
        monitor = monitor_at(monitors, x, y)
        assert monitor is not None
        window.update_idletasks()
        left, top = centred_on(monitor, window.winfo_reqwidth(), window.winfo_reqheight())
        window.wm_geometry(f"+{left}+{top}")
    except tk.TclError:
        return False
    return True


class PointerMonitorPlacement:
    """Mixin for simpledialog.Dialog: open on the monitor holding the pointer.

    simpledialog centres a dialog over its parent when the parent is mapped,
    and otherwise on ``winfo_screenwidth`` x ``winfo_screenheight``.  The
    watcher's dialogs hang off a hidden root, so they always get the latter,
    which under X11 with several monitors is the box around all of them: the
    dialog lands on a seam between monitors, or on whichever holds the middle
    of that box.

    Dialog has no hook for its placement (it is the private module function
    ``_place_window``), but it shows the window through ``wm_deiconify`` once
    the position is set, so the position is corrected there, just before the
    window first appears.  Put this before simpledialog.Dialog in the bases.
    """

    _placed_on_pointer_monitor = False

    def wm_deiconify(self) -> None:
        if not self._placed_on_pointer_monitor:
            self._placed_on_pointer_monitor = True
            parent = getattr(self, "parent", None)
            if parent is None or not parent.winfo_ismapped():
                place_on_pointer_monitor(self)
        return super().wm_deiconify()

    deiconify = wm_deiconify


class EnhancedEntry(ttk.Entry):
    """Enhanced Entry widget with keyboard shortcuts for text editing.

    Provides common keyboard shortcuts that work consistently across all
    dialogs in the application:
    - Ctrl+Backspace / Ctrl+w: Remove word before cursor
    - Ctrl+u: Remove text from cursor to start of line (clear line)

    Usage:
        entry = EnhancedEntry(parent, width=40)
        entry.grid(row=0, column=0)
    """

    def __init__(self, master=None, **kwargs):
        super().__init__(master, **kwargs)
        self._bind_keyboard_shortcuts()

    def _bind_keyboard_shortcuts(self) -> None:
        """Bind keyboard shortcuts for text editing."""
        # Remove word before cursor
        self.bind("<Control-BackSpace>", self._remove_word)
        self.bind("<Control-w>", self._remove_word)

    def _remove_word(self, event=None):  # noqa: ARG002
        """Remove the word before the cursor.

        This mimics the behavior of Ctrl+Backspace in most text editors,
        removing the word before the cursor position.
        """
        text = self.get()
        cursor_index = self.index(tk.INSERT)

        # Use regex to remove trailing word and whitespace
        new_before = re.sub(r"\w+\W*$", "", text[:cursor_index])

        # Replace text up to cursor
        self.delete(0, cursor_index)
        self.insert(0, new_before)

        # Prevent the event from propagating (avoid dialog-level handlers)
        return "break"

    def set_text(self, text: str) -> None:
        """Set the entry text, replacing any existing content.

        Args:
            text: The text to set
        """
        self.delete(0, tk.END)
        self.insert(0, text)
