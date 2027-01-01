"""The watcher must come back by itself after an aw-server outage, without a click."""

import socket
import time
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

import aw_watcher_afk_prompt.__main__ as main
import aw_watcher_afk_prompt.dialog as aw_dialog
from aw_watcher_afk_prompt.core import AWAfkPromptError

REFUSED = requests.exceptions.ConnectionError("Connection refused")


def _unresolved(errno: int) -> requests.exceptions.ConnectionError:
    """What requests really raises when the host name does not resolve."""
    with patch("socket.getaddrinfo", side_effect=socket.gaierror(errno, "name trouble")):
        try:
            requests.get("http://aw.invalid:5600/", timeout=1)
        except requests.exceptions.ConnectionError as e:
            return e
    raise AssertionError("resolved")


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(f"{status} error", response=response)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The naps taken; the clock moves by them only."""
    slept: list[float] = []
    monkeypatch.setattr(main, "time", SimpleNamespace(sleep=slept.append, monotonic=lambda: sum(slept)))
    return slept


@pytest.fixture
def boxes(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> list[float]:
    """When the outage box was shown."""
    shown: list[float] = []
    monkeypatch.setattr(main.aw_dialog, "show_outage_warning", lambda *a: shown.append(sum(sleeps)))  # noqa: ARG005
    return shown


def _server_gives(monkeypatch: pytest.MonkeyPatch, *outcomes: object) -> None:
    monkeypatch.setattr(main, "AWAfkPromptClient", MagicMock(side_effect=outcomes))


class TestServerDownAtStart:
    """Giving up ended in a modal error box, which kept systemd from restarting."""

    @pytest.mark.parametrize("error", [REFUSED, _http_error(503), _unresolved(socket.EAI_AGAIN)])
    def test_waits_as_long_as_it_takes(self, monkeypatch, sleeps, boxes, caplog, error) -> None:
        sentinel = object()
        _server_gives(monkeypatch, *[error] * 100, sentinel)
        assert main.get_state_retries(MagicMock(), attempts=None) is sentinel
        assert max(sleeps) <= 10
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
        assert boxes == [300], "one box, after five minutes"

    def test_no_box_for_a_short_wait(self, monkeypatch, boxes) -> None:
        _server_gives(monkeypatch, *[REFUSED] * 20, object())
        main.get_state_retries(MagicMock(), attempts=None)
        assert boxes == []

    @pytest.mark.parametrize(
        "error",
        [
            _unresolved(socket.EAI_NONAME),
            requests.exceptions.InvalidURL("no host"),
            _http_error(401),
            _http_error(404),
        ],
    )
    def test_what_never_passes_is_fatal(self, monkeypatch, sleeps, boxes, error) -> None:
        """Waiting for it would look like a watcher that works."""
        _server_gives(monkeypatch, *[error] * 3)
        with pytest.raises(type(error)):
            main.get_state_retries(MagicMock(), attempts=None)
        assert sleeps == boxes == []

    def test_gives_up_when_told_to(self, monkeypatch, sleeps) -> None:
        """Someone is waiting for --backfill-only."""
        _server_gives(monkeypatch, *[REFUSED] * 11)
        with pytest.raises(AWAfkPromptError):
            main.get_state_retries(MagicMock(), attempts=10)
        assert len(sleeps) <= 10


@pytest.mark.parametrize(
    "error", [requests.exceptions.ChunkedEncodingError("cut off"), requests.exceptions.JSONDecodeError("", "", 0)]
)
def test_an_answer_cut_short_is_server_trouble(error) -> None:
    """A server going down mid-answer must not end in the modal error box either."""
    assert isinstance(error, main.SERVER_ERRORS)


def test_server_answers() -> None:
    assert main._server_answers(MagicMock())
    assert not main._server_answers(MagicMock(get_info=MagicMock(side_effect=REFUSED)))
    # Closes the box, so that the retry can report it
    assert main._server_answers(MagicMock(get_info=MagicMock(side_effect=_http_error(401))))


def test_outage_warning_closes_once_the_server_is_back(monkeypatch) -> None:
    """Nobody may be there to click OK, and nothing else runs until it is closed."""
    try:
        aw_dialog.get_root()
    except tk.TclError:  # pragma: no cover - depends on the test environment
        pytest.skip("No display available")
    monkeypatch.setattr(aw_dialog.OutageDialog, "POLL_INTERVAL_MS", 20)
    # Never flash a window onto the screen of whoever runs the tests
    for name in ("wait_visibility", "grab_set", "wm_deiconify"):
        monkeypatch.setattr(aw_dialog.OutageDialog, name, lambda self, *a, **kw: None)  # noqa: ARG005
    answers = iter([False, False, True])
    asked: list[float] = []

    def server_is_back() -> bool:
        asked.append(time.monotonic())
        return next(answers)

    # A safety net: without it a dialog that stays open would hang the test run.
    bail_out = aw_dialog.get_root().after(5000, lambda: [w.destroy() for w in aw_dialog.get_root().winfo_children()])
    aw_dialog.show_outage_warning("title", "message", server_is_back)
    aw_dialog.get_root().after_cancel(bail_out)
    assert len(asked) == 3
