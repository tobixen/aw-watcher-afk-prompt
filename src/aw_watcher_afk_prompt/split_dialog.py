"""Split AFK period dialog - allows dividing a single AFK period into multiple activities.

This module provides data structures and logic for splitting an AFK period into
multiple sequential activities with different descriptions and time allocations.
"""

import contextlib
import logging
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from tkinter import simpledialog, ttk

from aw_watcher_afk_prompt.utils import LOCAL_TIMEZONE, format_time_local
from aw_watcher_afk_prompt.widgets import EnhancedEntry, flush_closed_windows

logger = logging.getLogger(__name__)


def _format_duration_info(minutes: int) -> str:
    """Return friendly time string for durations >= 60 minutes, empty string otherwise."""
    if minutes >= 24 * 60:
        d = minutes // (24 * 60)
        h = (minutes % (24 * 60)) // 60
        return f"{d}d {h}h" if h else f"{d}d"
    if minutes >= 60:
        h = minutes // 60
        m = minutes % 60
        return f"{h}h {m}m" if m else f"{h}h"
    return ""


def _minutes_to_hours_str(minutes: int) -> str:
    """Format minutes as a decimal-hours string with 1 decimal place precision.

    Used when editing in hours mode. 1-decimal resolution gives ~±3-minute
    rounding, so values within ~3 min of a whole hour naturally snap (e.g.
    57 min → "1", 84 min → "1.4", not "1.5").
    """
    hours = round(minutes / 60, 1)
    return str(int(hours)) if hours == int(hours) else str(hours)


@dataclass
class ActivityLine:
    """Represents a single activity in a split AFK period.

    Each activity has a description, start time, and duration. Activities are
    sequential (no gaps or overlaps) within the parent AFK period.

    Attributes:
        description: User-provided description of the activity
        start_time: When the activity started (datetime with timezone)
        duration_minutes: How long the activity lasted (in minutes, integer)
        duration_seconds: Additional seconds beyond duration_minutes (for internal precision)
    """

    description: str
    start_time: datetime
    duration_minutes: int
    duration_seconds: int = 0  # Internal precision for sub-minute accuracy

    @property
    def end_time(self) -> datetime:
        """Calculate the end time of this activity."""
        return self.start_time + timedelta(minutes=self.duration_minutes, seconds=self.duration_seconds)

    @property
    def total_duration_seconds(self) -> float:
        """Get total duration in seconds (including sub-minute precision)."""
        return self.duration_minutes * 60 + self.duration_seconds

    def __post_init__(self) -> None:
        """Validate the activity line after initialization."""
        if self.duration_minutes < 0:
            raise ValueError(f"Duration cannot be negative: {self.duration_minutes}")
        if self.duration_seconds < 0 or self.duration_seconds >= 60:
            raise ValueError(f"Duration seconds must be in [0, 60): {self.duration_seconds}")


@dataclass
class SplitActivityData:
    """Container for all activity lines in a split AFK period.

    Maintains consistency constraints:
    - No gaps between activities
    - No overlaps between activities
    - Total duration equals original AFK period duration
    - First activity starts at AFK period start
    - Last activity ends at AFK period end

    Attributes:
        original_start: Start time of the original AFK period
        original_duration_seconds: Total duration of the original AFK period in seconds
        activities: List of ActivityLine objects (must be chronologically ordered)
    """

    original_start: datetime
    original_duration_seconds: float
    activities: list[ActivityLine] = field(default_factory=list)

    @property
    def original_end(self) -> datetime:
        """Calculate the end time of the original AFK period."""
        return self.original_start + timedelta(seconds=self.original_duration_seconds)

    def validate(self) -> list[str]:
        """Validate the split activity data and return list of errors.

        Returns:
            List of error messages (empty if valid)
        """
        errors = []

        if not self.activities:
            errors.append("No activities defined")
            return errors

        # Check first activity starts at AFK period start
        if self.activities[0].start_time != self.original_start:
            errors.append(
                f"First activity must start at AFK period start "
                f"({self.original_start.isoformat()}), "
                f"got {self.activities[0].start_time.isoformat()}"
            )

        # Check for gaps and overlaps between consecutive activities
        for i in range(len(self.activities) - 1):
            current = self.activities[i]
            next_activity = self.activities[i + 1]

            # Check minimum duration
            if current.duration_minutes < 1:
                errors.append(f"Activity {i + 1} duration must be at least 1 minute")

            # Check no gap between activities (allow ±1 second tolerance for rounding)
            if current.end_time != next_activity.start_time:
                gap_seconds = (next_activity.start_time - current.end_time).total_seconds()
                if abs(gap_seconds) > 1.0:
                    if gap_seconds > 0:
                        errors.append(f"Gap detected between activity {i + 1} and {i + 2}: {gap_seconds:.1f} seconds")
                    else:
                        errors.append(
                            f"Overlap detected between activity {i + 1} and {i + 2}: {-gap_seconds:.1f} seconds"
                        )

        # Check last activity minimum duration
        if self.activities and self.activities[-1].duration_minutes < 1:
            errors.append(f"Activity {len(self.activities)} duration must be at least 1 minute")

        # Check last activity ends at AFK period end (with 30 second tolerance for rounding)
        if self.activities:
            last_end = self.activities[-1].end_time
            expected_end = self.original_end
            diff_seconds = abs((last_end - expected_end).total_seconds())
            if diff_seconds > 30.0:
                errors.append(
                    f"Last activity must end at AFK period end "
                    f"({expected_end.isoformat()}), "
                    f"got {last_end.isoformat()} (diff: {diff_seconds:.1f}s)"
                )

        # Check total duration matches original (with 30 second tolerance for rounding)
        if self.activities:
            total_seconds = sum(a.total_duration_seconds for a in self.activities)
            diff = abs(total_seconds - self.original_duration_seconds)
            if diff > 30.0:
                errors.append(
                    f"Total duration mismatch: expected {self.original_duration_seconds:.1f}s, "
                    f"got {total_seconds:.1f}s (diff: {diff:.1f}s)"
                )

        return errors

    def is_valid(self) -> bool:
        """Check if all activities form a valid, consistent timeline.

        Returns:
            True if valid, False otherwise
        """
        return len(self.validate()) == 0


