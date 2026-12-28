"""Passive activities: video calls and media players.

Sitting in a call or in front of a film looks like absence after absence to the
AFK feed. Those absences are recognised from the window (or browser tab) the user
was in, asked about once, and posted one by one with the same answer.
"""

import datetime
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import aw_core
import pytest

import aw_watcher_afk_prompt.__main__ as main
from aw_watcher_afk_prompt.config import DEFAULT_CONFIG
from aw_watcher_afk_prompt.core import DATA_KEY, AWAfkPromptClient, AWAfkPromptState
from aw_watcher_afk_prompt.passive import (
    DEFAULT_ACTIVITY,
    MAX_GROUP_AWAY,
    MAX_HOLD,
    PASSIVE_KEY,
    LearnedPatterns,
    PassiveDetection,
    PassiveHold,
    Sighting,
    classify_gap,
    clip_to_parts,
    context_of,
    group_passive_gaps,
    ongoing_sighting,
    parts_of,
    split_lines,
    suggest_pattern,
    suggestion_of,
)

FIRST_DATE = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
INF = 1000 * 365 * 24 * 60 * 60
PRESENCE = datetime.timedelta(seconds=300)
JITSI = "Weekly sync | Jitsi Meet - Chromium"
JITSI_TAB = "Weekly sync | Jitsi Meet"


def _at(seconds: float) -> datetime.datetime:
    return FIRST_DATE + datetime.timedelta(seconds=seconds)


def _afk(start: float, duration: float, status: str) -> aw_core.Event:
    return aw_core.Event(timestamp=_at(start), duration=duration, data={"status": status})


def _window(start: float, duration: float, title: str, app: str = "chromium") -> aw_core.Event:
    return aw_core.Event(timestamp=_at(start), duration=duration, data={"app": app, "title": title})


def _tab(start: float, duration: float, title: str, url: str, audible: bool = False) -> aw_core.Event:
    return aw_core.Event(timestamp=_at(start), duration=duration, data={"title": title, "url": url, "audible": audible})


def _gap(start: float, duration: float) -> aw_core.Event:
    return aw_core.Event(timestamp=_at(start), duration=datetime.timedelta(seconds=duration), data={})


def _default(**kwargs) -> PassiveDetection:
    config = tomllib.loads(DEFAULT_CONFIG)
    return PassiveDetection.from_config(
        config["passive_patterns"],
        merge_minutes=kwargs.get("merge_minutes", config["call_merge"]),
        call_activity=kwargs.get("call_activity", config["call_activity"]),
        learned=kwargs.get("learned", {}),
        glance_seconds=kwargs.get("glance_seconds", config["call_glance"]),
    )


def _end(event: aw_core.Event) -> datetime.datetime:
    return event.timestamp + event.duration


# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "texts",
    [
        ("Weekly sync | Jitsi Meet - Chromium",),
        ("Pycal | Jitsi Meet — Mozilla Firefox",),
        ("Meet - abc-defg-hij - Google Chrome",),
        ("Meet – Sprint planning - Chromium",),
        ("Zoom Meeting",),
        ("Zoom Webinar",),
        ("Meeting with Kari Nordmann | Microsoft Teams",),
        ("Call with Kari Nordmann | Microsoft Teams",),
        ("Huddle: #ops - Acme - Slack",),
    ],
)
def test_default_patterns_recognise_calls(texts: tuple[str, ...]) -> None:
    pattern = _default().match(*texts)
    assert pattern is not None
    assert pattern.activity == "video-call"


@pytest.mark.parametrize(
    "texts",
    [
        ("MPlayer", "MPlayer"),  # (title, app), as the window watcher reports it
        ("Planes - Fire and Rescue.mp4 - mpv", "mpv"),
        ("film.mkv - VLC media player", "vlc"),
        ("mplayer Planes\\ -\\ Fire.mp4", "foot"),  # a terminal titled after the command running in it
        ("Beethoven 9 - YouTube - Chromium", "org.chromium.Chromium"),
        ("Beethoven 9 - YouTube", "https://www.youtube.com/watch?v=x"),  # a browser tab: (title, url)
        ("Netflix - Chromium", "org.chromium.Chromium"),
    ],
)
def test_default_patterns_recognise_media_players(texts: tuple[str, ...]) -> None:
    pattern = _default().match(*texts)
    assert pattern is not None
    assert pattern.activity == "watching-video"


@pytest.mark.parametrize(
    "title",
    [
        "Jitsi Meet - Chromium",  # the start page, not a room
        "Google Meet - Chromium",
        "Microsoft Teams",
        "Chat | Kari Nordmann | Microsoft Teams",
        "Zoom Workplace",
        "Slack | #ops | Acme",
        "Element [3] | PyCal Team - Chromium",
        "Leaders have 'frank' call with Putin | World news - Chromium",
        "YouTube - Chromium",  # the start page: browsing, not watching
        "mpv.conf - GNU Emacs",
        "meeting-notes.md - GNU Emacs",
        "",
    ],
)
def test_default_patterns_leave_other_windows_alone(title: str) -> None:
    assert _default().match(title, "emacs") is None


def test_no_patterns_disables_detection() -> None:
    detection = PassiveDetection.from_config([], merge_minutes=15, call_activity="ask")
    assert not detection.enabled
    assert detection.match(JITSI) is None


def test_a_broken_pattern_is_skipped_not_fatal(caplog: pytest.LogCaptureFixture) -> None:
    detection = PassiveDetection.from_config(
        [["([unclosed", "video-call"], ["Jitsi Meet", "video-call"]], merge_minutes=15, call_activity="ask"
    )
    assert detection.match(JITSI) is not None
    assert "([unclosed" in caplog.text


@pytest.mark.parametrize("empty", ["", "   "])
def test_an_empty_pattern_matches_nothing(empty: str, caplog: pytest.LogCaptureFixture) -> None:
    # re.compile("") matches every string: every absence would be a call.
    detection = PassiveDetection.from_config([[empty, "video-call"]], merge_minutes=15, call_activity="ask")
    assert not detection.enabled
    assert detection.match("meeting-notes.md - GNU Emacs") is None
    assert "empty" in caplog.text


def test_call_activity_log_posts_unasked() -> None:
    assert _default().ask
    assert not _default(call_activity="log").ask


def test_unknown_call_activity_falls_back_to_asking(caplog: pytest.LogCaptureFixture) -> None:
    assert _default(call_activity="video-call").ask
    assert "call_activity" in caplog.text


