# ruff: noqa: EM101, EM102
import datetime
import json
import logging
import time
from collections import deque
from collections.abc import Iterable, Iterator
from copy import deepcopy
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Any

import appdirs
import aw_core
import aw_transform
import requests
from aw_client.client import ActivityWatchClient, always_raise_for_request_errors
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, Timeout

from aw_watcher_afk_prompt.passive import (
    MAX_HOLD,
    NO_HOLD,
    PASSIVE_KEY,
    WEB_SLACK,
    LearnedPatterns,
    PassiveDetection,
    PassiveHold,
    Sighting,
    clip_to_parts,
    group_passive_gaps,
    is_group,
    ongoing_sighting,
    parts_of,
    public_data,
)
from aw_watcher_afk_prompt.utils import LOCAL_TIMEZONE

# Import ActivityLine for split mode support
try:
    from aw_watcher_afk_prompt.split_dialog import ActivityLine
except ImportError:
    # Fallback if split_dialog not available
    ActivityLine = None

WATCHER_NAME = "aw-watcher-afk-prompt"
DATA_KEY = "message"

_POST_MAX_RETRIES = 13  # 1 initial attempt + 12 retries × 10 s ≈ 2 minutes (more if connects time out)
_POST_RETRY_INTERVAL = 10  # seconds between retries on transient errors

# Default for how long a not-afk event keeps meaning "the user is here" after it
# stopped growing; configurable as presence_timeout. Comfortably above what a live
# feed does: aw-watcher-window-wayland reports in ~85 s chunks with gaps of up to
# ~2 minutes while someone sits there. A feed with a slower pulse needs a longer
# fuse — set it too short and a present user is declared absent, which puts a
# "still AFK" dialog in the face of somebody demonstrably at the keyboard.
PRESENCE_TIMEOUT_SECONDS = 300


def _is_transient_error(exc: Exception) -> bool:
    """Return True for errors that are worth retrying (server/network glitches)."""
    # ConnectTimeout is a ConnectionError: nothing reached the server, so a retry is
    # safe. A ReadTimeout is not retried -- the server may have stored the event
    # before its answer stalled, and a retry would store it twice.
    if isinstance(exc, RequestsConnectionError):
        return True
    if isinstance(exc, HTTPError):
        resp = getattr(exc, "response", None)
        return resp is not None and resp.status_code >= 500
    return False


"""What field in the event data to store the user's message in."""


class AWAfkPromptError(Exception):
    pass


class ActivityWatchClientWithTimeout(ActivityWatchClient):
    """ActivityWatchClient whose requests give up instead of waiting forever.

    aw-client sends every request without a timeout, so one connection the server
    never answers blocks the caller for good -- and here the caller is the main
    loop or a dialog's Tk timer. That is the likely way this watcher once sat
    silent for 29 hours (never confirmed). A timeout raises requests' Timeout,
    which the callers treat as any other server trouble.

    The three methods mirror aw-client's own, plus the timeout.
    """

    # (connect, read) seconds. A 24-hour backfill query is the slowest thing asked
    # and normally takes well under a second. The read timeout is kept short since
    # dialog refreshes call the server from Tk callbacks: a stall freezes the dialog.
    request_timeout: tuple[float, float] = (5.0, 20.0)

    @always_raise_for_request_errors
    def _get(self, endpoint: str, params: dict | None = None) -> requests.Response:
        return requests.get(self._url(endpoint), params=params, timeout=self.request_timeout)

    @always_raise_for_request_errors
    def _post(self, endpoint: str, data: list[Any] | dict[str, Any], params: dict | None = None) -> requests.Response:
        headers = {"Content-type": "application/json", "charset": "utf-8"}
        return requests.post(
            self._url(endpoint),
            data=bytes(json.dumps(data), "utf8"),
            headers=headers,
            params=params,
            timeout=self.request_timeout,
        )

    @always_raise_for_request_errors
    def _delete(self, endpoint: str, data: Any = None) -> requests.Response:
        if data is None:
            data = {}
        headers = {"Content-type": "application/json"}
        return requests.delete(
            self._url(endpoint), data=json.dumps(data), headers=headers, timeout=self.request_timeout
        )


logger = logging.getLogger(__name__)


def find_afk_bucket(buckets: dict[str, Any]) -> str:
    # Find aw-watcher-afk bucket, excluding our own bucket and lid bucket
    afk_buckets = [
        bucket
        for bucket in buckets
        if "aw-watcher-afk" in bucket
        and "lid" not in bucket
        and "afk-prompt" not in bucket  # Exclude our own bucket
        and "ask-away" not in bucket  # Exclude old bucket name
    ]
    logger.debug(f"All buckets: {list(buckets.keys())}")
    logger.debug(f"Matching AFK buckets: {afk_buckets}")
    match afk_buckets:
        case []:
            logger.error("Cannot find the afk bucket. Is aw-watcher-afk running?")
            raise AWAfkPromptError("Cannot find the afk bucket. Is aw-watcher-afk running?")
        case [bucket]:
            return bucket
        case _:
            logger.error(f"Found too many afk buckets: {afk_buckets}")
            raise AWAfkPromptError(f"Found too many afk buckets: {afk_buckets}.")


def find_window_bucket(buckets: dict[str, Any]) -> str | None:
    """Find the window watcher bucket (aw-watcher-window or aw-watcher-window-wayland).

    Returns None if not found (window watcher is optional for this purpose).
    """
    window_buckets = [b for b in buckets if "aw-watcher-window" in b]
    if len(window_buckets) == 0:
        return None
    if len(window_buckets) == 1:
        return window_buckets[0]
    # Multiple window buckets (e.g. Wayland + X11 co-existing) — pick the first alphabetically
    logger.warning(f"Found multiple window buckets: {window_buckets}, using {sorted(window_buckets)[0]}")
    return sorted(window_buckets)[0]


def fetch_limit_for(history_limit: int) -> int:
    """How many window or browser events to fetch for a scan of ``history_limit`` AFK events."""
    return max(history_limit * 20, 2000)


def find_web_buckets(buckets: dict[str, Any]) -> list[str]:
    """The browser extension's buckets (aw-watcher-web), one per browser."""
    return sorted(b for b, meta in buckets.items() if isinstance(meta, dict) and meta.get("type") == "web.tab.current")


def learned_patterns_path() -> Path:
    """Where the patterns taught from the dialog's "call/video" button are kept."""
    return Path(appdirs.user_config_dir("aw-watcher-afk-prompt")) / "passive_patterns.json"


def find_lid_bucket(buckets: dict[str, Any]):
    """Find the lid watcher bucket (aw-watcher-lid).

    Returns None if not found (lid watcher is optional).
    """
    lid_buckets = [bucket for bucket in buckets if "lid" in bucket]
    if len(lid_buckets) == 0:
        return None
    if len(lid_buckets) == 1:
        return lid_buckets[0]
    raise AWAfkPromptError(f"Found too many lid buckets: {buckets}.")


def is_afk(event: aw_core.Event) -> bool:
    """Check if event represents an AFK state.

    Handles both regular AFK ("afk") and system-level AFK ("system-afk" from lid/suspend events).
    """
    return event.data["status"] in ("afk", "system-afk")