class TimeCalculator:
    """Utility class for time calculations and consistency enforcement.

    Handles automatic adjustment of activity times to maintain consistency
    when user edits duration or start time fields.
    """

    @staticmethod
    def split_equal(
        start: datetime, duration_seconds: float, num_activities: int, descriptions: list[str] | None = None
    ) -> list[ActivityLine]:
        """Split an AFK period into equal-duration activities.

        Args:
            start: Start time of the AFK period
            duration_seconds: Total duration in seconds
            num_activities: Number of activities to create
            descriptions: Optional list of descriptions (default: empty strings)

        Returns:
            List of ActivityLine objects with equal durations
        """
        if num_activities < 1:
            raise ValueError("Must create at least 1 activity")

        if descriptions is None:
            descriptions = [""] * num_activities
        elif len(descriptions) != num_activities:
            raise ValueError(f"Expected {num_activities} descriptions, got {len(descriptions)}")

        # Calculate duration per activity
        seconds_per_activity = duration_seconds / num_activities
        minutes_per_activity = int(seconds_per_activity // 60)

        activities = []
        current_start = start

        for i in range(num_activities):
            # For the last activity, calculate duration to exactly reach the end
            if i == num_activities - 1:
                remaining_seconds = duration_seconds - sum(a.total_duration_seconds for a in activities)
                duration_mins = int(remaining_seconds // 60)
                duration_secs = int(remaining_seconds % 60)
            else:
                duration_mins = minutes_per_activity
                duration_secs = int(seconds_per_activity % 60)

            activity = ActivityLine(
                description=descriptions[i],
                start_time=current_start,
                duration_minutes=duration_mins,
                duration_seconds=duration_secs,
            )
            activities.append(activity)
            current_start = activity.end_time

        return activities

    @staticmethod
    def adjust_duration(
        activities: list[ActivityLine], index: int, new_duration_minutes: int, original_end: datetime | None = None
    ) -> list[ActivityLine]:
        """Adjust the duration of an activity and update subsequent activities.

        When a user changes the duration of an activity:
        - All subsequent activities' start times shift accordingly
        - If original_end is provided, the last activity's duration adjusts to maintain total consistency

        Args:
            activities: Current list of activities
            index: Index of the activity to adjust
            new_duration_minutes: New duration in minutes
            original_end: Optional end time of original AFK period (for adjusting last activity)

        Returns:
            New list of activities with adjustments applied
        """
        if not activities or index < 0 or index >= len(activities):
            raise ValueError(f"Invalid index: {index}")

        if new_duration_minutes < 1:
            raise ValueError("Duration must be at least 1 minute")

        # Special case: if changing the LAST activity and original_end is provided,
        # adjust the PREVIOUS activity instead to maintain total duration
        if index == len(activities) - 1 and original_end is not None and len(activities) > 1:
            # The last activity must end at original_end, so calculate its new start time
            new_last_duration = timedelta(minutes=new_duration_minutes, seconds=activities[index].duration_seconds)
            new_last_start = original_end - new_last_duration

            # The previous activity must end at the new last activity's start
            prev_activity = activities[index - 1]
            prev_new_duration_seconds = (new_last_start - prev_activity.start_time).total_seconds()

            if prev_new_duration_seconds < 60:
                raise ValueError("Adjustment would make previous activity less than 1 minute")

            prev_new_duration_minutes = int(prev_new_duration_seconds // 60)

            # Recursively adjust the previous activity
            # This will handle cascading changes if there are more activities
            return TimeCalculator.adjust_duration(
                activities, index=index - 1, new_duration_minutes=prev_new_duration_minutes, original_end=original_end
            )

        # Create a copy to avoid mutating the original
        new_activities = []
        for i, activity in enumerate(activities):
            if i < index:
                # Activities before the changed one remain the same
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=activity.start_time,
                        duration_minutes=activity.duration_minutes,
                        duration_seconds=activity.duration_seconds,
                    )
                )
            elif i == index:
                # This is the activity being changed
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=activity.start_time,
                        duration_minutes=new_duration_minutes,
                        duration_seconds=activity.duration_seconds,
                    )
                )
            elif i == len(activities) - 1 and original_end is not None:
                # Last activity: adjust duration to reach original_end
                prev_end = new_activities[-1].end_time
                remaining_seconds = (original_end - prev_end).total_seconds()
                if remaining_seconds < 60:
                    raise ValueError("Adjusted duration would make last activity less than 1 minute")

                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=prev_end,
                        duration_minutes=int(remaining_seconds // 60),
                        duration_seconds=int(remaining_seconds % 60),
                    )
                )
            else:
                # Subsequent activities: shift start time based on previous activity's end
                prev_end = new_activities[-1].end_time
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=prev_end,
                        duration_minutes=activity.duration_minutes,
                        duration_seconds=activity.duration_seconds,
                    )
                )

        return new_activities

    @staticmethod
    def adjust_duration_spread(
        activities: list[ActivityLine],
        index: int,
        new_duration_minutes: int,
        locked_indices: set[int] | None = None,
    ) -> list[ActivityLine]:
        """Adjust duration of one activity, spreading the delta over other unlocked activities.

        The time delta is distributed as evenly as possible across all unlocked activities
        other than the one being changed. When the delta doesn't divide evenly, the last
        unlocked activity in the list absorbs the rounding remainder (i.e. changes least).

        Args:
            activities: Current list of activities
            index: Index of the activity whose duration is being changed
            new_duration_minutes: New duration in minutes for activities[index]
            locked_indices: Set of activity indices that must not be adjusted

        Returns:
            New list of activities with adjustments applied and start times recalculated

        Raises:
            ValueError: If index is invalid, new_duration_minutes < 1, no unlocked others
                        exist, or spread would reduce any activity below 1 minute
        """
        if locked_indices is None:
            locked_indices = set()

        if not activities or index < 0 or index >= len(activities):
            raise ValueError(f"Invalid index: {index}")

        if new_duration_minutes < 1:
            raise ValueError("Duration must be at least 1 minute")

        delta = new_duration_minutes - activities[index].duration_minutes
        if delta == 0:
            return list(activities)

        others = [i for i in range(len(activities)) if i != index and i not in locked_indices]
        if not others:
            raise ValueError("No other unlocked activities to distribute the time change to")

        # Distribute -delta across others using floor division; last `remainder` entries get +1
        # Python's // and % guarantee: neg_delta == base * n + remainder, remainder >= 0
        neg_delta = -delta
        n = len(others)
        base = neg_delta // n
        remainder = neg_delta % n

        adjustments: dict[int, int] = {index: delta}
        for k, other_idx in enumerate(others):
            adjustments[other_idx] = base + (1 if k >= n - remainder else 0)

        for i, activity in enumerate(activities):
            if activity.duration_minutes + adjustments.get(i, 0) < 1:
                raise ValueError(f"Adjustment would make activity {i + 1} less than 1 minute")

        new_activities = []
        current_start = activities[0].start_time
        for i, activity in enumerate(activities):
            new_min = activity.duration_minutes + adjustments.get(i, 0)
            new_activities.append(
                ActivityLine(
                    description=activity.description,
                    start_time=current_start,
                    duration_minutes=new_min,
                    duration_seconds=activity.duration_seconds,
                )
            )
            current_start = new_activities[-1].end_time

        return new_activities

    @staticmethod
    def distribute_equal(
        activities: list[ActivityLine],
        original_end: datetime,
        locked_indices: set[int] | None = None,
    ) -> list[ActivityLine]:
        """Share the time not held by locked activities equally among the unlocked ones.

        When the time doesn't divide evenly, the last unlocked activity absorbs
        the leftover seconds.

        Args:
            activities: Current list of activities
            original_end: End time of the original AFK period
            locked_indices: Set of activity indices that must not be adjusted

        Returns:
            New list of activities with adjustments applied and start times recalculated

        Raises:
            ValueError: If activities is empty, all of them are locked, or an
                unlocked activity would get less than 1 minute
        """
        if not activities:
            raise ValueError("Cannot distribute time in an empty list")
        if locked_indices is None:
            locked_indices = set()

        unlocked = [i for i in range(len(activities)) if i not in locked_indices]
        if not unlocked:
            raise ValueError("All activities are locked, nothing to distribute time to")

        locked_seconds = sum(activities[i].total_duration_seconds for i in locked_indices)
        free_seconds = int((original_end - activities[0].start_time).total_seconds() - locked_seconds)
        share, leftover = divmod(free_seconds, len(unlocked))
        if share < 60:
            raise ValueError("Not enough time to give each unlocked activity at least 1 minute")

        new_activities: list[ActivityLine] = []
        current_start = activities[0].start_time
        for i, activity in enumerate(activities):
            if i in locked_indices:
                seconds = activity.total_duration_seconds
            else:
                seconds = share + (leftover if i == unlocked[-1] else 0)
            new_activities.append(
                ActivityLine(
                    description=activity.description,
                    start_time=current_start,
                    duration_minutes=int(seconds // 60),
                    duration_seconds=int(seconds % 60),
                )
            )
            current_start = new_activities[-1].end_time

        return new_activities

    @staticmethod
    def adjust_start_time(
        activities: list[ActivityLine], index: int, new_start: datetime, original_end: datetime | None = None
    ) -> list[ActivityLine]:
        """Adjust the start time of an activity and update related activities.

        When a user changes the start time of an activity (not the first one):
        - Previous activity's duration adjusts to reach the new start time
        - All subsequent activities shift their start times accordingly
        - If original_end is provided, the last activity's duration adjusts to maintain total consistency

        Args:
            activities: Current list of activities
            index: Index of the activity to adjust (must be > 0)
            new_start: New start time
            original_end: Optional end time of original AFK period (for adjusting last activity)

        Returns:
            New list of activities with adjustments applied
        """
        if not activities or index <= 0 or index >= len(activities):
            raise ValueError(f"Invalid index: {index} (must be > 0)")

        # Create a copy to avoid mutating the original
        new_activities = []
        for i, activity in enumerate(activities):
            if i < index - 1:
                # Activities before the previous one remain the same
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=activity.start_time,
                        duration_minutes=activity.duration_minutes,
                        duration_seconds=activity.duration_seconds,
                    )
                )
            elif i == index - 1:
                # Previous activity: adjust duration to reach new start time
                new_duration_seconds = (new_start - activity.start_time).total_seconds()
                if new_duration_seconds < 60:
                    raise ValueError("Adjusted duration would be less than 1 minute")

                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=activity.start_time,
                        duration_minutes=int(new_duration_seconds // 60),
                        duration_seconds=int(new_duration_seconds % 60),
                    )
                )
            elif i == index:
                # This is the activity being changed
                if i == len(activities) - 1 and original_end is not None:
                    # This is also the last activity: adjust duration to reach original_end
                    remaining_seconds = (original_end - new_start).total_seconds()
                    if remaining_seconds < 60:
                        raise ValueError("Adjusted duration would make last activity less than 1 minute")

                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=new_start,
                            duration_minutes=int(remaining_seconds // 60),
                            duration_seconds=int(remaining_seconds % 60),
                        )
                    )
                else:
                    # Not the last activity: keep original duration
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=new_start,
                            duration_minutes=activity.duration_minutes,
                            duration_seconds=activity.duration_seconds,
                        )
                    )
            elif i == len(activities) - 1 and original_end is not None:
                # Last activity: adjust duration to reach original_end
                prev_end = new_activities[-1].end_time
                remaining_seconds = (original_end - prev_end).total_seconds()
                if remaining_seconds < 60:
                    raise ValueError("Adjusted duration would make last activity less than 1 minute")

                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=prev_end,
                        duration_minutes=int(remaining_seconds // 60),
                        duration_seconds=int(remaining_seconds % 60),
                    )
                )
            else:
                # Subsequent activities: shift start time based on previous activity's end
                prev_end = new_activities[-1].end_time
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=prev_end,
                        duration_minutes=activity.duration_minutes,
                        duration_seconds=activity.duration_seconds,
                    )
                )

        return new_activities

    @staticmethod
    def add_activity(
        activities: list[ActivityLine],
        original_end: datetime,
        equal_distribution: bool = False,
        original_start: datetime | None = None,
        original_duration_seconds: float | None = None,
        locked_indices: set[int] | None = None,
    ) -> list[ActivityLine]:
        """Add a new activity line.

        Args:
            activities: Current list of activities
            original_end: End time of the original AFK period
            equal_distribution: If True, redistribute time equally among all activities
            original_start: Required if equal_distribution is True
            original_duration_seconds: Required if equal_distribution is True
            locked_indices: Activities whose duration must not change; the new
                line's minute is borrowed from the last unlocked activity

        Returns:
            New list of activities with the added line
        """
        if not activities:
            raise ValueError("Cannot add activity to empty list")
        if locked_indices is None:
            locked_indices = set()

        if equal_distribution:
            if original_start is None or original_duration_seconds is None:
                raise ValueError("original_start and original_duration_seconds required for equal distribution")

            # Redistribute time equally
            descriptions = [a.description for a in activities] + [""]
            return TimeCalculator.split_equal(
                original_start, original_duration_seconds, len(activities) + 1, descriptions
            )
        else:
            # Borrow 1 minute from the last unlocked activity
            unlocked = [i for i in range(len(activities)) if i not in locked_indices]
            if not unlocked:
                raise ValueError("All activities are locked, nothing to borrow time from")
            donor_idx = unlocked[-1]
            if activities[donor_idx].duration_minutes <= 1:
                raise ValueError("Last activity must have more than 1 minute to add a new line")

            # Rebuild the chain with the donor shortened; start times shift accordingly
            new_activities: list[ActivityLine] = []
            current_start = activities[0].start_time
            for i, activity in enumerate(activities):
                new_activities.append(
                    ActivityLine(
                        description=activity.description,
                        start_time=current_start,
                        duration_minutes=activity.duration_minutes - (1 if i == donor_idx else 0),
                        duration_seconds=activity.duration_seconds,
                    )
                )
                current_start = new_activities[-1].end_time

            # Add new activity covering the freed-up tail (~1 minute)
            remaining_seconds = (original_end - current_start).total_seconds()
            new_activities.append(
                ActivityLine(
                    description="",
                    start_time=current_start,
                    duration_minutes=int(remaining_seconds // 60),
                    duration_seconds=int(remaining_seconds % 60),
                )
            )

            return new_activities

    @staticmethod
    def remove_activity(activities: list[ActivityLine], index: int) -> list[ActivityLine]:
        """Remove an activity line and redistribute its duration.

        The removed activity's duration is added to the previous activity
        (or next activity if removing the first one).

        Args:
            activities: Current list of activities
            index: Index of the activity to remove

        Returns:
            New list of activities with the removed line
        """
        if not activities or index < 0 or index >= len(activities):
            raise ValueError(f"Invalid index: {index}")

        if len(activities) == 1:
            # Removing the last activity - return empty list (exits split mode)
            return []

        removed = activities[index]
        new_activities = []

        if index == 0:
            # Removing first activity: add its duration to the next one
            for i, activity in enumerate(activities):
                if i == 0:
                    continue  # Skip the removed activity
                elif i == 1:
                    # Next activity gets the removed activity's duration
                    total_seconds = removed.total_duration_seconds + activity.total_duration_seconds
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=removed.start_time,  # Use removed activity's start time
                            duration_minutes=int(total_seconds // 60),
                            duration_seconds=int(total_seconds % 60),
                        )
                    )
                else:
                    # Subsequent activities shift start times
                    prev_end = new_activities[-1].end_time
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=prev_end,
                            duration_minutes=activity.duration_minutes,
                            duration_seconds=activity.duration_seconds,
                        )
                    )
        else:
            # Removing non-first activity: add its duration to the previous one
            for i, activity in enumerate(activities):
                if i == index:
                    continue  # Skip the removed activity
                elif i == index - 1:
                    # Previous activity gets the removed activity's duration
                    total_seconds = activity.total_duration_seconds + removed.total_duration_seconds
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=activity.start_time,
                            duration_minutes=int(total_seconds // 60),
                            duration_seconds=int(total_seconds % 60),
                        )
                    )
                elif i > index:
                    # Subsequent activities shift start times
                    prev_end = new_activities[-1].end_time
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=prev_end,
                            duration_minutes=activity.duration_minutes,
                            duration_seconds=activity.duration_seconds,
                        )
                    )
                else:
                    # Activities before removed one remain the same
                    new_activities.append(
                        ActivityLine(
                            description=activity.description,
                            start_time=activity.start_time,
                            duration_minutes=activity.duration_minutes,
                            duration_seconds=activity.duration_seconds,
                        )
                    )

        return new_activities