def test_learned_patterns_are_used() -> None:
    detection = _default(learned={r"meet\.example\.com": "customer call"})
    pattern = detection.match("Room 4 - Chromium", "https://meet.example.com/room4")
    assert pattern is not None
    assert pattern.activity == "customer call"


# ---------------------------------------------------------------------------
# Was a gap spent in a passive activity?
# ---------------------------------------------------------------------------


def test_gap_in_a_call_window_is_a_call() -> None:
    # The window watcher goes quiet while AFK: the window focused when the
    # absence began is what was going on.
    windows = [_window(0, 300, "terminal"), _window(300, 300, JITSI)]
    assert classify_gap(_gap(600, 400), windows, [], _default()) == Sighting(JITSI, "video-call")


@pytest.mark.parametrize(
    "title",
    [
        "user@host:~/media/video$ mplayer Planes\\ -\\ Fire.mp4",
        "user@host:~/media/video/Season 01mplayer Skimmer\\ -\\ s01e08.m4v",
    ],
)
def test_a_shell_prompt_naming_the_last_command_is_not_a_film(title: str) -> None:
    # Such a title is set by the prompt, so the player has exited; the terminal
    # keeps it until the next command, for days if need be.
    assert _default().match(title, "foot") is None


def test_the_night_after_a_film_is_not_part_of_the_film() -> None:
    # Observed: the film ended, the lid was closed seconds later, and the ten
    # hours until the next morning counted as more of the film.
    windows = [_window(0, 600, "MPlayer", app="MPlayer"), _window(1000, 100, "MPlayer", app="MPlayer")]
    film, night = _gap(600, 400), _gap(1103, 36559)
    groups = _group([film, night], windows)
    assert [(g.timestamp, g.duration) for g in groups] == [(g.timestamp, g.duration) for g in (film, night)]
    assert [suggestion_of(g) for g in groups] == ["watching-video", None]
    assert PASSIVE_KEY not in groups[1].data


def test_an_absence_as_long_as_the_hold_limit_still_counts() -> None:
    windows = [_window(0, 600, "MPlayer", app="MPlayer")]
    (group,) = _group([_gap(600, MAX_HOLD.total_seconds())], windows)
    assert suggestion_of(group) == "watching-video"


def test_a_long_absence_in_a_known_player_offers_no_pattern_to_learn() -> None:
    (gap,) = _group([_gap(600, MAX_HOLD.total_seconds() + 60)], [_window(0, 600, "film.mkv - mpv", app="mpv")])
    assert suggestion_of(gap) is None
    assert suggest_pattern(context_of(gap)) == ""


def test_default_suggestions_are_single_keywords() -> None:
    # Answers may be read as space-separated keywords, e.g. as Timewarrior tags.
    assert all(len(p.activity.split()) == 1 for p in _default().patterns)
    assert len(DEFAULT_ACTIVITY.split()) == 1


def test_gap_in_another_window_is_not_a_call() -> None:
    windows = [_window(0, 300, JITSI), _window(300, 300, "terminal")]
    assert classify_gap(_gap(1200, 400), windows, [], _default()) is None


def test_a_glance_away_from_the_call_does_not_end_it() -> None:
    # A look at the chat just before sitting back to listen: the call window
    # was in focus a minute earlier.
    windows = [_window(0, 540, JITSI), _window(540, 60, "Slack | #ops | Acme")]
    assert classify_gap(_gap(600, 400), windows, [], _default()) == Sighting(JITSI, "video-call")


def test_the_window_in_focus_wins_over_blips_with_the_same_timestamp() -> None:
    # Observed: zero-length events of other windows logged at the very moment
    # of the one that then stayed in focus until the absence began.
    windows = [_window(300, 300, JITSI), _window(300, 0, "notes.md - GNU Emacs", app="emacs")]
    assert classify_gap(_gap(600, 400), windows, [], _default(glance_seconds=0)) == Sighting(JITSI, "video-call")
    windows.reverse()
    assert classify_gap(_gap(600, 400), windows, [], _default(glance_seconds=0)) == Sighting(JITSI, "video-call")


def test_call_window_reported_during_the_gap_counts() -> None:
    # Window watchers that keep reporting while AFK (aw-watcher-window on X11).
    windows = [_window(0, 600, "terminal"), _window(650, 350, JITSI)]
    assert classify_gap(_gap(600, 400), windows, [], _default()) == Sighting(JITSI, "video-call")


def test_a_call_ringing_during_an_absence_does_not_make_it_a_call() -> None:
    # On X11 the window watcher keeps reporting: a call nobody answered pops up
    # ten minutes into lunch.
    windows = [_window(0, 600, "terminal"), _window(1200, 40, JITSI), _window(1240, 1000, "terminal")]
    assert classify_gap(_gap(600, 1800), windows, [], _default()) is None


def test_a_player_opened_just_after_sitting_back_counts_without_glances() -> None:
    windows = [_window(0, 600, "terminal"), _window(603, 300, "film.mkv - mpv", app="mpv")]
    sighting = classify_gap(_gap(600, 400), windows, [], _default(glance_seconds=0))
    assert sighting == Sighting("film.mkv - mpv", "watching-video")


def test_a_window_left_long_before_the_absence_says_nothing_about_it() -> None:
    # The window watcher died during a call, and the user left a day later.
    windows = [_window(0, 600, JITSI)]
    assert classify_gap(_gap(100_000, 400), windows, [], _default()) is None
    (gap,) = _group([_gap(100_000, 400)], windows)
    assert suggestion_of(gap) is None
    assert context_of(gap) is None, "nor is it suggested for the Call/video button"


def test_a_window_watcher_lagging_a_little_still_counts() -> None:
    windows = [_window(0, 600, JITSI)]
    assert classify_gap(_gap(600 + 299, 400), windows, [], _default()) == Sighting(JITSI, "video-call")
    assert classify_gap(_gap(600 + 301, 400), windows, [], _default()) is None
    minute = datetime.timedelta(minutes=1)
    assert classify_gap(_gap(600 + 299, 400), windows, [], _default(), presence=minute) is None


def test_call_window_after_the_gap_does_not_count() -> None:
    windows = [_window(0, 1200, "terminal"), _window(1600, 300, JITSI)]
    assert classify_gap(_gap(1200, 400), windows, [], _default()) is None


def test_an_audible_call_tab_counts_while_another_window_is_focused() -> None:
    # The browser extension reports the browser's active tab whether the
    # browser is focused or not, and whether the user is AFK or not.
    windows = [_window(0, 1200, "notes.md - GNU Emacs", app="emacs")]
    tabs = [
        _tab(0, 900, JITSI_TAB, "https://meet.jit.si/weekly", audible=False),
        _tab(900, 700, JITSI_TAB, "https://meet.jit.si/weekly", audible=True),
    ]
    assert classify_gap(_gap(1200, 400), windows, tabs, _default()) == Sighting(JITSI_TAB, "video-call")


