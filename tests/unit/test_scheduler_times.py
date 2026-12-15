"""
test_scheduler_times.py
Unit tests for turning each job's time into the moment it runs on one trading day
"""

#Standard Library
from datetime import datetime, timezone

#Third Party Libraries
import pytest

#Local Imports
from scheduling.jobs_file import Job, job_times

WINTER_OPEN = datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)
WINTER_CLOSE = datetime(2026, 1, 15, 21, 0, tzinfo=timezone.utc)
SUMMER_OPEN = datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)
SUMMER_CLOSE = datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)
HALF_DAY_CLOSE = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
HALF_DAY_OPEN = datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc)

def one_job(at: str):
    """Return a single job running at the given time"""
    return [Job(name="audit", script="paper_audit_check.py", args=(), at=at)]

@pytest.mark.parametrize("open_at, close_at, expected", [
    (WINTER_OPEN, WINTER_CLOSE, datetime(2026, 1, 15, 15, 45, tzinfo=timezone.utc)),
    (SUMMER_OPEN, SUMMER_CLOSE, datetime(2026, 7, 15, 14, 45, tzinfo=timezone.utc)),
])
def test_job_times_reads_a_clock_time_in_new_york(open_at, close_at, expected):
    """Read 10:45 as New York time: 15:45 UTC in winter, 14:45 UTC in summer"""
    times = job_times(one_job("10:45"), open_at, close_at)

    assert times == {"audit": expected}

@pytest.mark.parametrize("at, expected", [
    ("open", datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)),
    ("open+5m", datetime(2026, 1, 15, 14, 35, tzinfo=timezone.utc)),
    ("close", datetime(2026, 1, 15, 21, 0, tzinfo=timezone.utc)),
    ("close-60m", datetime(2026, 1, 15, 20, 0, tzinfo=timezone.utc)),
    ("close+20m", datetime(2026, 1, 15, 21, 20, tzinfo=timezone.utc)),
])
def test_job_times_counts_minutes_from_the_open_or_close(at, expected):
    """Count whole minutes after (+) or before (-) the day's open or close"""
    times = job_times(one_job(at), WINTER_OPEN, WINTER_CLOSE)

    assert times == {"audit": expected}

def test_job_times_follows_an_early_close():
    """Run close-60m at noon New York on a half day that closes at 13:00"""
    times = job_times(one_job("close-60m"), HALF_DAY_OPEN, HALF_DAY_CLOSE)

    assert times == {"audit": datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)}

def test_job_times_uses_the_new_york_date_of_the_open():
    """Put a clock time on the open's New York date, even late in the evening when UTC is a day ahead"""
    times = job_times(one_job("21:00"), WINTER_OPEN, WINTER_CLOSE)

    assert times == {"audit": datetime(2026, 1, 16, 2, 0, tzinfo=timezone.utc)}

def test_job_times_returns_utc():
    """Return every time in UTC, so it compares with the UTC clock"""
    times = job_times(one_job("10:45"), WINTER_OPEN, WINTER_CLOSE)

    assert times["audit"].utcoffset().total_seconds() == 0