def filter_lid_events_for_presence(lid_events: list[aw_core.Event]) -> list[aw_core.Event]:
    """Keep only the AFK-ish lid events (lid closed / suspend).

    aw-watcher-lid emits a "not-afk" event spanning the *entire* time the lid is
    open, regardless of whether anyone is at the keyboard.  Treating that as
    presence hides any AFK gap the event covers: once the open event is
    finalized (on the next lid close) the gap disappears from the union of
    not-afk events and is silently lost (observed 2026-06-11: a 29-minute away
    period was masked by a 95-minute lid-open event and never prompted for).

    Lid events may only ever *add* AFK evidence, never presence.
    """
    return [e for e in lid_events if is_afk(e)]


def squash_overlaps(events: list[aw_core.Event]) -> list[aw_core.Event]:
    # Make a deep copy because the period_union function edits the events instead of returning new ones.
    return aw_transform.sort_by_timestamp(aw_transform.period_union(deepcopy(events), []))


def get_utc_now() -> datetime.datetime:
    return datetime.datetime.now().astimezone(datetime.UTC)


def adjust_gap_start_for_window_activity(
    gap: aw_core.Event,
    afk_events: list[aw_core.Event],
    window_events: list[aw_core.Event],
) -> aw_core.Event:
    """Advance a gap's start time to the confirmed AFK-event start when window activity exists.

    During the idle-timeout countdown (typically ~2 min), the AFK watcher keeps
    sending not-afk heartbeats but stops at the last real interaction. The gap
    between the final not-afk heartbeat and the AFK event start can contain
    genuine window-focus changes (e.g. reading a website, watching a video).

    If window events exist in [gap_start, afk_event_start), the user was
    demonstrably still at the computer, so we trust the idle-timeout and
    advance the gap start to ``afk_event_start``.

    If there are *no* window events in that window (suspend/poweroff), we leave
    the gap unchanged so it still covers the full unknown period.

    Parameters
    ----------
    gap:
        The detected gap in not-afk events (its .data dict may be empty).
    afk_events:
        All events from the AFK bucket (mix of "afk" and "not-afk").
    window_events:
        Window-watcher events for the same time range.
    """
    gap_start = gap.timestamp
    gap_end = gap.timestamp + gap.duration

    # Find the earliest "afk" event whose start falls within (gap_start, gap_end).
    afk_starts = [e.timestamp for e in afk_events if is_afk(e) and gap_start < e.timestamp < gap_end]
    if not afk_starts:
        return gap  # No AFK event to snap to

    afk_event_start = min(afk_starts)

    # Check for window activity strictly inside [gap_start, afk_event_start).
    has_window_activity = any(
        w.duration.total_seconds() > 0 and w.timestamp < afk_event_start and (w.timestamp + w.duration) > gap_start
        for w in window_events
    )
    if not has_window_activity:
        return gap  # Likely suspend/poweroff — leave gap unchanged

    new_duration = gap_end - afk_event_start
    if new_duration.total_seconds() <= 0:
        return gap

    # The caller logs the advance (deduped per gap) — keeping it out of this pure
    # function avoids re-logging at INFO on every poll for a still-pending gap.
    return aw_core.Event(None, afk_event_start, new_duration, gap.data)


# How long after a zero-length not-afk event a window change must start to count
# as the user being back. The window watcher reports the focused window at the
# very moment of every resume, and a focus change follows within milliseconds
# when the pointer happens to rest on another window (observed: 1.2 ms).
_RETURN_EVIDENCE_DELAY = datetime.timedelta(seconds=1)

# How long a logged gap-start advance is remembered, counted back from the newest
# one. Scans differ in depth, so presence in the latest scan says nothing about
# whether a gap is still pending; age is what keeps the set bounded.
_LOGGED_ADVANCE_RETENTION = datetime.timedelta(days=7)


def _confirmed_return(events: list[aw_core.Event], window_events: list[aw_core.Event]) -> aw_core.Event | None:
    """The newest event, if it is a zero-length not-afk event that a later window change backs up.

    Window heartbeats are not backdated the way aw-watcher-window-wayland's
    not-afk heartbeats are, so a window change after a zero-length not-afk event
    suggests a real return rather than a resume blip. It is a heuristic: a
    pointer drifting over windows after a bump passes it too, and so does a
    focus change nobody made -- this watcher's own dialog appearing, or an app
    stealing focus. Once an afk event follows, the event was no return at all.
    """
    if not events:
        return None
    newest = max(events, key=lambda e: e.timestamp)
    if is_afk(newest) or newest.duration.total_seconds() > 0:
        return None
    if any(w.timestamp >= newest.timestamp + _RETURN_EVIDENCE_DELAY for w in window_events):
        return newest
    return None


# How far a not-afk event must outlast the newest afk event to say the user is
# back: a heartbeat may land just after a lid closes, before the suspend.
_OUTLIVED_MARGIN = datetime.timedelta(seconds=10)


def is_currently_afk(events: list[aw_core.Event], stale_after: float = PRESENCE_TIMEOUT_SECONDS) -> bool:
    """Is the user away right now, as far as the feed can say?

    An afk event says so itself. A not-afk event only means "present" while it is
    *fresh*: a live watcher keeps extending its newest event, so a not-afk event
    that stopped growing ``stale_after`` seconds ago means the user left then --
    or that the feed died, which from here looks the same and is handled the same
    (both mean: stop believing anyone is at the keyboard).

    Reading a stale not-afk event as presence is what kept this watcher silent
    through a whole night: the feed's last word was a not-afk event from the
    previous morning, so it believed the user was sitting there for 20 hours,
    prompted about nothing, and never showed the ongoing-AFK dialog either.
    """
    if not events:
        return False
    most_recent = events[-1]
    if is_afk(most_recent):
        # Newest by start is not necessarily newest: aw-watcher-lid writes a
        # lid-closed event only once the lid opens again, so a finished closure
        # starts after the afk feed's backdated not-afk event that outlived it.
        afk_end = most_recent.timestamp + most_recent.duration
        later = [e for e in events if not is_afk(e) and e.timestamp + e.duration > afk_end + _OUTLIVED_MARGIN]
        if not later:
            return True
        most_recent = max(later, key=lambda e: e.timestamp + e.duration)
    end = most_recent.timestamp + most_recent.duration
    return (get_utc_now() - end).total_seconds() >= stale_after


def get_ongoing_afk_start(
    events: list[aw_core.Event],
    stale_after: float = PRESENCE_TIMEOUT_SECONDS,
    min_not_afk_duration: float = 0.0,
) -> datetime.datetime | None:
    """Return the start of the currently-ongoing AFK period, or None if not currently AFK.

    The start is defined as the end of the last not-afk event (when activity stopped).
    Not-afk blips shorter than ``min_not_afk_duration`` are skipped, as gap
    detection does, so a brief touch doesn't restart the period -- except the
    newest event, which is the "back at keyboard" signal and may still be short.
    Returns None when the user is present (see is_currently_afk), the list is empty,
    or there are no not-afk events to anchor the start.
    """
    if not is_currently_afk(events, stale_after):
        return None
    last = events[-1]
    non_afk = [e for e in events if not is_afk(e) and (e.duration.total_seconds() >= min_not_afk_duration or e is last)]
    if not non_afk:
        return None
    last_non_afk = non_afk[-1]
    return last_non_afk.timestamp + last_non_afk.duration


