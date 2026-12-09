"""Tests for utils module."""

import os
import subprocess
import sys
import zoneinfo
from datetime import UTC, datetime, timedelta, timezone

import pytest

from aw_watcher_afk_prompt.utils import (
    LOCAL_TIMEZONE,
    STALE_AGE_THRESHOLD,
    WARNING_SYMBOL,
    format_age,
    format_duration,
    format_time_local,
    parse_time_local,
)


def _local_times(tz: str) -> list[str]:
    """Local times of a summer and a winter instant, in a fresh process with TZ set."""
    code = (
        "from datetime import UTC, datetime\n"
        "from aw_watcher_afk_prompt.utils import LOCAL_TIMEZONE\n"
        "print(datetime(2026, 7, 1, 12, tzinfo=UTC).astimezone(LOCAL_TIMEZONE).strftime('%H:%M'))\n"
        "print(datetime(2026, 11, 3, 18, 32, tzinfo=UTC).astimezone(LOCAL_TIMEZONE).strftime('%H:%M'))\n"
    )
    env = {**os.environ, "TZ": tz}
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.split()


def test_local_timezone_follows_daylight_saving_time() -> None:
    """A long-running watcher must not keep the offset it was started with.

    Started in summer time, it showed every time an hour late once the
    clocks went back.
    """
    try:
        zoneinfo.ZoneInfo("Europe/Oslo")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database on this host")
    assert _local_times("Europe/Oslo") == ["14:00", "19:32"]


def test_local_timezone_survives_a_tz_without_a_zone_name() -> None:
    """A TZ that names no zone falls back to the current offset rather than crashing."""
    assert _local_times("UTC-3") == ["15:00", "21:32"]


class TestFormatTimeLocal:
    """Tests for the format_time_local function."""

    def test_converts_utc_to_local(self) -> None:
        """Test that UTC times are converted to local timezone."""
        utc_time = datetime(2025, 1, 15, 12, 30, 0, tzinfo=UTC)
        result = format_time_local(utc_time)

        # The result should be the local time equivalent
        expected_local = utc_time.astimezone(LOCAL_TIMEZONE)
        # Check that the formatted time matches the local conversion
        assert result == expected_local.strftime("%H:%M") or result == expected_local.strftime("%I:%M %p").lstrip("0")

    def test_includes_seconds_when_requested(self) -> None:
        """Test that seconds are included when include_seconds=True."""
        utc_time = datetime(2025, 1, 15, 12, 30, 45, tzinfo=UTC)
        result = format_time_local(utc_time, include_seconds=True)

        # Should contain seconds (either HH:MM:SS or H:MM:SS AM/PM format)
        assert "45" in result or ":45" in result

    def test_no_seconds_by_default(self) -> None:
        """Test that seconds are not included by default."""
        utc_time = datetime(2025, 1, 15, 12, 30, 45, tzinfo=UTC)
        result = format_time_local(utc_time)

        # Should not contain seconds
        # Format is either HH:MM or H:MM AM/PM
        parts = result.replace(" AM", "").replace(" PM", "").split(":")
        assert len(parts) == 2  # Only hours and minutes

    def test_handles_timezone_aware_datetime(self) -> None:
        """Test that timezone-aware datetimes are handled correctly."""
        # Create a datetime in a different timezone (UTC+5)
        tz_plus5 = timezone(timedelta(hours=5))
        dt = datetime(2025, 1, 15, 17, 30, 0, tzinfo=tz_plus5)

        result = format_time_local(dt)

        # The result should be a valid time string
        assert result is not None
        assert len(result) >= 4  # At minimum "H:MM"

    def test_output_format_is_consistent(self) -> None:
        """Test that output format is consistent for same locale."""
        utc_time1 = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        utc_time2 = datetime(2025, 1, 15, 22, 0, 0, tzinfo=UTC)

        result1 = format_time_local(utc_time1)
        result2 = format_time_local(utc_time2)

        # Both should use same format (either both 24h or both 12h)
        is_12h_1 = "AM" in result1 or "PM" in result1
        is_12h_2 = "AM" in result2 or "PM" in result2
        assert is_12h_1 == is_12h_2