# ============================================================================
# UI Components
# ============================================================================


class ActivityLineWidget:
    """Widget for displaying and editing a single activity line.

    Shows description field, start time, duration in minutes, and remove button.
    Does not use a Frame - widgets are gridded directly into parent.
    """

    def __init__(
        self,
        parent,
        row: int,
        index: int,
        activity: ActivityLine,
        is_first: bool,
        on_change_callback,
        on_remove_callback,
        locked: bool = False,
    ):
        """Initialize activity line widget.

        Args:
            parent: Parent frame to grid widgets into
            row: Grid row number for this activity
            index: Activity index in the list
            activity: ActivityLine data
            is_first: Whether this is the first activity (start time read-only)
            on_change_callback: Callback when any field changes
            on_remove_callback: Callback when remove button clicked
            locked: Initial state of the lock checkbox (preserved across redraws)
        """
        self.parent = parent
        self.row = row
        self.index = index
        self.is_first = is_first
        self.on_change = on_change_callback
        self.on_remove = on_remove_callback

        logger.debug(
            f"Creating widget for activity {index}: desc='{activity.description}', "
            f"start={activity.start_time.strftime('%H:%M:%S')}, "
            f"duration={activity.duration_minutes}m"
        )

        # Description field (editable, EnhancedEntry provides text editing shortcuts)
        self.desc_var = tk.StringVar(master=parent, value=activity.description)
        self.desc_var.trace_add("write", lambda *args: self._on_desc_change())
        self.desc_entry = EnhancedEntry(parent, textvariable=self.desc_var, width=25)
        self.desc_entry.grid(row=row, column=0, padx=5, pady=2, sticky=tk.W + tk.E)

        # Start time field (read-only for first, editable for others)
        # Use locale-aware formatting with timezone conversion
        start_str = format_time_local(activity.start_time, include_seconds=is_first)
        self.start_var = tk.StringVar(master=parent, value=start_str)
        self._shown_start = start_str
        self.start_entry = ttk.Entry(
            parent,
            textvariable=self.start_var,
            width=10,
            state="readonly" if is_first else "normal",
            takefocus=0 if is_first else 1,
        )
        self.start_entry.grid(row=row, column=1, padx=5, pady=2)
        # Applied on commit, not per keystroke: a half-typed time like "00:3"
        # is valid, and recalculating rewrote the field while it was typed in.
        # Enter here only commits; "break" keeps it from also pressing OK.
        # FocusOut leaves a rejected value in place: a click on OK takes the
        # focus before OK runs, and OK must get to name it.
        if not is_first:
            self.start_entry.bind("<Return>", lambda e: (self.commit_start(), "break")[1])
            self.start_entry.bind("<FocusOut>", lambda e: self.commit_start(revert=False))

        self.hours_mode = False
        self._committing = False
        self._committing_start = False

        # Duration input — minutes spinbox (default) or hours entry (toggled)
        # Both share column 2; only one is visible at a time.
        # Typed minutes are applied on commit, like the start time: typing 45
        # would otherwise give the line 4 minutes first.  An arrow step is a
        # whole value and is applied at once.
        self.duration_var = tk.IntVar(master=parent, value=activity.duration_minutes)
        self._shown_minutes = str(activity.duration_minutes)
        self.duration_spinbox = ttk.Spinbox(
            parent, from_=1, to=9999, width=6, textvariable=self.duration_var, command=self.commit_minutes
        )
        self.duration_spinbox.grid(row=row, column=2, padx=5, pady=2)
        self.duration_spinbox.bind("<Return>", lambda e: (self.commit_minutes(), "break")[1])
        self.duration_spinbox.bind("<FocusOut>", lambda e: self.commit_minutes(revert=False))

        self.hours_var = tk.StringVar(master=parent, value="")
        self._shown_hours = ""
        self.hours_entry = ttk.Entry(parent, textvariable=self.hours_var, width=6)
        self.hours_entry.grid(row=row, column=2, padx=5, pady=2)
        self.hours_entry.grid_remove()  # Hidden until user toggles to hours mode
        self.hours_entry.bind("<Return>", lambda e: (self.commit_hours(), "break")[1])
        self.hours_entry.bind("<FocusOut>", lambda e: self.commit_hours(revert=False))

        # Toggle button: "h" = switch to hours mode, "m" = switch to minutes mode
        self.mode_toggle_btn = ttk.Button(parent, text="h", width=2, command=self._toggle_unit_mode)
        self.mode_toggle_btn.grid(row=row, column=3, padx=2, pady=2)

        # Friendly duration label (shows "Xh Ym" when duration >= 60 minutes)
        self.duration_info_var = tk.StringVar(master=parent, value=_format_duration_info(activity.duration_minutes))
        self.duration_info_label = ttk.Label(parent, textvariable=self.duration_info_var, width=7)
        self.duration_info_label.grid(row=row, column=4, padx=2, pady=2, sticky=tk.W)

        # Lock checkbox — when checked, this activity is excluded from time spreading
        self.locked_var = tk.BooleanVar(master=parent, value=locked)
        self.lock_check = ttk.Checkbutton(parent, variable=self.locked_var)
        self.lock_check.grid(row=row, column=5, padx=5, pady=2)

        # Remove button
        self.remove_btn = ttk.Button(parent, text="−", width=3, command=lambda: self.on_remove(index))
        self.remove_btn.grid(row=row, column=6, padx=5, pady=2)

    def _on_desc_change(self):
        """Handle description change."""
        desc = self.desc_var.get()
        logger.debug(f"Activity {self.index} description changed to: '{desc}'")
        # Notify parent about description change
        self.on_change(field="description", value=desc)

    def commit_start(self, revert: bool = True) -> bool:
        """Apply a typed start time.

        Args:
            revert: Put the shown time back if the typed one is rejected

        Returns False if the typed time was rejected.
        """
        start = self.start_var.get().strip()
        if self.is_first or start == self._shown_start:
            return True
        logger.debug(f"Activity {self.index} start time committed: '{start}'")
        self._committing_start = True
        try:
            if self.on_change(field="start_time", value=start):
                return True
        finally:
            self._committing_start = False
        if revert:
            self.start_var.set(self._shown_start)
        return False

    def commit_minutes(self, revert: bool = True) -> bool:
        """Apply typed minutes.

        Args:
            revert: Put the shown duration back if the typed one is rejected

        Returns False if the typed value was rejected.
        """
        typed = self.duration_spinbox.get().strip()
        if typed == self._shown_minutes:
            return True
        logger.debug(f"Activity {self.index} duration committed: '{typed}'")
        if typed.isdecimal() and int(typed) >= 1 and self._apply_duration(int(typed)):
            return True
        if revert:
            self._show_minutes(self._shown_minutes)
        return False

    def _apply_duration(self, minutes: int) -> bool:
        """Push a committed duration to the dialog; this line's fields follow the result."""
        self._committing = True
        try:
            return self.on_change(field="duration", value=minutes)
        finally:
            self._committing = False

    def take_pending(self) -> tuple[str, str]:
        """Put back the shown start time and duration over anything typed.

        Returns what the fields held, for ``restore_pending``.
        """
        typed = (self.start_var.get(), self.hours_var.get() if self.hours_mode else self.duration_spinbox.get())
        self.start_var.set(self._shown_start)
        if self.hours_mode:
            self._reset_hours_display()
        else:
            self._show_minutes(self._shown_minutes)
        return typed

    def restore_pending(self, typed: tuple[str, str]):
        """Put back what ``take_pending`` took."""
        self.start_var.set(typed[0])
        if self.hours_mode:
            self.hours_var.set(typed[1])
        else:
            self.duration_var.set(typed[1])

    def has_pending_duration(self) -> bool:
        """True if the visible duration field holds typed text not yet applied."""
        if self.hours_mode:
            return self.hours_var.get() != self._shown_hours
        return self.duration_spinbox.get().strip() != self._shown_minutes

    def _show_minutes(self, minutes: int | str):
        """Put a duration in the minutes spinbox."""
        self._shown_minutes = str(minutes)
        self.duration_var.set(minutes)
        self.duration_info_var.set(_format_duration_info(int(minutes)))

    def commit_hours(self, revert: bool = True) -> bool:
        """Parse hours entry and push the converted minutes to the activity pipeline.

        Args:
            revert: Put the shown duration back if the typed one is rejected

        Returns False if the typed value was rejected.
        """
        # What we put there ourselves is rounded to 0.1 h; writing that back
        # would change the duration of a line nobody touched.
        if self.hours_var.get() == self._shown_hours:
            return True
        raw = self.hours_var.get().strip().rstrip("h").strip()
        try:
            minutes = round(float(raw) * 60)
        except ValueError:
            minutes = 0
        if minutes >= 1 and self._apply_duration(minutes):
            return True
        if revert:
            self._reset_hours_display()
        return False

    def _reset_hours_display(self):
        """Restore hours entry to the current duration."""
        self._show_hours(int(self._shown_minutes))

    def _show_hours(self, minutes: int):
        """Put a duration in the hours entry."""
        self._shown_hours = _minutes_to_hours_str(minutes)
        self.hours_var.set(self._shown_hours)

    def _toggle_unit_mode(self):
        """Switch between minutes spinbox and decimal hours entry."""
        if not self.hours_mode:
            self.commit_minutes()
            self._show_hours(int(self._shown_minutes))
            self.duration_spinbox.grid_remove()
            self.duration_info_label.grid_remove()
            self.hours_entry.grid()
            self.mode_toggle_btn.configure(text="m")
            self.hours_mode = True
            self.hours_entry.focus_set()
        else:
            self.commit_hours()
            self.hours_entry.grid_remove()
            self.duration_spinbox.grid()
            self.duration_info_label.grid()
            self.mode_toggle_btn.configure(text="h")
            self.hours_mode = False

    def is_locked(self) -> bool:
        """Return True if this activity's lock checkbox is checked."""
        return self.locked_var.get()

    def destroy(self):
        """Destroy all widgets in this line."""
        self.desc_entry.destroy()
        self.start_entry.destroy()
        self.duration_spinbox.destroy()
        self.hours_entry.destroy()
        self.mode_toggle_btn.destroy()
        self.duration_info_label.destroy()
        self.lock_check.destroy()
        self.remove_btn.destroy()

    def get_description(self) -> str:
        """Get the current description value."""
        return self.desc_var.get()

    def get_start_time_str(self) -> str:
        """Get the current start time string."""
        return self.start_var.get()

    def get_duration_minutes(self) -> int:
        """Get the current (committed) duration in minutes."""
        return int(self._shown_minutes)

    def update_from_activity(self, activity: ActivityLine, is_first: bool):
        """Update widget values from an ActivityLine without triggering callbacks."""
        # Temporarily remove the trace to avoid triggering callbacks
        desc_trace_id = self.desc_var.trace_info()[0][1] if self.desc_var.trace_info() else None

        if desc_trace_id:
            self.desc_var.trace_remove("write", desc_trace_id)

        # Update values
        self.desc_var.set(activity.description)
        # Nor a start time still being typed, or rejected, here.
        keep_start = self.start_var.get() != self._shown_start and not self._committing_start
        start_str = format_time_local(activity.start_time, include_seconds=is_first)
        if not keep_start:
            self.start_var.set(start_str)
        self._shown_start = start_str
        # Another line's change must not wipe a duration still being typed
        # here: keep the text, so it is applied when this field is committed.
        keep_typed = self.has_pending_duration() and not self._committing
        typed_minutes = self.duration_spinbox.get()
        self._show_minutes(activity.duration_minutes)
        if keep_typed and not self.hours_mode:
            self.duration_var.set(typed_minutes)
        if keep_typed and self.hours_mode:
            self._shown_hours = _minutes_to_hours_str(activity.duration_minutes)
        elif self.hours_mode:
            self._show_hours(activity.duration_minutes)

        # Re-add the trace
        self.desc_var.trace_add("write", lambda *args: self._on_desc_change())