def get_gaps(events: list[aw_core.Event]) -> Iterator[aw_core.Event]:
    flattened_events = aw_transform.sort_by_timestamp(squash_overlaps(events))
    for first, second in pairwise(flattened_events):
        first_end = first.timestamp + first.duration
        if first_end < second.timestamp:
            yield aw_core.Event(None, first_end, second.timestamp - first_end)


class SeenEventsStore:
    """Persistent storage for seen events to survive restarts.

    Stores event timestamps and durations in a JSON file to prevent
    re-prompting for events that were already handled in previous sessions.
    """

    def __init__(self, max_age_days: int = 7):
        """Initialize the seen events store.

        Args:
            max_age_days: Events older than this will be cleaned up on load
        """
        config_dir = Path(appdirs.user_config_dir("aw-watcher-afk-prompt"))
        config_dir.mkdir(parents=True, exist_ok=True)
        self._store_file = config_dir / "seen_events.json"
        self._max_age_days = max_age_days
        self._seen: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        """Load seen events from file and clean up old entries."""
        if self._store_file.exists():
            try:
                with self._store_file.open() as f:
                    data = json.load(f)
                    # Clean up old entries
                    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=self._max_age_days)
                    for key, value in data.items():
                        try:
                            ts = datetime.datetime.fromisoformat(value["timestamp"])
                            if ts > cutoff:
                                self._seen[key] = value
                        except (KeyError, ValueError):
                            continue
                    logger.info(f"Loaded {len(self._seen)} seen events from persistent store")
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load seen events: {e}")

    def _save(self) -> None:
        """Save seen events to file."""
        try:
            with self._store_file.open("w") as f:
                json.dump(self._seen, f, indent=2)
        except OSError as e:
            logger.warning(f"Failed to save seen events: {e}")

    def _make_key(self, event: aw_core.Event) -> str:
        """Create a unique key for an event based on timestamp."""
        return event.timestamp.isoformat()

    def add(self, event: aw_core.Event) -> None:
        """Mark an event as seen."""
        key = self._make_key(event)
        self._seen[key] = {
            "timestamp": event.timestamp.isoformat(),
            "duration": event.duration.total_seconds(),
        }
        self._save()

    def has_overlap(self, event: aw_core.Event, overlap_thresh: float = 0.95) -> bool:
        """Check if we've seen an event that overlaps significantly with this one."""
        new_start = event.timestamp
        new_end = event.timestamp + event.duration

        for value in self._seen.values():
            try:
                seen_start = datetime.datetime.fromisoformat(value["timestamp"])
                seen_end = seen_start + datetime.timedelta(seconds=value["duration"])

                # Calculate overlap
                overlap_start = max(seen_start, new_start)
                overlap_end = min(seen_end, new_end)
                overlap = (overlap_end - overlap_start).total_seconds()

                if overlap <= 0:
                    continue

                # Compare against smaller duration
                min_duration = min(event.duration.total_seconds(), value["duration"])
                if min_duration > 0 and overlap / min_duration > overlap_thresh:
                    return True
            except (KeyError, ValueError):
                continue

        return False

    def intervals(self) -> list[tuple[datetime.datetime, datetime.datetime]]:
        """The (start, end) of every seen event."""
        result = []
        for value in self._seen.values():
            try:
                start = datetime.datetime.fromisoformat(value["timestamp"])
                result.append((start, start + datetime.timedelta(seconds=value["duration"])))
            except (KeyError, ValueError):
                continue
        return result