def test_a_silent_tab_in_an_unfocused_browser_does_not_count() -> None:
    # A paused YouTube video left in the browser behind the editor.
    windows = [_window(0, 1200, "notes.md - GNU Emacs", app="emacs")]
    tabs = [_tab(0, 1600, "Beethoven 9 - YouTube", "https://www.youtube.com/watch?v=x", audible=False)]
    assert classify_gap(_gap(1200, 400), windows, tabs, _default()) is None


# ---------------------------------------------------------------------------
# Grouping the absences of one call
# ---------------------------------------------------------------------------


def _call_morning() -> tuple[list[aw_core.Event], list[aw_core.Event]]:
    """Three absences in one Jitsi call, each ended by a brief mouse wiggle."""
    afk = [
        _afk(0, 600, "not-afk"),
        _afk(600, 400, "afk"),
        _afk(1000, 60, "not-afk"),
        _afk(1060, 500, "afk"),
        _afk(1560, 60, "not-afk"),
        _afk(1620, 700, "afk"),
        _afk(2320, 900, "not-afk"),
    ]
    windows = [_window(0, 600, JITSI), _window(1000, 60, JITSI), _window(1560, 60, JITSI), _window(2320, 900, "mail")]
    return afk, windows


def _group(gaps, windows, tabs=(), seen=(), answered=(), **kwargs) -> list[aw_core.Event]:
    return group_passive_gaps(gaps, windows, list(tabs), _default(**kwargs), seen=list(seen), answered=answered)


def test_absences_of_one_call_are_asked_about_once_but_kept_apart() -> None:
    gaps = [_gap(600, 400), _gap(1060, 500), _gap(1620, 700)]
    _, windows = _call_morning()
    grouped = _group(gaps, windows)
    assert len(grouped) == 1
    group = grouped[0]
    assert group.timestamp == _at(600)
    assert _end(group) == _at(2320)
    assert group.data[PASSIVE_KEY] == JITSI
    assert suggestion_of(group) == "video-call"
    # Only the away time is posted: the not-afk minutes between stay out.
    assert [(p.timestamp, _end(p)) for p in parts_of(group)] == [
        (_at(600), _at(1000)),
        (_at(1060), _at(1560)),
        (_at(1620), _at(2320)),
    ]


def test_a_lone_call_gap_is_a_group_of_one() -> None:
    grouped = _group([_gap(600, 400)], [_window(0, 600, JITSI)])
    assert [(g.timestamp, g.duration) for g in grouped] == [(_at(600), datetime.timedelta(seconds=400))]
    assert len(parts_of(grouped[0])) == 1


def test_ordinary_gaps_pass_through() -> None:
    gaps = [_gap(600, 400), _gap(1060, 500)]
    windows = [_window(0, 600, "terminal"), _window(1000, 60, "terminal")]
    grouped = _group(gaps, windows)
    assert [(g.timestamp, g.duration) for g in grouped] == [(g.timestamp, g.duration) for g in gaps]
    assert all(PASSIVE_KEY not in g.data for g in grouped)
    assert parts_of(grouped[0]) == [grouped[0]]
    assert suggestion_of(grouped[0]) is None


def test_a_night_in_pieces_is_one_question_without_a_suggestion() -> None:
    # A paused player in focus, and something touching the machine every 80 minutes.
    starts = [600 + i * 4860 for i in range(6)]
    windows = [_window(s - 60, 60, "MPlayer", app="MPlayer") for s in starts]
    (night,) = _group([_gap(s, 4800) for s in starts], windows)
    assert len(parts_of(night)) == 6
    assert suggestion_of(night) is None, "not filled in, and never logged unasked"
    (evening,) = _group([_gap(s, 4800) for s in starts[:3]], windows)
    assert suggestion_of(evening) == "watching-video"
    assert MAX_GROUP_AWAY == 3 * datetime.timedelta(seconds=4800)


def test_what_was_already_answered_counts_towards_the_limit() -> None:
    # The watcher runs through the night: each pair of pieces is answered or
    # logged before the next one comes.
    starts = [600 + i * 4860 for i in range(6)]
    windows = [_window(s - 60, 60, "film.mkv - mpv", app="mpv") for s in starts]
    answered: list[aw_core.Event] = []
    suggested = []
    for s in starts:
        (group,) = _group([_gap(s, 4800)], windows, answered=answered)
        suggested.append(suggestion_of(group))
        answered += parts_of(group)
    assert suggested == ["watching-video"] * 3 + [None] * 3
    # ... but neither the film of the evening before nor a call does.
    (later,) = _group([_gap(starts[-1] + 9000, 4800)], [_window(starts[-1] + 8940, 60, "MPlayer")], answered=answered)
    assert suggestion_of(later) == "watching-video"
    (call,) = _group([_gap(starts[-1] + 4860, 4800)], [_window(starts[-1] + 4800, 60, JITSI)], answered=answered)
    assert suggestion_of(call) == "video-call"


def test_different_kinds_of_passive_activity_are_not_grouped() -> None:
    gaps = [_gap(600, 400), _gap(1060, 500)]
    windows = [_window(0, 600, JITSI), _window(1000, 60, "MPlayer", app="MPlayer")]
    assert len(_group(gaps, windows)) == 2


def test_gaps_too_far_apart_are_not_grouped() -> None:
    gaps = [_gap(600, 400), _gap(1000 + 16 * 60, 500)]
    windows = [_window(0, 600, JITSI), _window(1000, 16 * 60, JITSI)]
    assert len(_group(gaps, windows, merge_minutes=15)) == 2


def test_an_ordinary_gap_in_between_breaks_the_group() -> None:
    gaps = [_gap(600, 400), _gap(1660, 500), _gap(2620, 700)]
    windows = [_window(0, 600, JITSI), _window(1000, 660, "terminal"), _window(2160, 460, JITSI)]
    assert [g.timestamp for g in _group(gaps, windows)] == [_at(600), _at(1660), _at(2620)]


def test_an_answered_period_in_between_is_not_swallowed() -> None:
    gaps = [_gap(600, 400), _gap(1060, 500)]
    windows = [_window(0, 600, JITSI), _window(1000, 60, JITSI)]
    assert len(_group(gaps, windows, seen=[(_at(1010), _at(1050))])) == 2


