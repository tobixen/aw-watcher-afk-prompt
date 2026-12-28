"""Passive activities: video calls and media players.

Sitting in a call or watching a film, the user touches nothing for minutes, wiggles
the mouse, and sits still again: absence after absence to the AFK feed, each of
which would be asked about on its own, mid-call or mid-film. Such an activity is
recognised from the window the user was in (``passive_patterns``, matched against
the window's title and application name) or from the browser's active tab (its
title and URL, from the browser extension's bucket).

The absences of one activity are asked about once and the answer is posted for
each of them, so the bucket keeps holding away time only. The dialog about the
current absence waits while the activity is still going on (see PassiveHold).
"""

import datetime
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

import aw_core

logger = logging.getLogger(__name__)

# Posted with every absence spent in a passive activity: the title of the window
# or browser tab it was recognised by.
PASSIVE_KEY = "passive"

# Not posted: event data keys starting with "_" are this watcher's own business.
_PARTS = "_parts"  # the absences of a group, each one posted on its own
_SUGGESTION = "_suggestion"  # the activity the matching pattern suggests
_CONTEXT = "_context"  # the window/tab in front of the user, for teaching a pattern

# The dialog about the current absence waits while a passive activity goes on,
# but no longer than this (meetings last 10-65 minutes; a longer one may well be
# one the user worked through, and can then split the answer). A single absence
# longer than this is not taken as part of the activity either: nobody touched
# anything for that long, so the film may well have ended and the user gone to bed.
MAX_HOLD = datetime.timedelta(minutes=90)

# After this much time away in one activity, absences already answered included,
# no activity is suggested any more (and so nothing more is logged unasked): a
# paused player left in focus, and something touching the machine now and then,
# would otherwise make a night's sleep one long film. The longest real film
# evening or call seen in 20 months had 2 h 11 min away.
MAX_GROUP_AWAY = datetime.timedelta(hours=4)

# How long the browser extension may go without reporting and still be "there":
# it heartbeats the active tab about once a minute.
WEB_SLACK = datetime.timedelta(minutes=2)

# What a pattern learned from the dialog suggests unless the user says otherwise.
DEFAULT_ACTIVITY = "video-call"

_CALL_ACTIVITY_CHOICES = ("ask", "log")

# Defaults of call_merge and call_glance.
DEFAULT_MERGE = datetime.timedelta(minutes=15)
DEFAULT_GLANCE = datetime.timedelta(seconds=90)

# How long after an absence began a window may come into focus and still have been
# opened by the user: the last touch is often what starts the film.
OPENED_WITHIN = datetime.timedelta(seconds=90)

# How long a quiet window watcher still means nothing (default presence_timeout).
DEFAULT_PRESENCE = datetime.timedelta(minutes=5)

# Applications whose name says nothing about what is in them: a pattern for the
# whole application would make every browser tab or terminal a call.
_GENERIC_APPS = re.compile(
    r"firefox|librewolf|chrom|brave|vivaldi|opera|epiphany|edge|safari|"
    r"term|foot|kitty|alacritty|konsole|xterm|urxvt|wezterm|tilix|^st$",
    re.IGNORECASE,
)


def compile_pattern(regex: str) -> re.Pattern[str]:
    """Compile a passive pattern, refusing one that would match every window."""
    if not isinstance(regex, str) or not regex.strip():
        raise ValueError("empty pattern (it would match every window)")
    try:
        compiled = re.compile(regex, re.IGNORECASE)
    except re.error as e:
        raise ValueError(str(e)) from e
    if compiled.search(""):
        raise ValueError("the pattern matches the empty string, so it would match every window")
    return compiled


@dataclass(frozen=True)
class PassivePattern:
    """A regular expression for a window or tab, and the activity it suggests."""

    regex: re.Pattern[str]
    activity: str

    def matches(self, *texts: str) -> bool:
        return any(text and self.regex.search(text) for text in texts)


@dataclass(frozen=True)
class Sighting:
    """A passive activity seen in a window or tab: its title and the suggested activity."""

    title: str
    activity: str


