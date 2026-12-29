"""
test_lock_wait.py
Integration tests for waiting on locks: reads see the last committed rows instead of waiting on an unfinished write,
a write or a locking read that waits past the lock wait fails as a data error, never as a lost connection, and the
reads that decide a write wait for a row another connection is still writing
"""

#Standard Library
from datetime import date, datetime
from decimal import Decimal
import time

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from fill_samples import NOW, StatementLog, add_bracket, add_strategy, fill
from fills.handler import process_update
from storage.connections import apply_lock_wait, is_connection_error, is_lock_timeout, row_versioning_on
from storage.exits import check_close_rows
from storage.fills import find_order_row, insert_position
from storage.watchlist import get_or_create_ticker

TICKER = "LOCKT"
TODAY = date(2026, 12, 28)
LOCK_WAIT_SECONDS = 1
FAIL_WITHIN_SECONDS = 5
QUERY_SECONDS = 2 * FAIL_WITHIN_SECONDS
"""The driver's query timeout, so a lock wait that stopped working fails the test instead of hanging it"""

def waiting(conn):
    """Give conn the test's lock wait and a query timeout above it; return conn"""
    apply_lock_wait(conn, LOCK_WAIT_SECONDS)
    conn.timeout = QUERY_SECONDS
    return conn

def test_row_versioning_is_on(admin_conn):
    """Read committed rows by their last committed version, as Azure SQL does by default"""
    on = admin_conn.execute("SELECT is_read_committed_snapshot_on FROM sys.databases WHERE name = DB_NAME()").fetchval()

    assert on

def test_bot_can_read_whether_row_versioning_is_on(bot_conn):
    """Let the bot's own login see that its database reads with row versioning"""
    assert row_versioning_on(bot_conn) is True

def test_read_never_waits_on_an_unfinished_write(bot_connect):
    """Return at once without the row another connection inserted and hasn't committed"""
    writer, reader = bot_connect(), waiting(bot_connect())
    get_or_create_ticker(writer, TICKER, TODAY)

    rows = reader.execute("SELECT ticker_id FROM tickers WHERE ticker = ?", TICKER).fetchall()

    assert rows == []

def test_write_that_waits_past_the_lock_wait_fails_as_a_data_error(bot_connect):
    """Fail a write blocked by another connection's lock within the wait, as SQL Server error 1222, not a lost link"""
    writer, blocked = bot_connect(), waiting(bot_connect())
    get_or_create_ticker(writer, TICKER, TODAY)
    started = time.monotonic()

    with pytest.raises(pyodbc.Error) as caught:
        blocked.execute("INSERT INTO tickers (ticker, first_seen) VALUES (?, ?)", (TICKER, TODAY))

    assert time.monotonic() - started < FAIL_WITHIN_SECONDS
    assert is_lock_timeout(caught.value) and not is_connection_error(caught.value)

def held_rows(writer) -> dict:
    """Insert a strategy, ticker, position and buy order on writer without committing; return their ids"""
    strategy_id = add_strategy(writer, name="lockheld")
    ticker_id = get_or_create_ticker(writer, TICKER, TODAY)
    position_id = insert_position(writer, strategy_id=strategy_id, ticker_id=ticker_id, signal_id=None,
                                  time_frame="15Min", holding_type="day", opened_at=datetime(2026, 12, 28, 15),
                                  quantity=1, price=Decimal("5.00"))
    order_id = add_bracket(writer, strategy_id, legs=False)["buy"]
    return {"position_id": position_id, "strategy_id": strategy_id, "ticker_id": ticker_id, "order_ids": [order_id]}

@pytest.mark.parametrize("held", ["position_id", "strategy_id", "ticker_id", "order_ids"])
def test_close_rows_check_fails_on_a_row_another_connection_holds(bot_connect, held):
    """Fail the check before a close cancels anything when one of the rows its sell writes or refers to is locked"""
    writer, closer = bot_connect(), waiting(bot_connect())
    ids = held_rows(writer)
    free = {"position_id": -1, "strategy_id": -1, "ticker_id": -1, "order_ids": [-1]}

    with pytest.raises(pyodbc.Error) as caught:
        check_close_rows(closer, **{**free, held: ids[held]})

    assert is_lock_timeout(caught.value)

def test_close_rows_check_passes_when_no_row_is_held(bot_connect):
    """Return quietly when every row the close needs is free"""
    check_close_rows(waiting(bot_connect()), position_id=-1, strategy_id=-1, ticker_id=-1, order_ids=[])

def test_order_lookup_waits_for_an_order_row_being_written(bot_connect):
    """Wait for another connection's new order row instead of missing it, so a fill isn't saved as a second order"""
    writer, reader = bot_connect(), waiting(bot_connect())
    add_bracket(writer, add_strategy(writer), legs=False)

    with pytest.raises(pyodbc.Error) as caught:
        find_order_row(reader, "alpaca-buy-1", None)

    assert is_lock_timeout(caught.value)

def test_ticker_lookup_waits_for_a_ticker_being_written_instead_of_inserting_it(bot_connect):
    """Wait on the lookup for another connection's new ticker, never trying a second insert of it"""
    writer, reader = bot_connect(), waiting(bot_connect())
    get_or_create_ticker(writer, TICKER, TODAY)
    log = StatementLog(reader)

    with pytest.raises(pyodbc.Error) as caught:
        get_or_create_ticker(log, TICKER, TODAY)

    assert is_lock_timeout(caught.value)
    assert not any(statement.startswith("INSERT INTO tickers") for statement in log.statements)

def test_fill_that_meets_a_lock_is_rolled_back_and_left_for_the_retry(bot_connect):
    """Roll a fill's handling back and alert once when it waits past the lock wait, leaving no half-saved order"""
    writer, filler = bot_connect(), waiting(bot_connect())
    get_or_create_ticker(writer, TICKER, TODAY)

    result = process_update(filler, fill("alpaca-manual-lock", 3, Decimal("5.01"), "exec-lock-1", quantity=3,
                                         ticker=TICKER), NOW, save_raw=False)

    assert result.outcome == "failed"
    assert [channel for channel, _, _ in result.alerts] == ["critical"]
    assert filler.execute("SELECT order_id FROM orders WHERE alpaca_order_id = 'alpaca-manual-lock'").fetchall() == []