def test_an_ordinary_gap_carries_what_was_in_front_of_the_user() -> None:
    windows = [_window(0, 600, "Room 4 - Chromium")]
    tabs = [_tab(0, 1000, "Room 4", "https://meet.example.com/room4")]
    (gap,) = _group([_gap(600, 400)], windows, tabs)
    assert suggest_pattern(gap.data["_context"]) == r"meet\.example\.com"


# ---------------------------------------------------------------------------
# Teaching it a new platform
# ---------------------------------------------------------------------------


def test_suggested_pattern_for_a_browser_tab_is_its_host() -> None:
    context = {"title": "Room 4 - Chromium", "app": "chromium", "url": "https://meet.example.com/room4"}
    assert suggest_pattern(context) == r"meet\.example\.com"


def test_suggested_pattern_for_an_application_is_its_name() -> None:
    assert suggest_pattern({"title": "Celluloid", "app": "io.github.celluloid_player.Celluloid"}) == (
        r"^io\.github\.celluloid_player\.Celluloid$"
    )


def test_learned_patterns_are_stored_and_read_back(tmp_path: Path) -> None:
    store = LearnedPatterns(tmp_path / "passive_patterns.json")
    assert store.load() == {}
    store.add(r"meet\.example\.com", "customer call")
    assert json.loads((tmp_path / "passive_patterns.json").read_text()) == {r"meet\.example\.com": "customer call"}
    assert LearnedPatterns(tmp_path / "passive_patterns.json").load() == {r"meet\.example\.com": "customer call"}


@pytest.mark.parametrize("bad", ["", "([unclosed"])
def test_a_bad_learned_pattern_is_refused(tmp_path: Path, bad: str) -> None:
    store = LearnedPatterns(tmp_path / "passive_patterns.json")
    with pytest.raises(ValueError):
        store.add(bad, "video-call")
    assert store.load() == {}


def test_client_learns_a_pattern_at_once(tmp_path: Path) -> None:
    client = AWAfkPromptClient.__new__(AWAfkPromptClient)
    client.passive = _default()
    client.learned_patterns = LearnedPatterns(tmp_path / "p.json")
    assert client.learn_passive(r"meet\.example\.com", "customer call") is None
    assert client.passive.match("https://meet.example.com/x").activity == "customer call"
    assert "Bad pattern" in client.learn_passive("([", "x")


# ---------------------------------------------------------------------------
# Splitting the answer per absence, and posting only the away time
# ---------------------------------------------------------------------------


def test_split_lines_start_one_line_per_absence() -> None:
    _, windows = _call_morning()
    (group,) = _group([_gap(600, 400), _gap(1060, 500), _gap(1620, 700)], windows)
    assert split_lines(group) == [
        ("video-call", _at(600), _at(1060)),
        ("video-call", _at(1060), _at(1620)),
        ("video-call", _at(1620), _at(2320)),
    ]


def test_no_split_lines_for_a_single_absence() -> None:
    assert split_lines(_gap(600, 400)) is None


def test_split_answer_is_clipped_to_the_absences() -> None:
    parts = [_gap(600, 400), _gap(1060, 500), _gap(1620, 700)]
    lines = [("call", _at(600), _at(1300)), ("coffee", _at(1300), _at(1620)), ("call", _at(1620), _at(2320))]
    assert clip_to_parts(lines, parts) == [
        ("call", _at(600), _at(1000)),
        ("call", _at(1060), _at(1300)),
        ("coffee", _at(1300), _at(1560)),
        ("call", _at(1620), _at(2320)),
    ]


# ---------------------------------------------------------------------------
# Through the client: one question per call, every absence posted
# ---------------------------------------------------------------------------


# These timelines lie in 1970, so to the watcher the user is away right now; the
# scans therefore run in while-afk mode, which still reports completed gaps.
def _client(
    afk: list[aw_core.Event],
    windows: list[aw_core.Event],
    detection: PassiveDetection,
    tabs: list[aw_core.Event] | None = None,
) -> AWAfkPromptClient:
    inst = AWAfkPromptClient.__new__(AWAfkPromptClient)
    inst.client = MagicMock()
    inst.bucket_id = "aw-watcher-afk-prompt_test"
    inst.afk_bucket_id = "aw-watcher-afk_test"
    inst.lid_bucket_id = None
    inst.window_bucket_id = "aw-watcher-window_test"
    inst.web_bucket_ids = ["aw-watcher-web-chrome_test"] if tabs is not None else []
    inst.history_limit = 100
    inst.presence_timeout = 300
    inst.passive = detection
    inst.last_answer_at = None

    def get_events(bucket_id, limit=100, start=None, end=None):
        events = {inst.afk_bucket_id: afk, inst.window_bucket_id: windows}.get(bucket_id, tabs or [])
        if start is not None:
            events = [e for e in events if e.timestamp + e.duration >= start]
        if end is not None:
            events = [e for e in events if e.timestamp <= end]
        return sorted(events, key=lambda e: e.timestamp, reverse=True)[:limit]

    inst.client.get_events.side_effect = get_events
    inst.state = AWAfkPromptState([])
    return inst


def _scan(client: AWAfkPromptClient) -> list[aw_core.Event]:
    return list(client.get_new_afk_events_to_note(seconds=INF, durration_thresh=300, include_while_afk=True))


def _posted(client: AWAfkPromptClient) -> list[tuple]:
    return [
        (c.args[1].timestamp, _end(c.args[1]), c.args[1].data.get(DATA_KEY), c.args[1].data.get(PASSIVE_KEY))
        for c in client.client.insert_event.call_args_list
    ]


def test_scan_reports_a_call_as_one_question() -> None:
    afk, windows = _call_morning()
    found = _scan(_client(afk, windows, _default()))
    assert [(f.timestamp, _end(f), f.data.get(PASSIVE_KEY)) for f in found] == [(_at(600), _at(2320), JITSI)]


def test_scan_without_detection_reports_every_gap() -> None:
    afk, windows = _call_morning()
    detection = PassiveDetection.from_config([], merge_minutes=15, call_activity="ask")
    assert len(_scan(_client(afk, windows, detection))) == 3


def test_answer_is_posted_for_every_absence_and_nothing_is_asked_again() -> None:
    afk, windows = _call_morning()
    client = _client(afk, windows, _default())
    (group,) = _scan(client)
    client.post_event(group, "standup")
    assert _posted(client) == [
        (_at(600), _at(1000), "standup", JITSI),
        (_at(1060), _at(1560), "standup", JITSI),
        (_at(1620), _at(2320), "standup", JITSI),
    ]
    # Nothing private (the parts, the suggestion) reaches the bucket.
    assert all(not k.startswith("_") for c in client.client.insert_event.call_args_list for k in c.args[1].data)
    assert client.last_answer_at is not None
    assert _scan(client) == []