@dataclass(frozen=True)
class PassiveDetection:
    """How passive activities are recognised and handled (see the passive_*/call_* settings).

    Absences of the same kind of activity at most ``merge`` apart are asked
    about together; with ``ask`` false they are posted with the suggested
    activity without asking. A matching window left at most ``glance`` before
    still counts (a look at the chat does not end a call).
    """

    patterns: tuple[PassivePattern, ...] = ()
    merge: datetime.timedelta = DEFAULT_MERGE
    ask: bool = True
    glance: datetime.timedelta = DEFAULT_GLANCE

    @classmethod
    def from_config(
        cls,
        patterns: Iterable[Sequence[str]],
        merge_minutes: float,
        call_activity: str,
        learned: Mapping[str, str] | None = None,
        glance_seconds: float = DEFAULT_GLANCE.total_seconds(),
    ) -> "PassiveDetection":
        """Build from the config's ``passive_patterns`` ([regex, activity] pairs) and learned patterns.

        Malformed entries and settings are logged and skipped, never fatal.
        """
        if isinstance(patterns, str | bytes | Mapping) or not isinstance(patterns, Iterable):
            logger.error(f"passive_patterns must be a list of [regex, activity] pairs, not {patterns!r}; ignored")
            patterns = []
        compiled = []
        pairs = [p for p in patterns] + [list(p) for p in (learned or {}).items()]
        for pair in pairs:
            if not isinstance(pair, list | tuple) or len(pair) != 2 or not all(isinstance(x, str) for x in pair):
                logger.error(f"Ignoring passive pattern {pair!r}: expected [regex, activity], both strings")
                continue
            regex, activity = pair
            try:
                compiled.append(PassivePattern(compile_pattern(regex), activity.strip() or DEFAULT_ACTIVITY))
            except ValueError as e:
                logger.error(f"Ignoring passive pattern {regex!r}: {e}")
        choice = call_activity.strip().lower()
        if choice not in _CALL_ACTIVITY_CHOICES:
            logger.error(f"call_activity must be 'ask' or 'log', not {call_activity!r}; asking")
            choice = "ask"
        return cls(
            tuple(compiled),
            _non_negative("call_merge", datetime.timedelta(minutes=merge_minutes), DEFAULT_MERGE),
            choice == "ask",
            _non_negative("call_glance", datetime.timedelta(seconds=glance_seconds), DEFAULT_GLANCE),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.patterns)

    def match(self, *texts: str) -> PassivePattern | None:
        """The first pattern found in any of ``texts`` (title, application name or URL)."""
        return next((p for p in self.patterns if p.matches(*texts)), None)

    def with_pattern(self, regex: str, activity: str) -> "PassiveDetection":
        """A copy that also knows ``regex``; raises ValueError for a bad one."""
        pattern = PassivePattern(compile_pattern(regex), activity.strip() or DEFAULT_ACTIVITY)
        return replace(self, patterns=(*self.patterns, pattern))


def _non_negative(name: str, value: datetime.timedelta, default: datetime.timedelta) -> datetime.timedelta:
    if value < datetime.timedelta(0):
        logger.error(f"{name} must not be negative; using {default}")
        return default
    return value


def _end(event: aw_core.Event) -> datetime.datetime:
    return event.timestamp + event.duration


def _by_end(event: aw_core.Event) -> tuple[datetime.datetime, datetime.datetime]:
    """Sort key for "the window in focus last": the latest end, then the latest start.

    Window watchers log zero-length events of other windows at the very moment
    of the one that then stays in focus; going by the start alone, those blips
    could pass for the window in focus.
    """
    return _end(event), event.timestamp


def window_sighting(window: aw_core.Event, detection: PassiveDetection) -> Sighting | None:
    """Is this window-watcher event a passive activity? Matched on title and app."""
    title = window.data.get("title", "")
    pattern = detection.match(title, window.data.get("app", ""))
    return Sighting(title, pattern.activity) if pattern else None


def tab_sighting(tab: aw_core.Event, detection: PassiveDetection) -> Sighting | None:
    """Is this browser-tab event a passive activity? Matched on title and URL."""
    title = tab.data.get("title", "")
    pattern = detection.match(title, tab.data.get("url", ""))
    return Sighting(title, pattern.activity) if pattern else None


def _windows_before(
    start: datetime.datetime, window_events: Iterable[aw_core.Event], max_age: datetime.timedelta
) -> list[aw_core.Event]:
    """The windows in focus up to ``start`` and at most ``max_age`` before it, the last one last."""
    return sorted((w for w in window_events if w.timestamp <= start and _end(w) >= start - max_age), key=_by_end)