class AWAfkPromptClient:
    # When the user last answered a prompt; see post_event. A class attribute so
    # it is readable on any instance, however constructed.
    last_answer_at: datetime.datetime | None = None
    presence_timeout: float = PRESENCE_TIMEOUT_SECONDS
    passive: PassiveDetection = PassiveDetection()
    web_bucket_ids: list[str] = []  # noqa: RUF012 -- replaced, never mutated
    learned_patterns: LearnedPatterns | None = None
    # The activity last reported by current_passive, to log only its start and end.
    _logged_passive: Sighting | None = None

    def __init__(
        self,
        client: ActivityWatchClient,
        enable_lid_events: bool = True,
        history_limit: int = 100,
        presence_buckets: Iterable[str] = (),
        presence_timeout: float = PRESENCE_TIMEOUT_SECONDS,
        passive: PassiveDetection | None = None,
        learned_patterns: LearnedPatterns | None = None,
    ):
        self.client = client
        if passive is not None:
            self.passive = passive
        self.learned_patterns = learned_patterns
        self.bucket_id = f"{WATCHER_NAME}_{self.client.client_hostname}"
        self.enable_lid_events = enable_lid_events
        self.history_limit = history_limit
        self.presence_buckets = list(presence_buckets)
        self.presence_timeout = presence_timeout

        if self.bucket_id not in self._all_buckets:
            # Create bucket synchronously - we need it to exist before fetching events.
            # (queued=True would defer creation, causing 404 on the get_events call below)
            client.create_bucket(self.bucket_id, event_type="afktask")

        # Initialize persistent seen events store
        self.seen_store = SeenEventsStore()

        # Load recent events for history display (still using deque for in-memory)
        recent_events = deque(maxlen=100)
        recent_events.extend(aw_transform.sort_by_timestamp(client.get_events(self.bucket_id, limit=100)))
        self.state = AWAfkPromptState(recent_events, self.seen_store)

        self.afk_bucket_id = find_afk_bucket(self._all_buckets)
        self.window_bucket_id = find_window_bucket(self._all_buckets)
        if self.window_bucket_id:
            logger.info(f"Window watcher detected: {self.window_bucket_id}")
        else:
            logger.info("Window watcher not found, gap-start adjustment disabled")
        self.web_bucket_ids = find_web_buckets(self._all_buckets)
        if self.web_bucket_ids:
            logger.info(f"Browser watcher(s) detected: {', '.join(self.web_bucket_ids)}")

        # Check for optional lid watcher integration (aw-watcher-lid)
        # See: https://github.com/tobixen/aw-watcher-lid
        self.lid_bucket_id = None
        if enable_lid_events:
            self.lid_bucket_id = find_lid_bucket(self._all_buckets)
            if self.lid_bucket_id:
                logger.info(f"Lid watcher detected: {self.lid_bucket_id}")
            else:
                logger.info("Lid watcher not found, will only use regular AFK events")
        else:
            logger.info("Lid watcher integration disabled in config")

    @cached_property
    def _all_buckets(self) -> dict[str, Any]:
        return self.client.get_buckets()

    def post_event(self, event: aw_core.Event, message: str, answered: bool = True) -> None:
        """Post the answer for a period, with error handling.

        A group of absences (a call, a film; see passive.group_passive_gaps) is
        posted absence by absence, each with the same answer, so the bucket holds
        away time only.

        Retries on transient server/network errors (ConnectionError, 5xx).
        Only marks an event as "seen" after successful posting to avoid data loss.

        ``answered`` false is for answers nobody typed (call_activity = "log"),
        which are no evidence that anyone is here (see _note_answered).
        """
        if answered:
            self._note_answered()
        if not is_group(event):
            # Wipe the ID so we don't edit the AFK event
            event.data = {**public_data(event.data), DATA_KEY: message}
            event["id"] = None
            parts = [event]
        else:
            parts = [
                aw_core.Event(None, p.timestamp, p.duration, {**public_data(p.data), DATA_KEY: message})
                for p in parts_of(event)
            ]
        for part in parts:
            self._insert(part)
            logger.info(f"Successfully posted event: {message}")
            self.state.mark_event_as_seen(part)

    def _insert(self, event: aw_core.Event, what: str = "event") -> None:
        """Insert into our bucket, retrying transient errors; raises when it gives up."""
        for attempt in range(_POST_MAX_RETRIES):
            try:
                self.client.insert_event(self.bucket_id, event)
                return
            except Exception as e:
                if _is_transient_error(e) and attempt < _POST_MAX_RETRIES - 1:
                    logger.warning(
                        f"Transient error posting {what} (attempt {attempt + 1}/{_POST_MAX_RETRIES}), "
                        f"retrying in {_POST_RETRY_INTERVAL}s: {e}"
                    )
                    time.sleep(_POST_RETRY_INTERVAL)
                else:
                    logger.error(f"Failed to post {what} after {attempt + 1} attempt(s): {e}")
                    # Don't mark as seen - event will be prompted again
                    raise

    def _note_answered(self) -> None:
        """Record that the user just answered a prompt.

        Someone typed it, so someone is here — the least deniable presence signal
        available, and the one that catches a feed dying while the user works on
        (see _check_afk_feed). Both answer paths must call this: a split answer
        never reaches post_event, so stamping it there alone left split-mode
        answers as no evidence at all.

        Stamped on the answer arriving rather than on the post succeeding, since
        it is the typing that is the evidence, not the HTTP round trip.
        """
        self.last_answer_at = get_utc_now()

    def post_split_events(self, original_event: aw_core.Event, activities: list):
        """Post multiple events from split mode with error handling.

        For a group of absences (see post_event) the lines are cut down to the
        time inside the absences first: the split dialog covers the group's whole
        span, but only away time is posted.

        Args:
            original_event: The original AFK event that was split
            activities: List of ActivityLine objects from split mode
        """
        self._note_answered()
        if ActivityLine is None:
            logger.error("ActivityLine not available, cannot post split events")
            return

        lines = [
            (
                a.description,
                a.start_time,
                a.start_time + datetime.timedelta(minutes=a.duration_minutes, seconds=a.duration_seconds),
            )
            for a in activities
        ]
        parts = parts_of(original_event)
        group = is_group(original_event)
        extra = {PASSIVE_KEY: original_event.data[PASSIVE_KEY]} if PASSIVE_KEY in original_event.data else {}
        pieces = clip_to_parts(lines, parts) if group else lines

        posted_count = 0
        failed_count = 0

        # Generate a unique split ID based on original event timestamp
        split_id = str(original_event.timestamp.timestamp())

        for i, (description, start, end) in enumerate(pieces):
            event = aw_core.Event(
                timestamp=start,
                duration=end - start,
                data={
                    DATA_KEY: description,
                    "split": True,
                    "split_count": len(pieces),
                    "split_index": i,
                    "split_id": split_id,
                    **extra,
                },
            )
            what = f"activity {i + 1}/{len(pieces)}"
            try:
                self._insert(event, what)
            except Exception:
                failed_count += 1
                continue  # move on to the next activity
            minutes, seconds = divmod(int((end - start).total_seconds()), 60)
            logger.info(f"Posted {what}: '{description}' ({minutes}m {seconds}s)")
            posted_count += 1

        # Only mark as seen if ALL activities were posted successfully.  Mark the
        # span the activities cover, not just original_event: a live dialog hands
        # in the period as it was when shown, and the answer runs on past its end.
        # A group's absences are marked one by one, like its pieces were posted.
        if failed_count == 0:
            if group:
                for part in parts:
                    self.state.mark_event_as_seen(
                        aw_core.Event(None, part.timestamp, part.duration, public_data(part.data))
                    )
            else:
                start = min([original_event.timestamp] + [line[1] for line in lines])
                end = max([original_event.timestamp + original_event.duration] + [line[2] for line in lines])
                self.state.mark_event_as_seen(aw_core.Event(None, start, end - start, public_data(original_event.data)))
            logger.info(f"Successfully posted all {posted_count} split activities")
        else:
            logger.warning(
                f"Posted {posted_count}/{len(pieces)} activities, {failed_count} failed. Event will be prompted again."
            )
            # Don't mark as seen - user will be prompted again

    def _fetch_events_with_dynamic_limit(
        self,
        initial_limit: int = 10,
        max_limit: int = 1000,
        start_time: datetime.datetime | None = None,
    ):
        """Fetch events with dynamic limit scaling.

        If we only get AFK heartbeats without any non-afk events to mark the
        boundary, we need more events to detect the gap properly. This method
        automatically doubles the limit until we find at least one non-afk event
        or hit the max limit.

        When start_time is provided (backfill mode), fetches all events since that
        time using a large limit, bypassing the incremental doubling. This prevents
        stale events from an inactive watcher (e.g. lid watcher that stopped months
        ago) from polluting the event set and hiding real gaps.

        Returns:
            Tuple of (all_events, limit_used)
        """
        if start_time is not None:
            # Time-bounded fetch: use start_time to exclude stale events from inactive
            # buckets (e.g. a lid watcher that has been inactive for months). Use a large
            # limit — ActivityWatch merges heartbeats so event counts are manageable.
            fetch_limit = max(max_limit * 20, 2000)
            afk_events = self.client.get_events(self.afk_bucket_id, limit=fetch_limit, start=start_time)
            lid_events = []
            if self.lid_bucket_id:
                try:
                    lid_events = self.client.get_events(self.lid_bucket_id, limit=fetch_limit, start=start_time)
                except HTTPError:
                    logger.warning("Failed to get lid events, continuing with AFK events only")
            all_events = aw_transform.sort_by_timestamp(afk_events + filter_lid_events_for_presence(lid_events))
            logger.debug(
                f"Time-bounded fetch: {len(all_events)} events since "
                f"{start_time.astimezone(LOCAL_TIMEZONE).strftime('%Y-%m-%d %H:%M')}"
            )
            return all_events, fetch_limit

        limit = initial_limit

        while limit <= max_limit:
            # Fetch AFK events
            afk_events = self.client.get_events(self.afk_bucket_id, limit=limit)

            # Fetch lid events if enabled
            lid_events = []
            if self.lid_bucket_id:
                try:
                    lid_events = self.client.get_events(self.lid_bucket_id, limit=limit)
                except HTTPError:
                    logger.warning("Failed to get lid events, continuing with AFK events only")

            # Merge and sort (lid events only contribute AFK-ness, never presence)
            all_events = aw_transform.sort_by_timestamp(afk_events + filter_lid_events_for_presence(lid_events))

            if not all_events:
                return all_events, limit

            # Gap detection via get_gaps/pairwise needs at least 2 non-afk events
            # (one on each side of a gap) to detect any gap at all
            non_afk_count = sum(1 for e in all_events if not is_afk(e))

            if non_afk_count >= 2:
                # We have enough boundaries for gap detection
                if limit > initial_limit:
                    logger.debug(f"Dynamic limit scaling: needed {limit} events to find gap boundaries")
                return all_events, limit

            # All events are AFK - we might be missing the gap start
            # But first check if we got fewer events than requested (no more to fetch)
            if len(afk_events) < limit:
                logger.debug(f"Only AFK events found, but no more events available (got {len(afk_events)})")
                return all_events, limit

            # Double the limit and try again
            old_limit = limit
            limit *= 2
            logger.debug(f"Only AFK heartbeats found, increasing limit from {old_limit} to {limit}")

        logger.warning(f"Reached max limit ({max_limit}) without finding gap boundaries")
        return all_events, limit

    def get_feed_last_seen(self) -> datetime.datetime | None:
        """When the AFK feed last reported anything: the end of its newest event.

        This is the liveness signal for the watcher writing the afk bucket, which
        is the only source of AFK periods here -- gaps are found *between* its
        not-afk events, so when it dies this watcher detects nothing at all.

        Note what this can and cannot tell you. A silent feed does not mean a dead
        feed: aw-watcher-window-wayland (and aw-watcher-afk, for the periods where
        it emits no afk heartbeat) says nothing whatsoever while the user is away,
        so silence is exactly what a real absence looks like. Only silence across
        a moment when the feed *should* have spoken is evidence of death, and what
        those moments are is _check_afk_feed's business, not this method's.

        Only the afk bucket counts. Lid events are sporadic by nature (they arrive
        on a lid or suspend transition), so a healthy lid watcher looks silent
        nearly all the time.

        Returns None when the bucket holds no events whatsoever.
        """
        events = self.client.get_events(self.afk_bucket_id, limit=1)
        if not events:
            return None
        return max(e.timestamp + e.duration for e in events)

    def get_lid_presence_last_seen(self) -> datetime.datetime | None:
        """When the lid watcher last saw a human turn up: lid opened, or resumed.

        This is the one presence signal that does not come from the afk feed, so
        it is the one thing that can tell a dead feed from a quiet one: the lid
        watcher is a separate process, and opening a lid is something only a
        person does. If it reports someone arriving and the feed then says
        nothing, the feed is not quiet -- it is dead.

        Only the *timestamp* is used, never the end: aw-watcher-lid's not-afk
        event spans the entire time the lid is open, so its end tracks "now" even
        while the user sleeps beside an open laptop. The timestamp is the moment
        of the transition, which is the part that means anything here.

        Returns None when there is no lid watcher, or it has seen no arrival.
        """
        if not self.lid_bucket_id:
            return None
        try:
            lid_events = self.client.get_events(self.lid_bucket_id, limit=self.history_limit)
        except HTTPError:
            logger.warning("Failed to get lid events for the feed health check")
            return None
        arrivals = [e.timestamp for e in lid_events if not is_afk(e)]
        return max(arrivals) if arrivals else None

    def get_presence_last_seen(self) -> datetime.datetime | None:
        """When another watcher last saw something happen, per ``presence_buckets``.

        Browser, editor and terminal watchers are separate processes with their
        own view of what the user is doing. If one of them reports activity and
        the afk feed says nothing, the feed is most likely dead rather than the
        user absent -- so this, like the lid watcher, turns silence into evidence.
        Which buckets count is configuration, because only the user knows which of
        their watchers fire for a human and which fire for a background process.

        Only the event's *start* is used, never its end, for the same reason as
        get_lid_presence_last_seen: a browser tab or editor left open produces an
        event whose end tracks "now" all night, which would read as presence with
        nobody there. The start is when the activity actually began. A bucket that
        starts events without a human involved will still cause false alarms --
        hence the configuration, and the warning in its comment.

        The feed's own buckets are excluded: matching them would be circular.
        """
        if not self.presence_buckets:
            return None
        # Asked for afresh, not taken from the cached bucket list: that is resolved
        # once at construction, and a browser started after this watcher registers
        # its bucket later. Reading the cache would mean never seeing it again for
        # the lifetime of the process. Only reached when the feed has gone quiet
        # and has not already been reported.
        try:
            buckets = self.client.get_buckets()
        except (HTTPError, RequestsConnectionError, Timeout):
            logger.debug("Could not list buckets for the feed health check")
            return None
        excluded = {self.afk_bucket_id, self.window_bucket_id, self.lid_bucket_id, self.bucket_id}
        candidates = [
            bucket
            for bucket in buckets
            if bucket not in excluded and any(pattern in bucket for pattern in self.presence_buckets)
        ]
        seen: list[datetime.datetime] = []
        for bucket in candidates:
            try:
                events = self.client.get_events(bucket, limit=1)
            except HTTPError:
                logger.debug(f"Could not read presence bucket {bucket}")
                continue
            seen.extend(e.timestamp for e in events)
        return max(seen) if seen else None

    def get_ongoing_afk_event(self, durration_thresh: float, min_not_afk_duration: float = 0.0) -> aw_core.Event | None:
        """Return a synthetic event for the currently-ongoing AFK period if long enough to prompt.

        Used to show a live-updating dialog before the user returns to the computer.
        Returns None if not currently AFK or the AFK duration is below the threshold.
        Not-afk blips shorter than ``min_not_afk_duration`` don't end the period.
        """
        all_events, _ = self._fetch_events_with_dynamic_limit()
        afk_start = get_ongoing_afk_start(all_events, self.presence_timeout, min_not_afk_duration)
        if afk_start is None:
            return None
        duration = get_utc_now() - afk_start
        if duration.total_seconds() < durration_thresh:
            return None
        return aw_core.Event(None, afk_start, duration, {"status": "afk", "ongoing": True})

    def get_afk_period_end(
        self, afk_start: datetime.datetime, min_not_afk_duration: float = 0.0
    ) -> datetime.datetime | None:
        """Return when the AFK period that began at ``afk_start`` actually ended.

        The end is the start of the first not-afk event after ``afk_start``
        (skipping blips shorter than ``min_not_afk_duration``, except the most
        recent event, which is the "back at keyboard" signal and may still be
        short).  Returns None when no such event is found (still AFK, or the
        fetch failed) — callers should fall back to "now".
        """
        try:
            all_events, _ = self._fetch_events_with_dynamic_limit()
        except Exception:
            logger.warning("Could not fetch events to determine AFK period end, falling back to now")
            return None
        if not all_events:
            return None
        last = all_events[-1]
        candidates = [
            e.timestamp
            for e in all_events
            if not is_afk(e)
            and e.timestamp > afk_start
            and (e.duration.total_seconds() >= min_not_afk_duration or e is last)
        ]
        return min(candidates) if candidates else None

    def get_new_afk_events_to_note(
        self,
        seconds: float,
        durration_thresh: float,
        min_not_afk_duration: float = 0.0,
        start_time: datetime.datetime | None = None,
        include_while_afk: bool = False,
    ) -> Iterator[aw_core.Event] | None:
        """Check whether we recently finished a large AFK event.

        Fetches events from both regular AFK watcher and lid watcher (if enabled),
        then merges them to get a complete picture of away time.

        Uses dynamic limit scaling: starts with a small limit and automatically
        increases if only AFK heartbeats are found (indicating a long AFK period
        where we need more events to find the gap boundaries).

        Parameters
        ----------
        seconds : float
            The number of seconds to look into the past for events.
        durration_thresh : float
            The number of seconds you need to be away before reporting on it.
        include_while_afk : bool
            By default the scan yields nothing while the user is currently AFK
            (wait for their return before prompting). Set True for the
            still-AFK backfill path, which wants earlier *completed* unfilled
            gaps even now. The still-ongoing period is never included either
            way — gap detection needs a not-afk event on both sides.
        """
        # Fetch events with dynamic limit scaling (or time-bounded for backfill).
        # Connection errors (HTTPError, ConnectionError) are intentionally NOT caught here
        # so the caller can track server downtime and notify the user.
        all_events, limit_used = self._fetch_events_with_dynamic_limit(
            initial_limit=10, max_limit=self.history_limit, start_time=start_time
        )

        # Check if currently AFK (from either source)
        # Most recent event is LAST after sorting (ascending order)
        if all_events:
            most_recent = all_events[-1]  # Last element is most recent
            currently_afk = is_currently_afk(all_events, self.presence_timeout)
            logger.debug(
                f"Most recent event: {most_recent.timestamp.astimezone(LOCAL_TIMEZONE).strftime('%H:%M:%S')} | "
                f"status={most_recent.data.get('status')} | currently_afk={currently_afk}"
            )
            if currently_afk and not include_while_afk:
                # Currently AFK, wait to bring up the prompt
                logger.debug("Currently AFK, waiting for user to return")
                return

        # Fetch window events for gap-start adjustment (if window watcher is present).
        # The fetch must be time-bounded to the scanned range: a bare limit-N fetch
        # loses the events covering an older gap's idle countdown as newer window
        # events accumulate, making the adjustment (and thereby a near-threshold
        # gap's eligibility, and the seen-overlap check) flap between scans.
        window_events: list[aw_core.Event] = []
        window_start = start_time
        if window_start is None and all_events:
            window_start = all_events[0].timestamp
        if self.window_bucket_id:
            try:
                window_events = self.client.get_events(
                    self.window_bucket_id, limit=fetch_limit_for(self.history_limit), start=window_start
                )
            except Exception:
                logger.warning("Failed to fetch window events for gap-start adjustment, skipping")

        gaps = self.state.get_unseen_afk_events(
            all_events, seconds, durration_thresh, window_events, min_not_afk_duration
        )
        if not self.passive.enabled:
            yield from gaps
            return
        web_events: list[aw_core.Event] = []
        for bucket in self.web_bucket_ids:
            try:
                web_events += self.client.get_events(
                    bucket, limit=fetch_limit_for(self.history_limit), start=window_start
                )
            except Exception:
                logger.warning(f"Failed to fetch browser events from {bucket}, skipping")
        # Run the scan before looking at the deferred absences: it drops the answered ones.
        gaps = list(gaps)
        yield from group_passive_gaps(
            gaps,
            window_events,
            web_events,
            self.passive,
            self.state.seen_intervals(),
            window_events_around=self._events_around_deferred([self.window_bucket_id] if self.window_bucket_id else []),
            web_events_around=self._events_around_deferred(self.web_bucket_ids),
            presence=self._presence,
            answered=self.state.recent_events,
        )

    def _events_around_deferred(self, buckets: Iterable[str]) -> dict[datetime.datetime, list[aw_core.Event]]:
        """The window or browser events around each deferred absence, by its start.

        Those may be older than the range a scan fetches. They are in the past, so
        the events around each one are fetched only once, and only for as long as an
        absence can count as part of a passive activity (MAX_HOLD).
        """
        margin = max(self._presence, self.passive.glance, WEB_SLACK)
        context = self.state.deferred_context
        around: dict[datetime.datetime, list[aw_core.Event]] = {}
        for bucket in buckets:
            failed = False
            for start, end in self.state.deferred_intervals():
                key = (start, bucket)
                if key not in context and not failed:
                    try:
                        context[key] = self.client.get_events(
                            bucket,
                            limit=fetch_limit_for(self.history_limit),
                            start=start - margin,
                            end=min(end, start + MAX_HOLD),
                        )
                    except Exception:
                        # Not asked again in this scan: each request may take until its timeout.
                        failed = True
                        logger.warning(f"Failed to fetch events around a deferred gap from {bucket}, will retry")
                around.setdefault(start, []).extend(context.get(key, []))
        return around

    @property
    def _presence(self) -> datetime.timedelta:
        """How long a quiet window watcher still means nothing (presence_timeout)."""
        return datetime.timedelta(seconds=self.presence_timeout)

    def current_passive(self) -> Sighting | None:
        """The passive activity (call, film) going on right now, if any.

        See passive.ongoing_sighting. Server errors count as "none": dialogs are
        never held on a guess.
        """
        sighting = None
        if self.passive.enabled and (self.window_bucket_id or self.web_bucket_ids):
            try:
                sighting = self._current_passive()
            except Exception as e:
                logger.debug(f"Passive-activity check failed, assuming none: {e}")
        if sighting != self._logged_passive:
            if sighting is None:
                logger.info(f"Passive activity over ({self._logged_passive.title}), prompting for it again")
            else:
                logger.info(
                    f"Passive activity going on ({sighting.activity}: {sighting.title}), "
                    f"holding the dialog about the current absence"
                )
            self._logged_passive = sighting
        return sighting

    def _current_passive(self) -> Sighting | None:
        now = get_utc_now()
        windows: list[aw_core.Event] = []
        if self.window_bucket_id:
            windows = list(self.client.get_events(self.window_bucket_id, limit=1))
            windows += self.client.get_events(
                self.window_bucket_id, limit=100, start=now - max(self._presence, self.passive.glance)
            )
        tabs = {
            bucket: self.client.get_events(bucket, limit=100, start=now - self.passive.merge)
            for bucket in self.web_bucket_ids
        }

        def user_afk() -> bool:
            all_events, _ = self._fetch_events_with_dynamic_limit()
            return bool(all_events) and is_currently_afk(all_events, self.presence_timeout)

        return ongoing_sighting(windows, tabs, self.passive, now, user_afk, self._presence)

    def passive_hold(self) -> PassiveHold:
        """Which dialogs wait right now (see passive.PassiveHold)."""
        if not self.passive.enabled:
            return NO_HOLD
        return PassiveHold(self.current_passive(), get_utc_now())

    def learn_passive(self, regex: str, activity: str) -> str | None:
        """Learn a pattern from the dialog's "call/video" button: None, or what is wrong with it."""
        try:
            self.passive = self.passive.with_pattern(regex, activity)
        except ValueError as e:
            return f"Bad pattern {regex!r}: {e}"
        if self.learned_patterns is not None:
            try:
                self.learned_patterns.add(regex, activity)
            except OSError as e:
                logger.error(f"Learned the pattern {regex!r}, but could not save it: {e}")
                return f"Learned for now, but could not save it: {e}"
        logger.info(f"Learned passive pattern {regex!r} ({activity})")
        return None