def test_split_answer_is_posted_per_absence() -> None:
    afk, windows = _call_morning()
    client = _client(afk, windows, _default())
    (group,) = _scan(client)
    activities = [
        SimpleNamespace(description="standup", start_time=_at(600), duration_minutes=15, duration_seconds=0),
        SimpleNamespace(description="coffee", start_time=_at(1500), duration_minutes=13, duration_seconds=40),
    ]
    client.post_split_events(group, activities)
    assert [p[:3] for p in _posted(client)] == [
        (_at(600), _at(1000), "standup"),
        (_at(1060), _at(1500), "standup"),
        (_at(1500), _at(1560), "coffee"),
        (_at(1620), _at(2320), "coffee"),
    ]
    assert _scan(client) == []


def test_unasked_post_is_no_evidence_that_someone_is_here() -> None:
    afk, windows = _call_morning()
    client = _client(afk, windows, _default())
    (group,) = _scan(client)
    client.post_event(group, "video-call", answered=False)
    assert client.last_answer_at is None
    assert len(_posted(client)) == 3


def test_scan_finds_a_call_in_an_unfocused_browser() -> None:
    afk, _ = _call_morning()
    windows = [_window(0, 3000, "notes.md - GNU Emacs", app="emacs")]
    tabs = [_tab(0, 3000, JITSI_TAB, "https://meet.jit.si/weekly", audible=True)]
    found = _scan(_client(afk, windows, _default(), tabs=tabs))
    assert [f.data.get(PASSIVE_KEY) for f in found] == [JITSI_TAB]


# Without backfill a scan covers the newest few AFK events only, but absences
# deferred by earlier scans are still reported by it.


def _scan_shallow(client: AWAfkPromptClient) -> list[aw_core.Event]:
    return list(client.get_new_afk_events_to_note(seconds=60, durration_thresh=300, include_while_afk=True))


def _client_with_a_deferred_call(in_browser: bool = False) -> AWAfkPromptClient:
    """The absences of a call were deferred, and the AFK feed has since moved on."""
    afk, windows = _call_morning()
    tabs = None
    if in_browser:
        windows = [_window(0, 3000, "notes.md - GNU Emacs", app="emacs")]
        tabs = [_tab(0, 2400, JITSI_TAB, "https://meet.jit.si/weekly", audible=True)]
    client = _client(afk, windows, _default(), tabs=tabs)
    assert _scan_shallow(client) == []
    afk += [_afk(4000 + 100 * i, 90, "not-afk") for i in range(20)]
    windows.append(_window(4000, 2000, "mail"))
    return client


def _fetches(client: AWAfkPromptClient, bucket_id: str) -> list[dict]:
    return [c.kwargs for c in client.client.get_events.call_args_list if c.args[0] == bucket_id]


@pytest.mark.parametrize(("in_browser", "title"), [(False, JITSI), (True, JITSI_TAB)])
def test_deferred_absences_of_a_call_are_one_question(in_browser: bool, title: str) -> None:
    found = _scan_shallow(_client_with_a_deferred_call(in_browser))
    assert [(f.timestamp, _end(f), f.data.get(PASSIVE_KEY)) for f in found] == [(_at(600), _at(2320), title)]


def test_events_around_a_deferred_absence_are_fetched_once_and_bounded() -> None:
    client = _client_with_a_deferred_call(in_browser=True)
    buckets = (client.window_bucket_id, *client.web_bucket_ids)
    for bucket in buckets:
        around = [f for f in _fetches(client, bucket) if "end" in f]
        assert len(around) == 3  # one for each absence
        assert all(f["end"] - f["start"] < datetime.timedelta(minutes=30) for f in around)
    client.client.get_events.reset_mock()
    assert len(_scan_shallow(client)) == len(_scan_shallow(client)) == 1
    for bucket in buckets:
        # Only the newest batch, once per scan.
        assert [f["start"] >= _at(4000) for f in _fetches(client, bucket)] == [True, True]


def test_only_the_beginning_of_a_very_long_deferred_absence_is_fetched() -> None:
    client = _client([], [], _default())
    client.state._deferred = [_gap(600, 3 * 24 * 3600)]
    _scan_shallow(client)
    _, around = _fetches(client, client.window_bucket_id)
    assert around["end"] == _at(600) + MAX_HOLD


def test_a_failed_fetch_around_a_deferred_absence_is_tried_again() -> None:
    from requests.exceptions import ConnectionError

    client = _client_with_a_deferred_call()
    client.state.deferred_context.clear()  # as if the server had been down since they were deferred
    working = client.client.get_events.side_effect

    def failing(bucket_id, **kwargs):
        if kwargs.get("end") is not None:
            raise ConnectionError("down")
        return working(bucket_id, **kwargs)

    client.client.get_events.side_effect = failing
    assert len(_scan_shallow(client)) == 3
    client.client.get_events.side_effect = working
    assert len(_scan_shallow(client)) == 1


def test_a_failed_fetch_does_not_hide_what_is_known_about_other_absences() -> None:
    from requests.exceptions import ConnectionError

    client = _client_with_a_deferred_call()
    del client.state.deferred_context[(_at(600), client.window_bucket_id)]
    client.client.get_events.side_effect = _failing_when(client, lambda kwargs: "end" in kwargs, ConnectionError)
    found = _scan_shallow(client)
    assert [(f.timestamp, f.data.get(PASSIVE_KEY)) for f in found] == [(_at(600), None), (_at(1060), JITSI)]


# An ordinary absence a day after the call, with no window reported around it.
LATER = 100_000


def _failing_when(client: AWAfkPromptClient, condition, error: type[Exception]):
    """get_events, raising ``error`` for window and browser fetches whose arguments meet ``condition``."""
    working = client.client.get_events.side_effect

    def get_events(bucket_id, **kwargs):
        if bucket_id != client.afk_bucket_id and condition(kwargs):
            raise error("down")
        return working(bucket_id, **kwargs)

    return get_events


