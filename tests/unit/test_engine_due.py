"""
test_engine_due.py
Unit tests for the due rule: which strategies run this tick, including right after a restart
"""

#Standard Library
from datetime import datetime, timedelta, timezone

#Local Imports
from engine.due import is_due

CLOSE = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
"""The newest candle's end: 10:00 New York"""

OPEN = datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc)
"""The day's open: 9:30 New York"""

YESTERDAY = datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc)
"""The previous day's last candle's end: 16:00 New York"""

def test_new_candle_is_due():
    """Run a strategy once a newer candle than the one it last ran on has closed"""

    assert is_due(CLOSE, last_close=CLOSE - timedelta(minutes=15))

def test_same_candle_is_not_due_again():
    """Don't rerun a strategy on the candle it already ran on"""

    assert not is_due(CLOSE, last_close=CLOSE)

def test_after_a_restart_the_current_candle_is_not_due():
    """With no memory, skip even a candle that closed seconds ago: a tick before the restart may have run it"""

    assert not is_due(CLOSE, last_close=None)

def test_nothing_closed_is_not_due():
    """Don't run when the calendar has no finished candle"""

    assert not is_due(None, last_close=None)

def test_yesterdays_last_candle_is_not_due_when_only_todays_count():
    """Skip a candle that ended before today's open, however long the strategy has been running"""

    assert not is_due(YESTERDAY, last_close=YESTERDAY - timedelta(minutes=15), session_open=OPEN)

def test_todays_first_candle_is_due_when_only_todays_count():
    """Run on the day's first candle after skipping yesterday's last one"""

    assert is_due(OPEN + timedelta(minutes=1), last_close=YESTERDAY - timedelta(minutes=15), session_open=OPEN)
