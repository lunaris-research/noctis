"""
exits.py
Read what closing a position needs (open positions, their orders, open buys), check its rows aren't held and save
that a close started
"""

#Standard Library
from datetime import datetime

#Local Imports
from logger import db_log
from storage.orders import DONE_STATUSES

POSITION_COLUMNS = ("v.position_id, v.strategy_id, v.strategy, v.ticker_id, v.ticker, v.holding_type, v.opened_at, "
                    "v.avg_entry_price, v.shares_held")

def _rows(cursor) -> list:
    """Return every fetched row as a dict of its columns"""
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]

def get_positions_by_holding_type(conn, holding_types: list) -> list:
    """Return the open positions of these holding types, oldest first

    Parameters:
        conn (Connection): An open database connection
        holding_types (list): e.g. ["day"]; empty returns nothing

    Returns:
        A list of {"position_id", "strategy_id", "strategy", "ticker_id", "ticker", "holding_type", "opened_at",
        "avg_entry_price", "shares_held"}; opened_at is naive UTC, shares_held is the database's count
    """
    if not holding_types:
        return []
    placeholders = ", ".join("?" * len(holding_types))
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT {POSITION_COLUMNS} FROM v_open_positions v WHERE v.holding_type IN ({placeholders}) "
        "ORDER BY v.opened_at, v.position_id",
        tuple(holding_types),
    )
    return _rows(cursor)

def get_open_position(conn, position_id: int) -> dict | None:
    """Return one open position, or None if it's closed or doesn't exist

    Parameters:
        conn (Connection): An open database connection
        position_id (int): The position's row

    Returns:
        The same dict as get_positions_by_holding_type, or None
    """
    cursor = conn.cursor()
    cursor.execute(f"SELECT {POSITION_COLUMNS} FROM v_open_positions v WHERE v.position_id = ?", (position_id,))
    rows = _rows(cursor)
    return rows[0] if rows else None

CLOSE_SELL = "o.side = 'sell' AND o.parent_order_id IS NULL AND o.exit_reason <> 'manual'"
"""SQL for is_close_sell, on an orders row named o"""

def is_close_sell(order: dict) -> bool:
    """Check whether an order is a sell the bot sent to close a position: not a bracket leg, not manual

    Parameters:
        order (dict): An orders row with side, parent_order_id and exit_reason

    Returns:
        True for the bot's own close sell, as CLOSE_SELL finds it in SQL
    """
    return order["side"] == "sell" and order["parent_order_id"] is None and order["exit_reason"] not in (None, "manual")

def get_closing_positions(conn) -> list:
    """Return the open positions the bot has started to close, so a restart finds each close again

    "Started" = its start was saved (save_close_start), or the position has a close sell (is_close_sell: a close
    whose start couldn't be saved).

    Parameters:
        conn (Connection): An open database connection

    Returns:
        The same dicts as get_positions_by_holding_type plus "closing_started_at", "closing_reason" and
        "closing_signal_id" (the saved start, all None without one), and "last_exit_reason" and "last_signal_id" (the
        latest sell order's, None without one), oldest position first
    """
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT {POSITION_COLUMNS}, p.closing_started_at, p.closing_reason, p.closing_signal_id, "
        "s.exit_reason AS last_exit_reason, s.signal_id AS last_signal_id "
        "FROM v_open_positions v JOIN positions p ON p.position_id = v.position_id "
        "OUTER APPLY (SELECT TOP 1 o.exit_reason, o.signal_id FROM orders o WHERE o.position_id = v.position_id "
        f"AND {CLOSE_SELL} ORDER BY o.order_id DESC) s "
        "WHERE p.closing_started_at IS NOT NULL OR s.exit_reason IS NOT NULL "
        "ORDER BY v.opened_at, v.position_id",
    )
    return _rows(cursor)

def check_close_rows(conn, *, position_id: int, strategy_id: int, ticker_id: int, order_ids: list):
    """Read the rows a close's sell writes or refers to with a locking read, before anything is cancelled

    A row another connection holds longer than the lock wait fails it with a lock timeout. Holds nothing afterwards:
    each lock ends with the statement. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection with the lock wait
        position_id (int): The position being closed
        strategy_id (int): Its strategy
        ticker_id (int): Its ticker
        order_ids (list): The order_ids of the orders still working on it, cancelled next

    Raises:
        pyodbc.Error (lock timeout, 1222) if one of the rows is held longer than the lock wait
    """
    statement = ("SELECT 1 FROM positions WITH (READCOMMITTEDLOCK) WHERE position_id = ? "
                 "UNION ALL SELECT 1 FROM strategies WITH (READCOMMITTEDLOCK) WHERE strategy_id = ? "
                 "UNION ALL SELECT 1 FROM tickers WITH (READCOMMITTEDLOCK) WHERE ticker_id = ?")
    if order_ids:
        statement += (" UNION ALL SELECT 1 FROM orders WITH (READCOMMITTEDLOCK) "
                      f"WHERE order_id IN ({', '.join('?' * len(order_ids))})")
    conn.cursor().execute(statement, (position_id, strategy_id, ticker_id, *order_ids)).fetchall()