@pytest.mark.parametrize("in_browser", [False, True])
@pytest.mark.parametrize("trouble", ["scan fetch fails", "context fetch fails", "nothing reported"])
def test_a_deferred_call_says_nothing_about_a_later_absence(trouble: str, in_browser: bool) -> None:
    from requests.exceptions import ConnectionError

    afk, windows = _call_morning()
    windows.pop()  # the call window is the last one reported
    tabs = None
    if in_browser:
        windows = [_window(0, 2400, "notes.md - GNU Emacs", app="emacs")]
        tabs = [_tab(0, 2400, JITSI_TAB, "https://meet.jit.si/weekly", audible=True)]
    client = _client(afk, windows, _default(), tabs=tabs)
    assert _scan_shallow(client) == []
    afk += [_afk(4000 + 100 * i, 90, "not-afk") for i in range(20)]
    afk += [_afk(LATER - 600, 600, "not-afk"), _afk(LATER + 1000, 600, "not-afk")]

    if trouble == "scan fetch fails":
        client.client.get_events.side_effect = _failing_when(client, lambda k: "end" not in k, ConnectionError)
        found = _scan(client)
    else:
        if trouble == "context fetch fails":
            client.client.get_events.side_effect = _failing_when(
                client, lambda k: "end" in k and k["start"] > _at(LATER / 2), ConnectionError
            )
        _scan_shallow(client)  # defers the later absence as well
        found = _scan_shallow(client)

    (later,) = [f for f in found if f.timestamp == _at(LATER)]
    assert later.data.get(PASSIVE_KEY) is None
    assert context_of(later) is None
    # ... while the call itself is still one question.
    call = [(f.timestamp, _end(f)) for f in found if f.data.get(PASSIVE_KEY)]
    assert call == [(_at(600), _at(2320))]


def test_events_around_an_answered_deferred_absence_are_dropped() -> None:
    client = _client_with_a_deferred_call()
    (group,) = _scan_shallow(client)
    assert client.state.deferred_context
    client.post_event(group, "standup")
    assert _scan_shallow(client) == []
    assert client.state.deferred_context == {}


# ---------------------------------------------------------------------------
# Is a passive activity going on right now?
# ---------------------------------------------------------------------------

NOW = datetime.datetime(2026, 6, 7, 12, 0, tzinfo=datetime.UTC)


def _ago(seconds: float, duration: float, **data) -> aw_core.Event:
    return aw_core.Event(
        timestamp=NOW - datetime.timedelta(seconds=seconds + duration), duration=duration, data=dict(data)
    )


def _ongoing(windows, tabs=None, user_afk=False):
    return ongoing_sighting(windows, tabs or {}, _default(), NOW, lambda: user_afk, PRESENCE)


def test_ongoing_while_the_call_window_is_focused() -> None:
    assert _ongoing([_ago(5, 60, title=JITSI, app="chromium")]) == Sighting(JITSI, "video-call")


def test_not_ongoing_in_another_window() -> None:
    assert _ongoing([_ago(5, 60, title="terminal", app="foot")]) is None


def test_ongoing_after_a_glance_at_another_window() -> None:
    windows = [_ago(70, 600, title=JITSI, app="chromium"), _ago(5, 65, title="Slack | #ops", app="slack")]
    assert _ongoing(windows) == Sighting(JITSI, "video-call")


def test_over_once_the_call_window_has_been_left_for_a_while() -> None:
    windows = [_ago(600, 600, title=JITSI, app="chromium"), _ago(5, 595, title="terminal", app="foot")]
    assert _ongoing(windows) is None


def test_ongoing_while_away_from_the_keyboard_in_it() -> None:
    # The window watcher stops reporting while AFK; the call window is still the
    # last one it saw.
    assert _ongoing([_ago(1200, 60, title=JITSI, app="chromium")], user_afk=True) == Sighting(JITSI, "video-call")


def test_a_silent_window_watcher_proves_nothing_while_the_user_is_here() -> None:
    assert _ongoing([_ago(1200, 60, title=JITSI, app="chromium")], user_afk=False) is None


def test_a_stale_call_window_holds_for_at_most_the_hold_limit() -> None:
    old = MAX_HOLD.total_seconds() + 60
    assert _ongoing([_ago(old, 60, title=JITSI, app="chromium")], user_afk=True) is None


def test_ongoing_while_an_unfocused_call_tab_is_audible() -> None:
    windows = [_ago(5, 600, title="notes.md - GNU Emacs", app="emacs")]
    tabs = {
        "web": [
            _ago(300, 300, title=JITSI_TAB, url="https://meet.jit.si/w", audible=True),
            _ago(5, 295, title=JITSI_TAB, url="https://meet.jit.si/w", audible=False),
        ]
    }
    assert _ongoing(windows, tabs) == Sighting(JITSI_TAB, "video-call")


def test_not_ongoing_once_the_browser_stops_reporting() -> None:
    tabs = {"web": [_ago(600, 600, title=JITSI_TAB, url="https://meet.jit.si/w", audible=True)]}
    assert _ongoing([_ago(5, 600, title="notes.md", app="emacs")], tabs) is None


def test_client_reports_no_activity_on_server_errors() -> None:
    from requests.exceptions import ConnectionError

    client = _client([], [], _default())
    client.client.get_events.side_effect = ConnectionError("down")
    assert client.current_passive() is None


def test_client_reports_no_activity_without_detection() -> None:
    client = _client([], [_ago(5, 60, title=JITSI, app="chromium")], _default())
    client.passive = PassiveDetection.from_config([], merge_minutes=15, call_activity="ask")
    assert client.current_passive() is None


# ---------------------------------------------------------------------------
# Holding the dialog about the current absence
# ---------------------------------------------------------------------------


def _passive_group(start: datetime.datetime, end: datetime.datetime) -> aw_core.Event:
    part = aw_core.Event(None, start, end - start, {PASSIVE_KEY: JITSI})
    return aw_core.Event(None, start, end - start, {PASSIVE_KEY: JITSI, "_suggestion": "video-call", "_parts": [part]})


def _hold(sighting=Sighting(JITSI, "video-call")) -> PassiveHold:
    return PassiveHold(sighting, NOW)


def test_the_ongoing_calls_absences_are_held() -> None:
    assert _hold().holds(_passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2)))


def test_the_calls_absences_wait_while_the_user_talks_in_it() -> None:
    # The last absence ended half an hour ago, but the call is still going on.
    assert _hold().holds(_passive_group(NOW - datetime.timedelta(minutes=60), NOW - datetime.timedelta(minutes=30)))


def test_a_film_is_not_held_by_a_call() -> None:
    film = _passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2))
    film.data["_suggestion"] = "watching-video"
    assert not _hold().holds(film)


def test_older_unanswered_prompts_still_show() -> None:
    ordinary = aw_core.Event(None, NOW - datetime.timedelta(hours=2), datetime.timedelta(minutes=20), {})
    assert not _hold().holds(ordinary)
    # ... and so does an earlier, finished call
    earlier = _passive_group(NOW - datetime.timedelta(hours=3), NOW - datetime.timedelta(hours=2))
    assert not _hold().holds(earlier)