def classify_gap(
    gap: aw_core.Event,
    window_events: Sequence[aw_core.Event],
    web_events: Sequence[aw_core.Event],
    detection: PassiveDetection,
    presence: datetime.timedelta = DEFAULT_PRESENCE,
) -> Sighting | None:
    """The passive activity the user was in during ``gap``, if any.

    In order:

    - the window in focus when the absence began (the window watcher on Wayland
      stops reporting while the user is AFK, so that is all it says), unless it
      was last reported more than ``presence`` before: then the watcher had died;
    - a matching window left at most ``detection.glance`` before: a look at the
      chat just before sitting back to listen does not end a call;
    - a matching window that came into focus at most OPENED_WITHIN into the
      gap: a film started just before sitting back. One appearing later (window
      watchers keep reporting while AFK on X11) was not opened by the user: a
      call ringing during lunch;
    - a matching browser tab heard during the gap: the browser extension reports
      the active tab whether the browser is in focus or not, but a tab in an
      unfocused browser only counts while it makes a sound (``audible``), or a
      paused video left behind the editor would count as well.
    """
    if not detection.enabled:
        return None
    start, end = gap.timestamp, _end(gap)
    before = _windows_before(start, window_events, max(presence, detection.glance))
    if before and (sighting := window_sighting(before[-1], detection)):
        return sighting
    for window in reversed(before):
        if _end(window) < start - detection.glance:
            break
        if sighting := window_sighting(window, detection):
            return sighting
    opened = (w for w in window_events if start < w.timestamp < end and w.timestamp <= start + OPENED_WITHIN)
    for window in sorted(opened, key=lambda w: w.timestamp):
        if sighting := window_sighting(window, detection):
            return sighting
    for tab in sorted(web_events, key=lambda t: t.timestamp):
        if tab.timestamp < end and _end(tab) + WEB_SLACK > start and tab.data.get("audible"):
            if sighting := tab_sighting(tab, detection):
                return sighting
    return None


def gap_context(
    gap: aw_core.Event,
    window_events: Sequence[aw_core.Event],
    web_events: Sequence[aw_core.Event],
    presence: datetime.timedelta = DEFAULT_PRESENCE,
) -> dict[str, str] | None:
    """What was in front of the user when ``gap`` began: window title and app, and
    the tab's URL when that window was the browser showing it.

    None when no window was reported within ``presence`` before the gap. For the
    dialog's "call/video" button, which learns a pattern from it.
    """
    start = gap.timestamp
    before = _windows_before(start, window_events, presence)
    if not before:
        return None
    window = before[-1]
    context = {"title": window.data.get("title", ""), "app": window.data.get("app", "")}
    tabs = [t for t in web_events if t.timestamp <= start <= _end(t) + WEB_SLACK]
    for tab in sorted(tabs, key=lambda t: t.timestamp, reverse=True):
        tab_title = tab.data.get("title", "")
        if tab_title and tab_title in context["title"] and tab.data.get("url"):
            context["url"] = tab.data["url"]
            break
    return context


def suggest_pattern(context: Mapping[str, str] | None) -> str:
    """A pattern recognising the window described by ``context`` (see gap_context).

    A browser tab's host, otherwise the application's name, but the window
    title for a browser or terminal (a pattern for the whole application would
    take in every tab or shell); the user can edit it.
    """
    if not context:
        return ""
    if host := urlsplit(context.get("url", "")).hostname:
        return re.escape(host)
    app, title = context.get("app", ""), context.get("title", "")
    if app and not (title and _GENERIC_APPS.search(app)):
        return f"^{re.escape(app)}$"
    return re.escape(title)


def parts_of(event: aw_core.Event) -> list[aw_core.Event]:
    """The absences ``event`` stands for: those of a group, or the event itself."""
    return list(event.data.get(_PARTS, [event]))


def is_group(event: aw_core.Event) -> bool:
    """Is ``event`` a group of absences (see group_passive_gaps), posted part by part?"""
    return _PARTS in event.data


def context_of(event: aw_core.Event) -> dict[str, str] | None:
    """What was in front of the user when an ordinary absence began (see gap_context)."""
    return event.data.get(_CONTEXT)


def suggestion_of(event: aw_core.Event) -> str | None:
    """The activity suggested for a passive group, or None for an ordinary absence or a very long group."""
    return event.data.get(_SUGGESTION)