class AWAfkPromptState:
    def __init__(self, recent_events: Iterable[aw_core.Event], seen_store: SeenEventsStore | None = None):
        self.recent_events = recent_events if isinstance(recent_events, deque) else deque(recent_events, 100)
        """The recent events we have posted to the aw-watcher-afk-prompt bucket.

        This is used to avoid asking the user to log an absence that they have already logged.

        Sorted from earliest to most recent."""
        self.seen_store = seen_store
        # Gaps that fell outside the depth window before the user answered them.
        # Kept in memory so they are re-presented the next time the user is at the
        # keyboard, rather than being silently discarded.
        self._deferred: list[aw_core.Event] = []
        # The window and browser events around each deferred gap, by its start and the
        # bucket (see AWAfkPromptClient._events_around_deferred).
        self.deferred_context: dict[tuple[datetime.datetime, str], list[aw_core.Event]] = {}
        # AFK-event starts for which we've already logged a gap-start advance, so a
        # still-pending gap doesn't re-log "Advancing gap start" at INFO every poll.
        self._logged_advances: set[datetime.datetime] = set()
        # Starts of unanswered rests of answered gaps already logged at INFO.
        self._logged_rests: set[datetime.datetime] = set()

    def has_event(self, new: aw_core.Event, overlap_thresh: float = 0.95) -> bool:
        """Check whether we have already posted an event that overlaps with the new event.

        Checks both in-memory recent events AND persistent storage.

        The self.recent_events data structure used to be a dictionary with keys as timestamp/durration.
        This method merely checked to see if the new event's (timestamp, durration) tuple was in the dictionary.

        However, for some reason the events coming from the aw-server seem to be slightly inconsistent at times.
        For example, look at the logs below:

            2023-09-23 19:33:45 [DEBUG]: Got events from the server: [('2023-09-23T23:33:37.730000+00:00', 'not-afk'), ...]
            2023-09-23 19:33:58 [DEBUG]: Got events from the server: [('2023-09-23T23:33:37.730000+00:00', 'not-afk'), ('2023-09-23T23:33:37.729000+00:00', 'not-afk'), ...]

        The second query returns an overlapping 'not-afk' event with a slightly earlier timestamp.
        This duplication + offset combination was causing us to double ask the user for input.
        Using overlaps with a percentage is more robust against this kind of thing.

        Note: We compare overlap against the SMALLER of the two durations because gaps can
        extend over time as new activity data comes in. If we compared against the new (larger)
        duration, we'd fail to recognize the same gap and ask the user again.
        """  # noqa: E501
        # First check persistent store (if available)
        if self.seen_store and self.seen_store.has_overlap(new, overlap_thresh):
            return True

        # Then check in-memory recent events
        for recent in self.recent_events:
            overlap_start = max(recent.timestamp, new.timestamp)
            overlap_end = min(recent.timestamp + recent.duration, new.timestamp + new.duration)
            overlap = overlap_end - overlap_start
            if overlap.total_seconds() <= 0:
                continue  # No overlap
            min_duration = min(recent.duration, new.duration)
            if overlap / min_duration > overlap_thresh:
                return True
        return False

    def seen_intervals(self) -> list[tuple[datetime.datetime, datetime.datetime]]:
        """(start, end) of every answered period, in memory and on disk."""
        seen = [(e.timestamp, e.timestamp + e.duration) for e in self.recent_events]
        if self.seen_store:
            seen += self.seen_store.intervals()
        return seen

    def deferred_intervals(self) -> list[tuple[datetime.datetime, datetime.datetime]]:
        """(start, end) of every gap deferred until it is answered."""
        return [(g.timestamp, g.timestamp + g.duration) for g in self._deferred]

    def _unanswered_parts(self, gap: aw_core.Event) -> list[aw_core.Event]:
        """The parts of ``gap`` that no seen event covers."""
        seen = self.seen_intervals()
        parts = []
        cursor, gap_end = gap.timestamp, gap.timestamp + gap.duration
        for start, end in sorted(seen):
            if end <= cursor or start >= gap_end:
                continue
            if start > cursor:
                parts.append(aw_core.Event(None, cursor, start - cursor, dict(gap.data)))
            cursor = max(cursor, end)
        if cursor < gap_end:
            parts.append(aw_core.Event(None, cursor, gap_end - cursor, dict(gap.data)))
        return parts

    def mark_event_as_seen(self, event: aw_core.Event) -> None:
        """Mark an event as seen (add to recent_events) to prevent re-prompting.

        This should only be called AFTER the event has been successfully posted.
        Saves to both in-memory deque and persistent store.
        """
        if not self.has_event(event):
            logger.debug(f"Marking event as seen: {event}")
            self.recent_events.append(event)
            # Also persist to file
            if self.seen_store:
                self.seen_store.add(event)
        else:
            logger.debug(f"Event already marked as seen: {event}")

    def get_unseen_afk_events(
        self,
        events: list[aw_core.Event],
        recency_thresh: float,
        durration_thresh: float,
        window_events: list[aw_core.Event] | None = None,
        min_not_afk_duration: float = 0.0,
    ) -> Iterator[aw_core.Event]:
        """Check whether we recently finished a large AFK event.

        Parameters
        ----------
        events : list[aw_core.Event]
            The events to check for AFK events.
        seconds : float
            Events more than this many seconds ago will be ignored.
        durration_thresh : float
            Events with a durration less than this many seconds will be ignored.
        """
        events_log = [
            (e.timestamp.astimezone(LOCAL_TIMEZONE).isoformat(), e.duration.total_seconds(), e.data["status"])
            for e in events
        ]
        logger.debug(f"Checking for unseen in: {events_log}")

        # Filter out events that have zero length. Sometimes a zero length not-afk event is generated if you open
        # up your computer from being suspended but don't do anything with it. This event is overwritten soon and
        # doesn't exist in later queries. If we don't filter them out we can ask the user to fill the time in twice.
        # Except the newest not-afk event when window activity confirms the user is back: aw-watcher-window-wayland
        # backdates not-afk heartbeats by the idle timeout, so after a return that event stays zero-length for ~2
        # minutes, and dropping it would hide the just-ended gap for as long.
        returned = _confirmed_return(events, window_events or [])
        events = [e for e in events if e.duration.total_seconds() > 0 or e is returned]
        # Whether the newest remaining event is not-afk, i.e. the user may be back:
        # only then is the newest not-afk event exempt from --min-active below.
        # Judged after the filter, so a dropped return doesn't pass its exemption
        # on to an earlier brief touch.
        newest_is_not_afk = bool(events) and not is_afk(max(events, key=lambda e: e.timestamp))

        # Use gaps in non-afk events instead of the afk-events themselves to handle when the computer
        # is suspended or powered off.
        non_afk_events = squash_overlaps([e for e in events if not is_afk(e)])
        if min_not_afk_duration > 0:
            # Preserve the most recent not-afk event as the right boundary for gap
            # detection while it is the newest event. If the user just returned (e.g.
            # after boot/resume), it may still be very short, but it IS the "back at
            # keyboard" signal and must not be filtered out. With an afk event after
            # it, it was a brief touch like any other.
            last_idx = len(non_afk_events) - 1 if newest_is_not_afk else -1
            filtered = [
                e
                for i, e in enumerate(non_afk_events)
                if e.duration.total_seconds() >= min_not_afk_duration or i == last_idx
            ]
            if len(filtered) != len(non_afk_events):
                logger.debug(
                    f"Filtered {len(non_afk_events) - len(filtered)} short not-afk events (< {min_not_afk_duration:.0f}s), merging surrounding AFK periods"
                )
            non_afk_events = filtered
        logger.debug(f"Non-AFK events after squash: {len(non_afk_events)}")
        for evt in non_afk_events[-3:]:  # Last 3 events
            start = evt.timestamp.astimezone(LOCAL_TIMEZONE).strftime("%H:%M:%S")
            end = (evt.timestamp + evt.duration).astimezone(LOCAL_TIMEZONE).strftime("%H:%M:%S")
            logger.debug(f"  Event: {start} - {end} ({evt.duration.total_seconds():.1f}s)")
        pseudo_afk_events = list(get_gaps(non_afk_events))
        logger.debug(f"Gaps found: {len(pseudo_afk_events)}")
        for gap in pseudo_afk_events:
            logger.debug(
                f"  Gap: {gap.timestamp.astimezone(LOCAL_TIMEZONE).strftime('%H:%M:%S')} | {gap.duration.total_seconds():.1f}s"
            )

        # Filter already-seen gaps BEFORE the window adjustment: stored seen events
        # are the adjusted (shrunk) gaps and lie fully inside the raw gap, so the
        # overlap check still matches — and we avoid re-adjusting (and re-logging
        # "Advancing gap start") for gaps the user already answered, every poll.
        # A gap counted as seen may still hold unanswered time beside the answered
        # periods: when the return between two absences leaves no usable not-afk
        # event, the second absence merges into the answered first one.
        unseen = []
        for gap in pseudo_afk_events:
            if not self.has_event(gap):
                unseen.append(gap)
                continue
            # Seen gaps were stored window-adjusted: the idle countdown before
            # one is no unanswered part of it.
            if window_events:
                gap = adjust_gap_start_for_window_activity(gap, events, window_events)
            for rest in self._unanswered_parts(gap):
                if rest.duration.total_seconds() > durration_thresh:
                    msg = (
                        f"Gap {gap.timestamp.astimezone(LOCAL_TIMEZONE).strftime('%H:%M:%S')} is partly answered;"
                        f" asking about the rest from {rest.timestamp.astimezone(LOCAL_TIMEZONE).strftime('%H:%M:%S')}"
                    )
                    if rest.timestamp in self._logged_rests:
                        logger.debug(msg)
                    else:
                        logger.info(msg)
                        self._logged_rests.add(rest.timestamp)
                    unseen.append(rest)
        if self._logged_rests:
            horizon = max(self._logged_rests) - _LOGGED_ADVANCE_RETENTION
            self._logged_rests = {t for t in self._logged_rests if t >= horizon}
        pseudo_afk_events = unseen
        logger.debug(f"Gaps after filtering seen: {len(pseudo_afk_events)}")

        # If window events are provided, advance each gap's start past the idle
        # countdown when window activity was present (fixes 2-min systematic overlap).
        # Keep the raw duration alongside: eligibility below is judged on the raw
        # span, so the adjustment can never push a gap below the length threshold
        # in one scan but not another (which prompted gaps late and out of order).
        gap_pairs: list[tuple[aw_core.Event, datetime.timedelta]] = [(g, g.duration) for g in pseudo_afk_events]
        if window_events:
            adjusted: list[tuple[aw_core.Event, datetime.timedelta]] = []
            for gap in pseudo_afk_events:
                new_gap = adjust_gap_start_for_window_activity(gap, events, window_events)
                advance = (new_gap.timestamp - gap.timestamp).total_seconds()
                if advance > 0:
                    # Key on the advanced start (== the real AFK event start), which is
                    # stable across polls — the raw gap start jitters with heartbeats.
                    # Log INFO once per pending gap, DEBUG on repeats.
                    msg = f"Advancing gap start by {advance:.0f}s (window activity present during idle countdown)"
                    if new_gap.timestamp in self._logged_advances:
                        logger.debug(msg)
                    else:
                        logger.info(msg)
                        self._logged_advances.add(new_gap.timestamp)
                adjusted.append((new_gap, gap.duration))
            if self._logged_advances:
                horizon = max(self._logged_advances) - _LOGGED_ADVANCE_RETENTION
                self._logged_advances = {t for t in self._logged_advances if t >= horizon}
            gap_pairs = adjusted

        # Re-present any gaps that previously expired from the depth window but were
        # never answered.  Purge ones that have since been answered (has_event → True).
        self._deferred = [g for g in self._deferred if not self.has_event(g)]
        if self._deferred:
            logger.info(f"Re-presenting {len(self._deferred)} deferred gap(s) that expired from depth window")
        deferred_timestamps = {g.timestamp for g in self._deferred}
        self.deferred_context = {k: v for k, v in self.deferred_context.items() if k[0] in deferred_timestamps}
        for gap in self._deferred:
            yield gap

        buffered_now = get_utc_now() - datetime.timedelta(seconds=recency_thresh)
        for event, raw_duration in gap_pairs:
            if event.timestamp in deferred_timestamps:
                continue  # already yielded via deferred path above
            long_enough = raw_duration.total_seconds() > durration_thresh
            recent_enough = event.timestamp + event.duration > buffered_now
            logger.debug(
                f"  Checking gap at {event.timestamp.astimezone(LOCAL_TIMEZONE).strftime('%H:%M:%S')}: "
                f"long_enough={long_enough} (raw {raw_duration.total_seconds():.1f}s > {durration_thresh}s), "
                f"recent_enough={recent_enough}"
            )
            if long_enough and recent_enough:
                logger.debug(f"Found event to note: {event}")
                yield event
            elif long_enough and not recent_enough:
                start_str = event.timestamp.astimezone(LOCAL_TIMEZONE).strftime("%H:%M:%S")
                end_str = (event.timestamp + event.duration).astimezone(LOCAL_TIMEZONE).strftime("%H:%M:%S")
                logger.warning(
                    f"Gap at {start_str}-{end_str} ({event.duration.total_seconds():.0f}s) "
                    f"expired from depth window, deferring until answered"
                )
                self._deferred.append(event)