@dataclass
class SplitDraft:
    """What a split dialog that auto-snoozed held: its lines and their state."""

    activities: list[ActivityLine]
    locked: list[bool] = field(default_factory=list)
    equal_distribution_mode: bool = False


# Split dialogs that auto-snoozed, by the start of their AFK period, so the next
# prompt for that period can bring the typing back. They last as long as the
# watcher process; a restart loses them.
_drafts: dict[datetime, SplitDraft] = {}

# The same AFK period can come back with another start: the server returns
# duplicated, millisecond-offset events, and once the period has ended its start
# may be advanced past the idle countdown (cf. _COMPLETED_PERIOD_START_SLACK in
# __main__).
_DRAFT_EARLIER = timedelta(seconds=5)
_DRAFT_LATER = timedelta(minutes=10)


def _draft_key(afk_start: datetime | None) -> datetime | None:
    """The key of the draft taken for this AFK period, if there is one."""
    if afk_start is None:
        return None
    return next(
        (
            key
            for key, draft in _drafts.items()
            if key - _DRAFT_EARLIER <= afk_start <= key + _DRAFT_LATER and draft.activities[-1].end_time > afk_start
        ),
        None,
    )


def has_draft(afk_start: datetime | None) -> bool:
    """Is there an auto-snoozed split waiting for this AFK period?"""
    return _draft_key(afk_start) is not None