def public_data(data: Mapping) -> dict:
    """``data`` without this watcher's private keys, fit to be posted."""
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _answered_right_before(
    group: aw_core.Event, answered: Iterable[aw_core.Event], detection: PassiveDetection
) -> datetime.timedelta:
    """The away time already answered for in the activity ``group`` goes on with.

    ``answered`` are posted passive absences, which carry the title they were
    recognised by; one recognised by its application only passes for any activity.
    """
    away = datetime.timedelta()
    start = group.timestamp
    for event in sorted((e for e in answered if e.timestamp < start), key=_end, reverse=True):
        pattern = detection.match(event.data[PASSIVE_KEY])
        if start - _end(event) > detection.merge or (pattern and pattern.activity != suggestion_of(group)):
            break
        away += event.duration
        start = event.timestamp
    return away


def group_passive_gaps(
    gaps: Iterable[aw_core.Event],
    window_events: Sequence[aw_core.Event],
    web_events: Sequence[aw_core.Event],
    detection: PassiveDetection,
    seen: Iterable[tuple[datetime.datetime, datetime.datetime]],
    window_events_around: Mapping[datetime.datetime, Sequence[aw_core.Event]] | None = None,
    web_events_around: Mapping[datetime.datetime, Sequence[aw_core.Event]] | None = None,
    presence: datetime.timedelta = DEFAULT_PRESENCE,
    answered: Iterable[aw_core.Event] = (),
) -> list[aw_core.Event]:
    """Group the absences spent in a passive activity, so each activity is asked about once.

    Consecutive absences in the same kind of activity (the same suggested
    activity), at most ``detection.merge`` apart, become one group: an event
    spanning the first one's start to the last one's end, for the prompt, with
    the absences themselves kept as its parts, for posting. A period already
    answered between two absences keeps them apart. An absence longer than
    MAX_HOLD counts as an ordinary one, whatever was on the screen when it began,
    and a group with more than MAX_GROUP_AWAY away suggests no activity. What was
    already ``answered`` (posted events) of the same activity right before counts
    towards that.

    Ordinary absences are returned as they are, carrying what was in front of the
    user (for the dialog's "call/video" button) unless a pattern already knows it.
    ``seen`` holds (start, end) pairs of answered periods.

    ``window_events`` and ``web_events`` count for every absence. Further events
    that tell about a single one go into ``window_events_around`` and
    ``web_events_around``, by the start of that absence: the window left last
    before an absence is taken as the one it began in, so a call window from
    around another absence would make a call of it. A window left more than
    ``presence`` (the presence_timeout) before an absence says nothing about it.
    """
    gaps = sorted(gaps, key=lambda g: g.timestamp)
    if not detection.enabled:
        return gaps
    seen = list(seen)
    result: list[aw_core.Event] = []
    for gap in gaps:
        windows = [*window_events, *(window_events_around or {}).get(gap.timestamp, ())]
        tabs = [*web_events, *(web_events_around or {}).get(gap.timestamp, ())]
        sighting = classify_gap(gap, windows, tabs, detection, presence)
        if sighting is None or gap.duration > MAX_HOLD:
            # Nothing to teach about a window a pattern already recognises.
            context = gap_context(gap, windows, tabs, presence) if sighting is None else None
            result.append(aw_core.Event(None, gap.timestamp, gap.duration, {**gap.data, _CONTEXT: context}))
            continue
        part = aw_core.Event(None, gap.timestamp, gap.duration, {**public_data(gap.data), PASSIVE_KEY: sighting.title})
        prev = result[-1] if result else None
        if prev is not None and suggestion_of(prev) == sighting.activity:
            prev_end = _end(prev)
            between_answered = any(s < gap.timestamp and e > prev_end for s, e in seen)
            if gap.timestamp - prev_end <= detection.merge and not between_answered:
                prev.data[_PARTS].append(part)
                prev.duration = _end(gap) - prev.timestamp
                continue
        data = {PASSIVE_KEY: sighting.title, _SUGGESTION: sighting.activity, _PARTS: [part]}
        result.append(aw_core.Event(None, gap.timestamp, gap.duration, data))
    answered = [e for e in answered if PASSIVE_KEY in e.data]
    for event in filter(is_group, result):
        away = sum((p.duration for p in parts_of(event)), datetime.timedelta())
        if away + _answered_right_before(event, answered, detection) > MAX_GROUP_AWAY:
            del event.data[_SUGGESTION]
    return result


def split_lines(event: aw_core.Event) -> list[tuple[str, datetime.datetime, datetime.datetime]] | None:
    """Lines for the split dialog of a group: one per absence, the suggested activity on each.

    The lines tile the group's span, so each one runs on to the next absence;
    the not-afk time is cut off again when posting (clip_to_parts). None for
    anything but a group of several absences.
    """
    parts = parts_of(event)
    if len(parts) < 2:
        return None
    suggestion = suggestion_of(event) or ""
    starts = [p.timestamp for p in parts]
    ends = [*starts[1:], _end(event)]
    return [(suggestion, s, e) for s, e in zip(starts, ends, strict=True)]