def test_nothing_is_held_when_no_passive_activity_is_going_on() -> None:
    group = _passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2))
    assert not _hold(None).holds(group)
    ongoing = aw_core.Event(None, NOW - datetime.timedelta(minutes=10), datetime.timedelta(minutes=10), {})
    assert not _hold(None).holds_live(ongoing)


def test_holding_lasts_at_most_the_hold_limit() -> None:
    long_ago = NOW - MAX_HOLD - datetime.timedelta(minutes=1)
    assert MAX_HOLD == datetime.timedelta(minutes=90)
    assert not _hold().holds(_passive_group(long_ago, NOW - datetime.timedelta(minutes=2)))
    assert not _hold().holds_live(aw_core.Event(None, long_ago, NOW - long_ago, {}))
    recent = NOW - datetime.timedelta(minutes=20)
    assert _hold().holds_live(aw_core.Event(None, recent, NOW - recent, {}))


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------


def _call_group() -> aw_core.Event:
    ts = datetime.datetime(2026, 6, 7, 12, 0, tzinfo=datetime.UTC)
    parts = [
        aw_core.Event(None, ts, datetime.timedelta(minutes=10), {PASSIVE_KEY: JITSI}),
        aw_core.Event(None, ts + datetime.timedelta(minutes=12), datetime.timedelta(minutes=20), {PASSIVE_KEY: JITSI}),
    ]
    return aw_core.Event(
        None, ts, datetime.timedelta(minutes=32), {PASSIVE_KEY: JITSI, "_suggestion": "video-call", "_parts": parts}
    )


def _fake_state(call_activity: str = "ask") -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(recent_events=[]),
        post_event=MagicMock(),
        post_split_events=MagicMock(),
        passive=PassiveDetection.from_config(
            [["Jitsi Meet", "video-call"]], merge_minutes=15, call_activity=call_activity
        ),
        learn_passive=MagicMock(return_value=None),
    )


def test_prompt_names_the_call_and_the_away_time() -> None:
    text = main._make_prompt_text(_call_group(), stale_minutes=15)
    assert JITSI in text
    assert "30 minutes away in 2 absences" in text


def test_prompt_suggests_the_patterns_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(main.aw_dialog, "ask_string", lambda *a, **k: seen.update(k) or "standup")
    main.prompt(_call_group(), [])
    assert seen["initial_value"] == "video-call"
    assert [line.description for line in seen["split_lines"]] == ["video-call", "video-call"]


def test_an_ordinary_prompt_offers_to_learn_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(main.aw_dialog, "ask_string", lambda *a, **k: seen.update(k) or "x")
    gap = aw_core.Event(
        None, NOW, datetime.timedelta(minutes=10), {"_context": {"title": "Celluloid", "app": "celluloid"}}
    )
    learn = MagicMock(return_value=None)
    main.prompt(gap, [], learn=learn)
    assert seen["teach_pattern"] == "^celluloid$"
    assert seen["teach"] is learn
    assert seen["initial_value"] is None


def test_call_is_asked_about_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []
    monkeypatch.setattr(main, "prompt", lambda event, *a, **k: asked.append(event) or "standup")
    state = _fake_state()
    main._process_events(state, [_call_group()], context="test")
    assert len(asked) == 1
    state.post_event.assert_called_once()
    assert state.post_event.call_args.args[1] == "standup"


def test_call_is_logged_unasked_with_call_activity_log(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []
    monkeypatch.setattr(main, "prompt", lambda event, *a, **k: asked.append(event) or "lunch")
    state = _fake_state(call_activity="log")
    ordinary = aw_core.Event(None, datetime.datetime(2026, 6, 7, 13, 0, tzinfo=datetime.UTC), 600, {})
    main._process_events(state, [_call_group(), ordinary], context="test")
    assert asked == [ordinary]
    calls = state.post_event.call_args_list
    assert [c.args[1] for c in calls] == ["video-call", "lunch"]
    # Nobody typed the call's answer: it is no evidence of presence.
    assert calls[0].kwargs == {"answered": False}


def test_held_prompts_are_skipped_and_older_ones_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []
    monkeypatch.setattr(main, "prompt", lambda event, *a, **k: asked.append(event) or "lunch")
    state = _fake_state()
    older = aw_core.Event(None, NOW - datetime.timedelta(hours=2), datetime.timedelta(minutes=20), {})
    current = _passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2))
    snoozed = main._process_events(state, [older, current], context="test", hold=_hold())
    assert not snoozed
    assert asked == [older]


def test_a_call_starting_while_a_prompt_is_open_is_not_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []
    monkeypatch.setattr(main, "prompt", lambda event, *a, **k: asked.append(event) or "lunch")
    older = aw_core.Event(None, NOW - datetime.timedelta(hours=2), datetime.timedelta(minutes=20), {})
    call = _passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2))
    main._process_events(
        _fake_state(), [older], context="test", hold=_hold(None), rescan=lambda: [call], renew_hold=_hold
    )
    assert asked == [older]
    # Without a rescan, the rest of the queue is looked at again as well.
    asked.clear()
    main._process_events(_fake_state(), [older, call], context="test", hold=_hold(None), renew_hold=_hold)
    assert asked == [older]


def _queue_infos(monkeypatch: pytest.MonkeyPatch, state, events, **kwargs) -> tuple[dict | None, dict | None]:
    """The queue info the first prompt opens with, and the one it is refreshed to."""
    infos = []

    def fake_prompt(event, recent_events, queue_info=None, refresh=None, **k):  # noqa: ARG001
        infos.append((queue_info, refresh()["queue_info"]))
        return None

    monkeypatch.setattr(main, "prompt", fake_prompt)
    main._process_events(state, events, context="test", rescan=lambda: events, **kwargs)
    return infos[0]


def test_held_periods_are_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    older = aw_core.Event(None, NOW - datetime.timedelta(hours=2), datetime.timedelta(minutes=20), {})
    call = _passive_group(NOW - datetime.timedelta(minutes=30), NOW - datetime.timedelta(minutes=2))
    events = [older, call]
    assert _queue_infos(monkeypatch, _fake_state(), events, hold=_hold(), ongoing_check=lambda: call) == (None, None)
    opened, refreshed = _queue_infos(monkeypatch, _fake_state(), events, hold=_hold(None))
    assert opened["total"] == refreshed["total"] == 2


