"""
test_ticker_fill_override.py
Integration tests for the fill_override_changed record: every change of a ticker's fill override is kept
"""

#Third Party Libraries
import pytest

#Local Imports
from risk_samples import as_admin

def add_ticker(conn, ticker: str, fill_override: int | None = None):
    """Save a ticker with a fill override, as the admin sets it"""
    as_admin(conn, "INSERT INTO tickers (ticker, first_seen, fill_override) VALUES (?, '2026-12-01', ?)",
             (ticker, fill_override))

def override_events(conn) -> list:
    """Return the details of every fill_override_changed event, oldest first"""
    rows = conn.execute("SELECT details FROM bot_events WHERE event_type = 'fill_override_changed' "
                        "ORDER BY bot_event_id").fetchall()
    return [row.details for row in rows]

@pytest.mark.parametrize("before, after, says", [
    (None, 1, "ZZTA fill override changed from NULL to 1"),
    (1, 0, "ZZTA fill override changed from 1 to 0"),
    (0, None, "ZZTA fill override changed from 0 to NULL"),
])
def test_fill_override_change_is_recorded_with_old_and_new_value(bot_conn, before, after, says):
    """Write a fill_override_changed event naming the ticker and both values, NULL counted as a value"""
    add_ticker(bot_conn, "ZZTA", before)

    as_admin(bot_conn, "UPDATE tickers SET fill_override = ? WHERE ticker = 'ZZTA'", (after,))

    assert override_events(bot_conn) == [says]

@pytest.mark.parametrize("statement", ["UPDATE tickers SET fill_override = fill_override WHERE ticker LIKE 'ZZT%'",
                                       "UPDATE tickers SET is_active = 0 WHERE ticker LIKE 'ZZT%'"])
def test_same_value_or_another_column_writes_nothing(bot_conn, statement):
    """Write no event when the override is saved unchanged (NULL included) or another column changes"""
    add_ticker(bot_conn, "ZZTA", 1)
    add_ticker(bot_conn, "ZZTB", None)

    as_admin(bot_conn, statement)

    assert override_events(bot_conn) == []

def test_one_update_of_several_tickers_records_each_change(bot_conn):
    """Write one event per ticker whose override changed in a single update"""
    add_ticker(bot_conn, "ZZTA", None)
    add_ticker(bot_conn, "ZZTB", 0)
    add_ticker(bot_conn, "ZZTC", 1)

    as_admin(bot_conn, "UPDATE tickers SET fill_override = 1 WHERE ticker LIKE 'ZZT%'")

    assert sorted(override_events(bot_conn)) == ["ZZTA fill override changed from NULL to 1",
                                                 "ZZTB fill override changed from 0 to 1"]