def clip_to_parts(
    lines: Iterable[tuple[str, datetime.datetime, datetime.datetime]], parts: Iterable[aw_core.Event]
) -> list[tuple[str, datetime.datetime, datetime.datetime]]:
    """Cut (description, start, end) lines down to the time inside the absences.

    So a split answer for a group posts away time only, just like a plain one.
    """
    pieces = []
    for description, start, end in lines:
        for part in parts:
            piece_start, piece_end = max(start, part.timestamp), min(end, _end(part))
            if piece_end - piece_start >= datetime.timedelta(seconds=1):
                pieces.append((description, piece_start, piece_end))
    return sorted(pieces, key=lambda p: p[1])


def ongoing_sighting(
    window_events: Sequence[aw_core.Event],
    web_events: Mapping[str, Sequence[aw_core.Event]],
    detection: PassiveDetection,
    now: datetime.datetime,
    user_afk: Callable[[], bool],
    presence: datetime.timedelta,
) -> Sighting | None:
    """The passive activity going on right now, if any.

    ``window_events`` must hold the newest window event and those of the last
    ``presence`` and ``detection.glance``; ``web_events`` the events of each
    browser bucket of the last ``detection.merge``.

    - The newest window is a match and was reported within ``presence`` (the
      presence_timeout: how long a quiet window watcher still means nothing).
    - The newest window is a match, older, and the user is AFK: the window
      watcher stops reporting while AFK, so its last word stands, for up to
      MAX_HOLD. Not when the user is here, though: then the watcher has died.
    - A matching window was left at most ``detection.glance`` ago (a glance at
      the chat).
    - A browser's active tab is a match, still reported, and was heard
      (``audible``) within ``detection.merge``: a call in a browser behind
      another window.
    """
    if not detection.enabled:
        return None
    windows = sorted(window_events, key=_by_end)
    if windows and (sighting := window_sighting(windows[-1], detection)):
        silence = now - _end(windows[-1])
        if silence <= presence or (silence <= MAX_HOLD and user_afk()):
            return sighting
    for window in reversed(windows):
        if now - _end(window) <= detection.glance and (sighting := window_sighting(window, detection)):
            return sighting
    for tabs in web_events.values():
        if not tabs:
            continue
        newest = max(tabs, key=lambda t: t.timestamp)
        if now - _end(newest) > WEB_SLACK or not (sighting := tab_sighting(newest, detection)):
            continue
        heard = any(
            t.data.get("audible") and now - _end(t) <= detection.merge and tab_sighting(t, detection) for t in tabs
        )
        if heard:
            return sighting
    return None


@dataclass(frozen=True)
class PassiveHold:
    """Which dialogs wait while a passive activity goes on (``sighting``; None: none).

    Only those about the current absence: the live "still AFK" dialog, and the
    absences of the activity going on (a group of the same kind). Older
    unanswered prompts still show. Nothing is held for longer than MAX_HOLD.
    """

    sighting: Sighting | None = None
    now: datetime.datetime = field(default_factory=lambda: datetime.datetime.now(datetime.UTC))

    def holds(self, event: aw_core.Event) -> bool:
        """Should the prompt for this (completed) period wait?"""
        if self.sighting is None or suggestion_of(event) != self.sighting.activity:
            return False
        return self.now - event.timestamp < MAX_HOLD

    def holds_live(self, ongoing: aw_core.Event) -> bool:
        """Should the live dialog for the absence going on now (``ongoing``) wait?"""
        return self.sighting is not None and self.now - ongoing.timestamp < MAX_HOLD


NO_HOLD = PassiveHold()


class LearnedPatterns:
    """Patterns taught from the dialog's "call/video" button, as {regex: activity} in a JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, str]:
        try:
            with self.path.open() as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            logger.error(f"Cannot read learned passive patterns from {self.path}: {e}")
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def add(self, regex: str, activity: str) -> None:
        """Store a pattern; raises ValueError for a bad one."""
        compile_pattern(regex)
        patterns = self.load()
        patterns[regex] = activity.strip() or DEFAULT_ACTIVITY
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and renamed into place: a half-written file would read as
        # empty, and the next pattern learned would then drop all the others.
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(patterns, f, indent=4)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