def fit_draft(draft: list[ActivityLine], afk_start: datetime, afk_duration_seconds: float) -> list[ActivityLine]:
    """Fit a draft's lines to the period as it is now.

    The draft spans the period up to the moment Split was pressed; the period
    itself ends where the user came back, and may start later (see
    _DRAFT_LATER).  The first line takes the difference at the start, the last
    line the one at the end.  If either drops under a minute, the time is shared
    equally instead, keeping the descriptions.
    """

    totals = [a.total_duration_seconds for a in draft]
    totals[0] -= (afk_start - draft[0].start_time).total_seconds()
    totals[-1] += afk_duration_seconds - sum(totals)
    if totals[0] >= 60 and totals[-1] >= 60:
        lines = []
        start = afk_start
        for activity, total in zip(draft, totals, strict=True):
            minutes, seconds = divmod(int(total), 60)
            lines.append(ActivityLine(activity.description, start, minutes, seconds))
            start = lines[-1].end_time
        return lines
    return TimeCalculator.split_equal(afk_start, afk_duration_seconds, len(draft), [a.description for a in draft])


class SplitActivityDialog(simpledialog.Dialog):
    """Dialog for splitting an AFK period into multiple activities.

    Allows users to:
    - Split a single AFK period into multiple sequential activities
    - Add/remove activity lines
    - Edit descriptions, start times, and durations
    - Automatic time consistency enforcement
    """

    def __init__(
        self,
        parent,
        title: str,
        prompt: str,
        afk_start: datetime,
        afk_duration_seconds: float,
        history: list[str],
        timeout_ms: int | None = None,
        draft: SplitDraft | None = None,
    ):
        """Initialize the split activity dialog.

        Args:
            parent: Parent tkinter widget
            title: Dialog window title
            prompt: Prompt text to display
            afk_start: Start time of the AFK period
            afk_duration_seconds: Duration of the AFK period in seconds
            history: List of previous descriptions for abbreviation expansion
            timeout_ms: Auto-snooze after this long without a key press or
                click (None = never); ``timed_out`` then says it happened
            draft: Lines to start with, fitted to this period, instead of two empty ones
        """
        self.prompt = prompt
        self.afk_start = afk_start
        self.afk_duration_seconds = afk_duration_seconds
        self.afk_end = afk_start + timedelta(seconds=afk_duration_seconds)
        self.history = history

        if draft:
            self.activities = draft.activities
            self.equal_distribution_mode = draft.equal_distribution_mode
            self._initial_locks = draft.locked
        else:
            self.activities = TimeCalculator.split_equal(afk_start, afk_duration_seconds, 2)
            self.equal_distribution_mode = True  # Track if user has edited durations
            self._initial_locks = None
        self.timeout_ms = timeout_ms
        self.timed_out = False
        self._timeout_timer = None

        self.activity_widgets = []
        self.result = None  # Will be set to list of ActivityLine on OK, None on Cancel
        self.return_to_single_mode = False  # Flag to indicate returning to single-entry mode
        self.single_mode_description = ""  # Description to use when returning to single mode

        super().__init__(parent, title)

    def body(self, master):
        """Create the dialog body with activity line widgets."""
        self.master_frame = ttk.Frame(master)
        self.master_frame.grid(sticky=tk.W + tk.E + tk.N + tk.S)

        # Prompt label
        prompt_label = ttk.Label(self.master_frame, text=self.prompt, justify=tk.LEFT)
        prompt_label.grid(row=0, column=0, columnspan=7, padx=5, pady=5, sticky=tk.W)

        # Header row
        ttk.Label(self.master_frame, text="Description", font=("TkDefaultFont", 9, "bold")).grid(
            row=1, column=0, padx=5, pady=2, sticky=tk.W
        )
        ttk.Label(self.master_frame, text="Start", font=("TkDefaultFont", 9, "bold")).grid(
            row=1, column=1, padx=5, pady=2, sticky=tk.W
        )
        ttk.Label(self.master_frame, text="Mins", font=("TkDefaultFont", 9, "bold")).grid(
            row=1, column=2, padx=5, pady=2, sticky=tk.W
        )
        ttk.Label(self.master_frame, text="Lock", font=("TkDefaultFont", 9, "bold")).grid(
            row=1, column=5, padx=5, pady=2, sticky=tk.W
        )

        # Activities will be drawn starting at row 2
        self.first_activity_row = 2

        # Draw initial activity widgets
        self.redraw_activities(getattr(self, "_initial_locks", None))

        # Configure column resizing
        self.master_frame.columnconfigure(0, weight=1)

        # Auto-snooze if left alone, as the ordinary prompt does: an open split
        # dialog holds the watcher's poll loop. Typing or clicking starts it over
        # (not the few keys whose handlers return "break", such as Tab).
        if self.timeout_ms:
            self._arm_timeout()
            self.bind("<KeyPress>", self._arm_timeout, add="+")
            self.bind("<ButtonPress>", self._arm_timeout, add="+")

        # Focus on first description field
        if self.activity_widgets:
            return self.activity_widgets[0].desc_entry
        return None

    def _arm_timeout(self, event=None) -> None:  # noqa: ARG002
        """(Re)start the left-alone-for-too-long countdown."""
        if self._timeout_timer is not None:
            self.after_cancel(self._timeout_timer)
        self._timeout_timer = self.after(self.timeout_ms, self._auto_snooze)

    def _auto_snooze(self) -> None:
        """Nobody touched the dialog in time: close it, keeping what was typed."""
        self._timeout_timer = None
        # Values still being typed have seen no FocusOut; a rejected one is lost.
        self.commit_pending_starts()
        self.commit_pending_durations()
        self.draft = SplitDraft(
            list(self.activities), [w.is_locked() for w in self.activity_widgets], self.equal_distribution_mode
        )
        self.timed_out = True
        logger.info(f"Split dialog untouched for {self.timeout_ms // 1000}s — auto-snoozing, keeping the lines")
        self.cancel()

    def destroy(self):
        """Disarm the countdown: it must not fire at a dialog that is gone."""
        if getattr(self, "_timeout_timer", None) is not None:
            self.after_cancel(self._timeout_timer)
            self._timeout_timer = None
        super().destroy()

    def redraw_activities(self, locked_states: list[bool] | None = None):
        """Redraw all activity line widgets.

        Args:
            locked_states: Lock checkbox state per activity. The widgets are
                destroyed and recreated here, so lock state must be carried over
                explicitly; callers that add/remove lines pass a remapped list.
                Defaults to the current widgets' state (padded with False).
        """
        if locked_states is None:
            locked_states = [w.is_locked() for w in self.activity_widgets]
        locked_states = (locked_states + [False] * len(self.activities))[: len(self.activities)]

        # Clear existing widgets
        for widget in self.activity_widgets:
            widget.destroy()
        self.activity_widgets = []

        # Destroy add button if it exists
        if hasattr(self, "add_btn"):
            self.add_btn.destroy()
        if hasattr(self, "distribute_btn"):
            self.distribute_btn.destroy()

        # Create new widgets for each activity
        for i, activity in enumerate(self.activities):
            row = self.first_activity_row + i
            widget = ActivityLineWidget(
                parent=self.master_frame,
                row=row,
                index=i,
                activity=activity,
                is_first=(i == 0),
                on_change_callback=lambda field, value, idx=i: self.on_activity_changed(idx, field, value),
                on_remove_callback=self.remove_activity_line,
                locked=locked_states[i],
            )
            self.activity_widgets.append(widget)

        # Add button below all activities
        add_row = self.first_activity_row + len(self.activities)
        self.add_btn = ttk.Button(self.master_frame, text="+", command=self.add_activity_line)
        self.add_btn.grid(row=add_row, column=0, padx=5, pady=5, sticky=tk.W)
        self.distribute_btn = ttk.Button(self.master_frame, text="Distribute equally", command=self.distribute_equally)
        self.distribute_btn.grid(row=add_row, column=1, columnspan=5, padx=5, pady=5, sticky=tk.W)

        self._setup_tab_order()

    def _setup_tab_order(self):
        """Bind Tab/Shift-Tab so desc fields cycle among themselves and duration fields do the same."""
        n = len(self.activity_widgets)
        if n < 2:
            return

        def make_desc_handler(target):
            def handler(event):
                target.desc_entry.focus_set()
                return "break"

            return handler

        def make_duration_handler(target):
            def handler(event):
                # Focus whichever duration input is currently visible on the target row
                if target.hours_mode:
                    target.hours_entry.focus_set()
                else:
                    target.duration_spinbox.focus_set()
                return "break"

            return handler

        for i, widget in enumerate(self.activity_widgets):
            next_w = self.activity_widgets[(i + 1) % n]
            prev_w = self.activity_widgets[(i - 1) % n]
            widget.desc_entry.bind("<Tab>", make_desc_handler(next_w))
            widget.desc_entry.bind("<ISO_Left_Tab>", make_desc_handler(prev_w))
            widget.duration_spinbox.bind("<Tab>", make_duration_handler(next_w))
            widget.duration_spinbox.bind("<ISO_Left_Tab>", make_duration_handler(prev_w))
            widget.hours_entry.bind("<Tab>", make_duration_handler(next_w))
            widget.hours_entry.bind("<ISO_Left_Tab>", make_duration_handler(prev_w))

    def on_activity_changed(self, changed_index: int, field: str, value) -> bool:
        """Handle changes to any activity field.

        Args:
            changed_index: Index of the activity that was changed
            field: Which field was changed ('description', 'start_time', or 'duration')
            value: The new value

        Returns:
            False if the change was rejected
        """
        # Mark that user has made edits (disable equal distribution mode)
        self.equal_distribution_mode = False
        if field != "start_time":
            self.commit_pending_starts()

        try:
            if field == "description":
                # Just update the description in the activity
                activity = self.activities[changed_index]
                self.activities[changed_index] = ActivityLine(
                    description=value,
                    start_time=activity.start_time,
                    duration_minutes=activity.duration_minutes,
                    duration_seconds=activity.duration_seconds,
                )
                logger.debug(f"Activity {changed_index} description updated to: '{value}'")

            elif field == "duration":
                # Use TimeCalculator to spread the delta across unlocked activities
                locked = {i for i, w in enumerate(self.activity_widgets) if w.is_locked()}
                logger.debug(f"Activity {changed_index} duration changed to {value} minutes (locked={locked})")
                self.activities = TimeCalculator.adjust_duration_spread(
                    self.activities, index=changed_index, new_duration_minutes=value, locked_indices=locked
                )

                # Log all activity durations after recalculation
                for i, activity in enumerate(self.activities):
                    logger.debug(
                        f"  Activity {i}: '{activity.description}' - "
                        f"{activity.start_time.strftime('%H:%M:%S')} - "
                        f"{activity.duration_minutes}m {activity.duration_seconds}s"
                    )

                # Update all widgets to reflect changes (without triggering callbacks)
                for i, (widget, activity) in enumerate(zip(self.activity_widgets, self.activities)):
                    widget.update_from_activity(activity, i == 0)

            elif field == "start_time":
                # Parse start time string (HH:MM format) and adjust
                if changed_index == 0:
                    # First activity start time is not editable
                    logger.warning("Cannot edit start time of first activity")
                    return False

                try:
                    # Parse HH:MM format
                    parts = value.split(":")
                    if len(parts) != 2:
                        logger.warning(f"Invalid start time format: {value}")
                        return False

                    hours = int(parts[0])
                    minutes = int(parts[1])

                    if hours < 0 or hours > 23 or minutes < 0 or minutes > 59:
                        logger.warning(f"Invalid time values: {hours}:{minutes}")
                        return False

                    # The widget displays times in local timezone (format_time_local),
                    # so the user-entered hour/minute are in local time.  Only the
                    # time is typed: take the day that puts it closest to the old
                    # start, so 00:30 in a night that started 22:16 is the next day.
                    old_start = self.activities[changed_index].start_time.astimezone(LOCAL_TIMEZONE)
                    candidates = [
                        (old_start + timedelta(days=days)).replace(hour=hours, minute=minutes, second=0, microsecond=0)
                        for days in (-1, 0, 1)
                    ]
                    # A day that puts it inside the period, after the previous line,
                    # wins over a closer one that doesn't (periods over 12 hours).
                    previous_start = self.activities[changed_index - 1].start_time
                    inside = [c for c in candidates if previous_start < c < self.afk_end]
                    new_start = min(inside or candidates, key=lambda c: abs(c - old_start))

                    logger.debug(f"Activity {changed_index} start time changed to {new_start.strftime('%H:%M')}")

                    # Use TimeCalculator to adjust the start time
                    self.activities = TimeCalculator.adjust_start_time(
                        self.activities, index=changed_index, new_start=new_start, original_end=self.afk_end
                    )

                    # Log all activities after recalculation
                    for i, activity in enumerate(self.activities):
                        logger.debug(
                            f"  Activity {i}: '{activity.description}' - "
                            f"{activity.start_time.strftime('%H:%M:%S')} - "
                            f"{activity.duration_minutes}m {activity.duration_seconds}s"
                        )

                    # Update all widgets to reflect changes
                    for i, (widget, activity) in enumerate(zip(self.activity_widgets, self.activities)):
                        widget.update_from_activity(activity, i == 0)

                except (ValueError, IndexError) as e:
                    logger.warning(f"Error parsing start time '{value}': {e}")
                    return False

        except (ValueError, tk.TclError) as e:
            logger.warning(f"Error updating activity {changed_index}: {e}")
            return False
        return True

    def commit_pending_starts(self) -> list[str]:
        """Commit start times still being typed, before anything redraws them.

        Returns the typed times that were rejected (and left in place).
        """
        rejected = []
        for widget in self.activity_widgets:
            typed = widget.start_var.get()
            if not widget.commit_start(revert=False):
                rejected.append(typed)
        return rejected

    def commit_pending_durations(self) -> list[str]:
        """Commit durations still being typed, before anything redraws or reads them.

        Returns the typed values that were rejected (and left in place).
        """
        rejected = []
        for widget in self.activity_widgets:
            if widget.hours_mode:
                typed = widget.hours_var.get()
                ok = widget.commit_hours(revert=False)
            else:
                typed = widget.duration_spinbox.get()
                ok = widget.commit_minutes(revert=False)
            if not ok:
                rejected.append(typed)
        return rejected

    def _commit_pending_before_redraw(self, title: str) -> bool:
        """Commit values still being typed, before lines are redrawn or recalculated.

        A rejected value is named in an error box titled ``title`` and left in
        its field; returns False then, and the caller must change nothing.
        """
        rejected = self.commit_pending_starts() + self.commit_pending_durations()
        if rejected:
            tk.messagebox.showerror(title, f"Invalid value: {rejected[0]}")
            return False
        return True

    def add_activity_line(self):
        """Add a new activity line, preserving lock state of existing lines."""
        if not self._commit_pending_before_redraw("Cannot Add Activity"):
            return
        locked_states = [w.is_locked() for w in self.activity_widgets]
        locked_indices = {i for i, locked in enumerate(locked_states) if locked}
        # A locked line's duration must never change, so equal redistribution
        # is off the table as soon as anything is locked.
        use_equal = self.equal_distribution_mode and not locked_indices
        try:
            self.activities = TimeCalculator.add_activity(
                self.activities,
                self.afk_end,
                equal_distribution=use_equal,
                original_start=self.afk_start if use_equal else None,
                original_duration_seconds=self.afk_duration_seconds if use_equal else None,
                locked_indices=locked_indices,
            )
            self.redraw_activities(locked_states + [False])
        except ValueError as e:
            # Show error message
            tk.messagebox.showerror("Cannot Add Activity", str(e))

    def remove_activity_line(self, index: int):
        """Remove an activity line, preserving lock state of the remaining lines."""
        # What is typed into the line being removed goes with it, unless the
        # removal is refused.
        target = self.activity_widgets[index]
        typed = target.take_pending()
        if not self._commit_pending_before_redraw("Cannot Remove Activity"):
            target.restore_pending(typed)
            return
        locked_states = [w.is_locked() for i, w in enumerate(self.activity_widgets) if i != index]
        self.activities = TimeCalculator.remove_activity(self.activities, index)

        # If only 1 activity left, return to single-entry mode (exit split mode)
        if len(self.activities) <= 1:
            logger.info("Only 1 activity remaining, returning to single-entry mode")
            self.return_to_single_mode = True
            if self.activities:
                self.single_mode_description = self.activities[0].description
            else:
                self.single_mode_description = ""
            # Close the dialog
            self.destroy()
            return

        self.redraw_activities(locked_states)

    def distribute_equally(self):
        """Share the time equally among the lines that aren't locked."""
        if not self._commit_pending_before_redraw("Cannot Distribute Time"):
            return
        locked = {i for i, w in enumerate(self.activity_widgets) if w.is_locked()}
        try:
            self.activities = TimeCalculator.distribute_equal(self.activities, self.afk_end, locked_indices=locked)
        except ValueError as e:
            tk.messagebox.showerror("Cannot Distribute Time", str(e))
            return
        for i, (widget, activity) in enumerate(zip(self.activity_widgets, self.activities)):
            widget.update_from_activity(activity, i == 0)

    def buttonbox(self):
        """Create OK and Cancel buttons."""
        box = ttk.Frame(self)

        ok_btn = ttk.Button(box, text="OK", width=10, command=self.ok, default=tk.ACTIVE)
        ok_btn.pack(side=tk.LEFT, padx=5, pady=5)

        cancel_btn = ttk.Button(box, text="Cancel", width=10, command=self.cancel)
        cancel_btn.pack(side=tk.LEFT, padx=5, pady=5)

        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

        # Keyboard shortcuts for add/remove
        self.bind("<Control-plus>", lambda e: self.add_activity_line())
        self.bind("<Control-equal>", lambda e: self.add_activity_line())  # + without shift

        box.pack()

    def validate(self) -> bool:
        """Validate the split activity data before accepting."""
        # A value still being typed when OK is pressed from the keyboard has
        # seen no FocusOut. A rejected one stays in its field, for the user to
        # correct (FocusOut leaves it there too).
        rejected = self.commit_pending_starts()
        if rejected:
            tk.messagebox.showerror("Invalid Split", f"Invalid start time: {rejected[0]}")
            return False
        rejected = self.commit_pending_durations()
        if rejected:
            tk.messagebox.showerror("Invalid Split", f"Invalid duration: {rejected[0]}")
            return False

        # Create SplitActivityData and validate
        data = SplitActivityData(
            original_start=self.afk_start,
            original_duration_seconds=self.afk_duration_seconds,
            activities=self.activities,
        )

        errors = data.validate()
        if errors:
            # Log validation errors
            logger.error("Validation failed:")
            for err in errors:
                logger.error(f"  • {err}")

            error_msg = "Validation errors:\n\n" + "\n".join(f"• {err}" for err in errors)
            tk.messagebox.showerror("Invalid Split", error_msg)
            return False

        return True

    def apply(self):
        """Called when OK is clicked and validation passes."""
        self.result = self.activities