def test_an_absence_too_long_to_be_held_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    older = aw_core.Event(None, NOW - datetime.timedelta(hours=5), datetime.timedelta(minutes=20), {})
    ongoing = aw_core.Event(None, NOW - datetime.timedelta(hours=2), datetime.timedelta(hours=2), {})
    opened, refreshed = _queue_infos(monkeypatch, _fake_state(), [older], hold=_hold(), ongoing_check=lambda: ongoing)
    assert opened["total"] == refreshed["total"] == 2


def test_periods_logged_unasked_are_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    ordinary = aw_core.Event(None, datetime.datetime(2026, 6, 7, 11, 0, tzinfo=datetime.UTC), 600, {})
    events = [ordinary, _call_group()]
    assert _queue_infos(monkeypatch, _fake_state(call_activity="log"), events) == (None, None)
    opened, refreshed = _queue_infos(monkeypatch, _fake_state(), events)
    assert opened["total"] == refreshed["total"] == 2


def test_live_dialog_is_held_during_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    shown = []
    monkeypatch.setattr(main, "prompt_ongoing", lambda *a, **k: shown.append(a) or "x")
    monkeypatch.setattr(main, "_deep_scan", MagicMock(return_value=[]))
    ongoing = aw_core.Event(None, NOW - datetime.timedelta(minutes=10), datetime.timedelta(minutes=10), {})
    state = SimpleNamespace(
        get_ongoing_afk_event=MagicMock(return_value=ongoing),
        state=SimpleNamespace(recent_events=[]),
        post_event=MagicMock(),
        get_afk_period_end=MagicMock(return_value=None),
    )
    args = SimpleNamespace(length=5, min_active=0, backfill=True, stale_warning=15, prompt_timeout=0)
    result = main._handle_still_afk(state, args, None, hold=_hold())
    assert shown == []
    assert result == main._StillAfkResult(None, snoozed=False, deep_scan="keep")
    main._handle_still_afk(state, args, None, hold=_hold(None))
    assert len(shown) == 1


def test_the_backfill_at_startup_looks_for_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    state = SimpleNamespace(passive_hold=MagicMock(return_value=_hold()))
    process = MagicMock(return_value=False)
    monkeypatch.setattr("sys.argv", ["aw-watcher-afk-prompt", "--backfill-only"])
    monkeypatch.setattr(main, "load_config", lambda: tomllib.loads(DEFAULT_CONFIG))
    # The real one changes the locale of the whole test process.
    monkeypatch.setattr(main, "use_user_time_locale", MagicMock())
    monkeypatch.setattr(main, "setup_logging", MagicMock())
    monkeypatch.setattr(main, "ActivityWatchClientWithTimeout", MagicMock())
    monkeypatch.setattr(main, "get_state_retries", MagicMock(return_value=state))
    monkeypatch.setattr(main, "_deep_scan", MagicMock(return_value=[]))
    monkeypatch.setattr(main, "_process_events", process)
    main.main()
    process.assert_called_once()
    assert process.call_args.kwargs["hold"] == _hold()
    assert process.call_args.kwargs["renew_hold"]() == _hold()


def test_the_loop_builds_its_hold_from_the_client() -> None:
    state = SimpleNamespace(passive_hold=MagicMock(return_value=_hold()))
    assert main._passive_hold(state) is state.passive_hold.return_value
    # A client without passive detection (or an older stand-in) holds nothing.
    assert not main._passive_hold(SimpleNamespace()).holds_live(
        aw_core.Event(None, NOW, datetime.timedelta(minutes=1), {})
    )


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------


def test_minutes_in_another_window_are_not_a_glance() -> None:
    # Leave the call, work four minutes in the editor, go to lunch: lunch is not the call.
    windows = [_window(0, 300, JITSI), _window(300, 240, "notes.md - GNU Emacs", app="emacs")]
    assert classify_gap(_gap(540, 1800), windows, [], _default()) is None
    windows = [_ago(245, 600, title=JITSI, app="chromium"), _ago(5, 240, title="notes.md", app="emacs")]
    assert _ongoing(windows) is None


def test_the_glance_is_configurable() -> None:
    windows = [_window(0, 300, JITSI), _window(300, 240, "notes.md - GNU Emacs", app="emacs")]
    assert classify_gap(_gap(540, 1800), windows, [], _default(glance_seconds=300)) == Sighting(JITSI, "video-call")


def test_the_default_glance_is_in_the_config() -> None:
    assert tomllib.loads(DEFAULT_CONFIG)["call_glance"] == _default().glance.total_seconds() == 90


@pytest.mark.parametrize("regex", ["zoom|", ".*", "^", "x?", "  "])
def test_a_pattern_matching_everything_is_refused(regex) -> None:
    with pytest.raises(ValueError):
        PassiveDetection().with_pattern(regex, "video-call")


@pytest.mark.parametrize("app", ["firefox", "Chromium", "google-chrome", "foot", "kitty", "gnome-terminal-server"])
def test_no_pattern_for_a_whole_browser_or_terminal_is_suggested(app) -> None:
    pattern = suggest_pattern({"title": "Standup - Room 3", "app": app})
    assert pattern == r"Standup\ \-\ Room\ 3"


def test_an_applications_name_is_suggested_for_other_applications() -> None:
    assert suggest_pattern({"title": "Zoom Meeting", "app": "zoom"}) == "^zoom$"


@pytest.mark.parametrize(
    "patterns",
    [[["zoom", 1]], ["ab"], "zoom", [[None, "video-call"]], [["zoom", "video-call", "x"]]],
)
def test_malformed_patterns_are_skipped_not_misread(patterns) -> None:
    detection = PassiveDetection.from_config(patterns, 15, "ask")
    assert detection.patterns == ()


def test_a_good_pattern_survives_a_bad_neighbour() -> None:
    detection = PassiveDetection.from_config([["zoom", 1], ["jitsi", "video-call"]], 15, "ask")
    assert [p.regex.pattern for p in detection.patterns] == ["jitsi"]


def test_a_negative_merge_falls_back_to_the_default() -> None:
    assert PassiveDetection.from_config([], -5, "ask").merge == datetime.timedelta(minutes=15)


def test_learned_patterns_survive_an_interrupted_write(tmp_path, monkeypatch) -> None:
    learned = LearnedPatterns(tmp_path / "passive_patterns.json")
    learned.add("meet\\.example\\.com", "video-call")

    def broken_dump(obj, f, **kwargs) -> None:  # noqa: ARG001
        f.write('{"half')
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", broken_dump)
    with pytest.raises(OSError):
        learned.add("chat\\.example\\.com", "video-call")
    monkeypatch.undo()
    assert learned.load() == {"meet\\.example\\.com": "video-call"}
    assert [p.name for p in tmp_path.iterdir()] == ["passive_patterns.json"]