class TestParseTimeLocal:
    """parse_time_local reads back what format_time_local shows, in either clock."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("14:30", (14, 30)),
            ("00:30", (0, 30)),
            ("7:05", (7, 5)),
            ("2:30 PM", (14, 30)),
            ("2:30 pm", (14, 30)),
            ("2:30PM", (14, 30)),
            (" 02:30  Am ", (2, 30)),
            ("12:15 AM", (0, 15)),
            ("12:15 PM", (12, 15)),
        ],
    )
    def test_parses(self, text, expected) -> None:
        parsed = parse_time_local(text)
        assert (parsed.hour, parsed.minute) == expected

    @pytest.mark.parametrize("text", ["", "1430", "0:300", "24:00", "13:30 PM", "0:30 AM", "2:30 XM", "2:30:15"])
    def test_rejects(self, text) -> None:
        with pytest.raises(ValueError):
            parse_time_local(text)

    @pytest.mark.parametrize("t_fmt", ["%H:%M:%S", "%I:%M:%S %p"])
    def test_round_trips_format_time_local(self, monkeypatch, t_fmt) -> None:
        """Whatever clock the locale prefers, the shown time parses back."""
        monkeypatch.setattr("locale.nl_langinfo", lambda item: t_fmt)
        for hour in (0, 9, 12, 21):
            dt = datetime(2025, 1, 15, hour, 7, tzinfo=LOCAL_TIMEZONE)
            parsed = parse_time_local(format_time_local(dt))
            assert (parsed.hour, parsed.minute) == (hour, 7)


class TestFormatDuration:
    """Tests for the format_duration function."""

    def test_minutes_only(self) -> None:
        """Test durations less than an hour show just minutes."""
        assert format_duration(timedelta(minutes=45)) == "45 minutes"
        assert format_duration(timedelta(minutes=5)) == "5 minutes"
        assert format_duration(timedelta(minutes=1)) == "1 minute"

    def test_hours_and_minutes(self) -> None:
        """Test durations between 1 and 24 hours show hours and minutes."""
        assert format_duration(timedelta(hours=2, minutes=30)) == "2 hours 30 minutes"
        assert format_duration(timedelta(hours=1, minutes=0)) == "1 hour"
        assert format_duration(timedelta(hours=1, minutes=1)) == "1 hour 1 minute"
        assert format_duration(timedelta(hours=5, minutes=15)) == "5 hours 15 minutes"

    def test_days_and_hours(self) -> None:
        """Test very long durations show days and hours."""
        assert format_duration(timedelta(days=1, hours=3)) == "1 day 3 hours"
        assert format_duration(timedelta(days=2, hours=0)) == "2 days"
        assert format_duration(timedelta(days=1, hours=1)) == "1 day 1 hour"
        assert format_duration(timedelta(hours=27, minutes=23)) == "1 day 3 hours"

    def test_accepts_float_seconds(self) -> None:
        """Test that float seconds are accepted as input."""
        assert format_duration(2700.0) == "45 minutes"  # 45 * 60
        assert format_duration(5400.0) == "1 hour 30 minutes"  # 90 * 60

    def test_1643_minutes_example(self) -> None:
        """Test the specific case from the bug report (1643 minutes)."""
        result = format_duration(timedelta(minutes=1643))
        assert result == "1 day 3 hours"


class TestFormatAge:
    """Tests for the format_age function."""

    def test_seconds_ago(self) -> None:
        """Sub-minute ages are reported in seconds."""
        assert format_age(timedelta(seconds=5)) == "5 seconds ago"
        assert format_age(timedelta(seconds=1)) == "1 second ago"

    def test_zero_and_negative_clamped(self) -> None:
        """Zero or (clock-skew) negative ages don't produce nonsense."""
        assert format_age(timedelta(seconds=0)) == "0 seconds ago"
        assert format_age(timedelta(seconds=-30)) == "0 seconds ago"

    def test_minutes_ago(self) -> None:
        """Minute-scale ages reuse the duration formatter."""
        assert format_age(timedelta(minutes=5)) == "5 minutes ago"
        assert format_age(timedelta(minutes=1)) == "1 minute ago"

    def test_accepts_float_seconds(self) -> None:
        """A raw float (seconds) is accepted, like format_duration."""
        assert format_age(45.0) == "45 seconds ago"
        assert format_age(300.0) == "5 minutes ago"

    def test_no_warning_when_fresh(self) -> None:
        """Fresh ages (below the stale threshold) carry no warning symbol."""
        result = format_age(timedelta(minutes=1))
        assert WARNING_SYMBOL not in result

    def test_warning_when_stale(self) -> None:
        """Ages at or beyond the stale threshold are flagged with a warning symbol."""
        result = format_age(STALE_AGE_THRESHOLD)
        assert result.startswith(WARNING_SYMBOL)
        assert "ago" in result

    def test_warning_for_old_period(self) -> None:
        """A multi-hour-old period is clearly flagged."""
        result = format_age(timedelta(hours=3))
        assert result.startswith(WARNING_SYMBOL)
        assert "3 hours ago" in result

    def test_custom_threshold(self) -> None:
        """The stale threshold can be overridden."""
        assert WARNING_SYMBOL not in format_age(timedelta(minutes=5), stale_threshold=timedelta(minutes=10))
        assert format_age(timedelta(minutes=15), stale_threshold=timedelta(minutes=10)).startswith(WARNING_SYMBOL)