def ask_split_activities(
    title: str,
    prompt: str,
    afk_start: datetime,
    afk_duration_seconds: float,
    history: list[str],
    parent: tk.Misc | None = None,
    timeout_ms: int | None = None,
) -> list[ActivityLine] | None | str:
    """Show split activity dialog and return list of activities, description, or None.

    Args:
        title: Dialog window title
        prompt: Prompt text to display
        afk_start: Start time of the AFK period
        afk_duration_seconds: Duration of the AFK period in seconds
        history: List of previous descriptions for abbreviation expansion
        parent: Parent tkinter widget (optional)
        timeout_ms: Auto-snooze an untouched dialog after this long (None =
            never).  The lines are kept as a draft that the next call for the
            same AFK period opens with; any other way of closing drops it.

    Returns:
        - List of ActivityLine objects if OK clicked in split mode
        - String description if user removed activities down to 1 (return to single mode)
        - None if cancelled
    """
    # A root of our own is a second Tk interpreter and a second X connection in
    # the same process, and nothing touches it again once we return — which is
    # why it is destroyed here, and why callers should pass the parent they
    # already have (dialog.get_root()) instead.
    own_root = None
    if parent is None:
        own_root = tk.Tk()
        own_root.withdraw()
        parent = own_root

    try:
        key = _draft_key(afk_start)
        draft = _drafts.pop(key) if key is not None else None
        if draft:
            draft.activities = fit_draft(draft.activities, afk_start, afk_duration_seconds)
        dialog = SplitActivityDialog(
            parent,
            title,
            prompt,
            afk_start,
            afk_duration_seconds,
            history,
            timeout_ms=timeout_ms,
            draft=draft,
        )

        if dialog.timed_out:
            _drafts[afk_start] = dialog.draft
            return None

        # Check if user removed activities down to 1 (return to single mode)
        if dialog.return_to_single_mode:
            return dialog.single_mode_description

        return dialog.result
    finally:
        # Cancel is where the missing flush showed: it destroys the window
        # without withdrawing it first (Dialog.ok does withdraw, which
        # flushes), so the window stayed on the screen, mapped and
        # unresponsive.
        #
        # A dialog whose constructor raised never destroyed itself at all, and
        # the exception left no reference to it either — hence the sweep rather
        # than a variable. On every other path it finds nothing to do.
        with contextlib.suppress(tk.TclError):
            for child in parent.winfo_children():
                if isinstance(child, SplitActivityDialog) and child.winfo_exists():
                    child.destroy()
        if own_root is not None:
            with contextlib.suppress(tk.TclError):
                own_root.destroy()
        else:
            flush_closed_windows(parent)
