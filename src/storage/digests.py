"""
digests.py
Read what the hourly digests and daily summaries report
"""

#Standard Library
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple

#Local Imports
from storage.connections import to_db_time

class OrderCount(NamedTuple):
    """How many of one strategy's orders filled (fully or partly) on one side, for one holding type"""
    strategy: str
    holding_type: str
    side: str
    orders: int

class SignalCount(NamedTuple):
    """How many of a ticker's signals one strategy didn't take on one side, by their first skip reason"""
    strategy: str
    holding_type: str
    side: str
    skip_reason: str
    description: str
    ticker: str
    signals: int

def order_counts(conn, start: datetime, end: datetime) -> list:
    """Return the orders with a fill from start up to (not at) end, counted per strategy, holding type and side

    An order counts once however many fills it has; one that fills across a window's edge counts in both windows.

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of OrderCount
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, p.holding_type, t.side, COUNT(DISTINCT t.order_id) AS orders "
        "FROM v_trades_current t "
        "JOIN positions p ON p.position_id = t.position_id "
        "JOIN strategies s ON s.strategy_id = p.strategy_id "
        "WHERE t.filled_at >= ? AND t.filled_at < ? "
        "GROUP BY s.strategy, p.holding_type, t.side",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [OrderCount(row.strategy, row.holding_type, row.side, row.orders) for row in rows]

def signal_counts(conn, start: datetime, end: datetime) -> list:
    """Return the untaken signals from start up to (not at) end, per strategy, holding type, side, ticker and skip reason

    The skip reason is the first one; a shadow strategy's is "shadow".

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of SignalCount
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, g.holding_type, g.side, r.code, r.[description], k.ticker, COUNT(*) AS signals "
        "FROM signals g "
        "JOIN strategies s ON s.strategy_id = g.strategy_id "
        "JOIN skip_reasons r ON r.skip_reason_id = g.primary_skip_reason_id "
        "JOIN tickers k ON k.ticker_id = g.ticker_id "
        "WHERE g.taken = 0 AND g.generated_at >= ? AND g.generated_at < ? "
        "GROUP BY s.strategy, g.holding_type, g.side, r.code, r.[description], k.ticker",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [SignalCount(row.strategy, row.holding_type, row.side, row.code, row.description, row.ticker, row.signals)
            for row in rows]

def open_position_counts(conn) -> dict:
    """Return how many positions are open now per strategy and holding type

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {(strategy, holding_type): open positions}
    """
    rows = conn.cursor().execute(
        "SELECT strategy, holding_type, COUNT(*) AS positions FROM v_open_positions GROUP BY strategy, holding_type"
    ).fetchall()
    return {(row.strategy, row.holding_type): row.positions for row in rows}

class DayResult(NamedTuple):
    """One strategy's positions closed on one New York date, for one holding type (v_strategy_daily_pnl)"""
    strategy: str
    holding_type: str
    closed: int
    wins: int
    realized_pnl: Decimal

class ShadowResult(NamedTuple):
    """One strategy's shadow buys in a window and their simulated outcomes

    A label of 0 is a loss, as in v_signal_labels.
    """
    strategy: str
    holding_type: str
    buys: int
    wins: int
    losses: int
    waiting: int
    off_list: int

class DayEvent(NamedTuple):
    """One bot_events row; occurred_at is naive UTC, process and strategy are None when the row has none"""
    event_type: str
    details: str | None
    process: str | None
    strategy: str | None
    occurred_at: datetime

def day_results(conn, day: date) -> list:
    """Return each strategy's positions closed on one New York date: how many, how many won and the P/L

    Parameters:
        conn (Connection): An open database connection
        day (date): The New York trading date

    Returns:
        A list of DayResult
    """
    rows = conn.cursor().execute(
        "SELECT strategy, holding_type, positions_closed, winning_positions, realized_pnl "
        "FROM v_strategy_daily_pnl WHERE trade_date_et = ?",
        (day,),
    ).fetchall()
    return [DayResult(row.strategy, row.holding_type, row.positions_closed, row.winning_positions, row.realized_pnl)
            for row in rows]

def day_events(conn, start: datetime, end: datetime, event_types: tuple) -> list:
    """Return the bot_events of the given types from start up to (not at) end, oldest first

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware
        event_types (tuple): The event types to return

    Returns:
        A list of DayEvent
    """
    rows = conn.cursor().execute(
        "SELECT e.event_type, e.details, e.process, s.strategy, e.occurred_at FROM bot_events e "
        "LEFT JOIN strategies s ON s.strategy_id = e.strategy_id "
        f"WHERE e.occurred_at >= ? AND e.occurred_at < ? AND e.event_type IN ({', '.join('?' * len(event_types))}) "
        "ORDER BY e.bot_event_id",
        (to_db_time(start), to_db_time(end), *event_types),
    ).fetchall()
    return [DayEvent(row.event_type, row.details, row.process, row.strategy, row.occurred_at) for row in rows]

def data_warning_counts(conn, start: datetime, end: datetime) -> dict:
    """Return the data checks from start up to (not at) end that weren't ok, counted by ticker

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        {ticker: checks}
    """
    rows = conn.cursor().execute(
        "SELECT k.ticker, COUNT(*) AS checks FROM data_health d JOIN tickers k ON k.ticker_id = d.ticker_id "
        "WHERE d.[status] <> 'ok' AND d.checked_at >= ? AND d.checked_at < ? GROUP BY k.ticker",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return {row.ticker: row.checks for row in rows}

def shadow_results(conn, start: datetime, end: datetime) -> list:
    """Return the shadow buys from start up to (not at) end and their outcomes, per strategy and holding type

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of ShadowResult
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, g.holding_type, COUNT(*) AS buys, "
        "  SUM(CASE WHEN g.label_pnl > 0 THEN 1 ELSE 0 END) AS wins, "
        "  SUM(CASE WHEN g.label_pnl <= 0 THEN 1 ELSE 0 END) AS losses, "
        "  SUM(CASE WHEN g.label_pnl IS NULL AND g.label_status IS NULL THEN 1 ELSE 0 END) AS waiting, "
        "  SUM(CASE WHEN g.label_status IS NOT NULL THEN 1 ELSE 0 END) AS off_list "
        "FROM signals g "
        "JOIN strategies s ON s.strategy_id = g.strategy_id "
        "JOIN skip_reasons r ON r.skip_reason_id = g.primary_skip_reason_id "
        "WHERE g.side = 'buy' AND r.code = 'shadow' AND g.generated_at >= ? AND g.generated_at < ? "
        "GROUP BY s.strategy, g.holding_type",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [ShadowResult(row.strategy, row.holding_type, row.buys, row.wins, row.losses, row.waiting, row.off_list)
            for row in rows]