def save_close_start(conn, position_id: int, started_at: datetime, exit_reason: str, signal_id: int | None) -> bool:
    """Save that the bot starts closing a position, so a restart finds the close again

    A start already saved keeps its time and reason, and takes a newer signal. A position closed meanwhile is left
    alone. Nothing clears a start: it ends when the position closes. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        position_id (int): The position's row
        started_at (datetime): When the close started, naive UTC
        exit_reason (str): Why, e.g. "signal" or "end_of_day"
        signal_id (int | None): The signal that asked for it; None for exits

    Returns:
        False if the position isn't open any more, so nothing changed
    """
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE positions SET closing_started_at = COALESCE(closing_started_at, ?), "
        "closing_reason = COALESCE(closing_reason, ?), closing_signal_id = COALESCE(?, closing_signal_id) "
        "WHERE position_id = ? AND [status] = 'open'",
        (started_at, exit_reason, signal_id, position_id),
    )
    if cursor.rowcount == 0:
        return False
    db_log.debug(f"positions updated (the caller commits): close of {position_id} started ({exit_reason})")
    return True

def get_unfinished_cancels(conn) -> list:
    """Return the orders a started close cancels (its buys and their legs) that aren't final in the database yet

    The close's own sell isn't one, nor is a leg of another position's buy.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        Their client_order_ids, oldest first; a closed position has none
    """
    done = ", ".join("?" * len(DONE_STATUSES))
    rows = conn.cursor().execute(
        "SELECT o.client_order_id FROM orders o LEFT JOIN orders b ON b.order_id = o.parent_order_id "
        "JOIN positions p ON p.position_id = CASE WHEN o.parent_order_id IS NULL THEN o.position_id "
        "ELSE b.position_id END "
        "WHERE p.[status] = 'open' AND p.closing_started_at IS NOT NULL "
        "AND (o.side = 'buy' OR o.parent_order_id IS NOT NULL) "
        f"AND o.[status] NOT IN ({done}) ORDER BY o.order_id",
        DONE_STATUSES,
    ).fetchall()
    return [row.client_order_id for row in rows]

def get_position_orders(conn, position_id: int) -> list:
    """Return every order linked to a position: its buy, its bracket legs and any sells

    Parameters:
        conn (Connection): An open database connection
        position_id (int): The position's row

    Returns:
        A list of {"order_id", "client_order_id", "alpaca_order_id", "side", "order_type", "status",
        "requested_quantity", "filled_quantity", "parent_order_id", "exit_reason"}, oldest first
    """
    cursor = conn.cursor()
    cursor.execute(
        "SELECT order_id, client_order_id, alpaca_order_id, side, order_type, [status] AS status, requested_quantity, "
        "filled_quantity, parent_order_id, exit_reason FROM orders WHERE position_id = ? ORDER BY order_id",
        (position_id,),
    )
    return _rows(cursor)

def get_legs_booked_elsewhere(conn, position_id: int) -> list:
    """Return the legs of a position's buys whose fills are booked to another position

    That's a leg whose fill was saved as a manual sell before the leg had a row (execution.legs.save_legs).

    Parameters:
        conn (Connection): An open database connection
        position_id (int): The position whose buys they belong to

    Returns:
        A list of {"order_id", "client_order_id", "alpaca_order_id", "status", "filled_quantity", "position_id"
        (the other position), "booked" (the leg's shares in trades), "held_there" (the other position's shares by its
        trades, below 0 if it's oversold)}, oldest first
    """
    cursor = conn.cursor()
    cursor.execute(
        "SELECT l.order_id, l.client_order_id, l.alpaca_order_id, l.[status] AS status, l.filled_quantity, "
        "l.position_id, "
        "(SELECT COALESCE(SUM(t.quantity), 0) FROM v_trades_current t WHERE t.order_id = l.order_id) AS booked, "
        "(SELECT COALESCE(SUM(CASE WHEN t.side = 'sell' THEN -t.quantity ELSE t.quantity END), 0) "
        "FROM v_trades_current t WHERE t.position_id = l.position_id) AS held_there "
        "FROM orders l JOIN orders b ON b.order_id = l.parent_order_id "
        "WHERE b.position_id = ? AND l.position_id <> b.position_id ORDER BY l.order_id",
        (position_id,),
    )
    return _rows(cursor)

def get_open_buys(conn, holding_types: list) -> list:
    """Return the buy orders not done yet whose holding type is one of these, e.g. ["day"]

    The holding type is the signal's, or the strategy's default for a buy without a signal, so a manual buy
    (the manual strategy is swing) is never included.

    Parameters:
        conn (Connection): An open database connection
        holding_types (list): Holding types to include; empty returns nothing

    Returns:
        A list of {"order_id", "client_order_id", "alpaca_order_id", "status", "ticker", "strategy"}, oldest first
    """
    if not holding_types:
        return []
    done = ", ".join("?" * len(DONE_STATUSES))
    wanted = ", ".join("?" * len(holding_types))
    cursor = conn.cursor()
    cursor.execute(
        "SELECT o.order_id, o.client_order_id, o.alpaca_order_id, o.[status] AS status, t.ticker, s.strategy "
        "FROM orders o JOIN tickers t ON t.ticker_id = o.ticker_id JOIN strategies s ON s.strategy_id = o.strategy_id "
        "LEFT JOIN signals sg ON sg.signal_id = o.signal_id "
        f"WHERE o.side = 'buy' AND o.parent_order_id IS NULL AND o.[status] NOT IN ({done}) "
        f"AND COALESCE(sg.holding_type, s.default_holding_type) IN ({wanted}) ORDER BY o.order_id",
        (*DONE_STATUSES, *holding_types),
    )
    return _rows(cursor)
