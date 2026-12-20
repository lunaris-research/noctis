"""
orders.py
Read and write the orders table
"""

#Standard Library
import secrets
from datetime import datetime
from decimal import Decimal

#Local Imports
from logger import db_log
from storage.fills import FINAL_STATUSES, update_order_from_broker

REJECT_REASON_LENGTH = 256
STUCK_STATUSES = ("submitting", "unknown")
DONE_STATUSES = FINAL_STATUSES + ("not_sent",)
PROBE_STATUS = "probe"

def _check_one_row(cursor, order_id: int):
    """Raise if an update didn't change exactly one order"""
    if cursor.rowcount != 1:
        raise LookupError(f"Expected to update 1 order with order_id {order_id}, updated {cursor.rowcount}")

def _changed(conn, cursor, order_id: int) -> bool:
    """Return whether an update changed the order; raise LookupError when no order has that order_id"""
    if cursor.rowcount == 1:
        return True
    if conn.cursor().execute("SELECT 1 FROM orders WHERE order_id = ?", (order_id,)).fetchone() is None:
        raise LookupError(f"No order has order_id {order_id}")
    return False

def insert_order(conn, *, client_order_id: str, side: str, quantity: int, order_type: str, time_in_force: str,
                 submitted_at: datetime, status: str, strategy_id: int, ticker_id: int,
                 request_price: Decimal | None = None, signal_id: int | None = None,
                 position_id: int | None = None, parent_order_id: int | None = None,
                 alpaca_order_id: str | None = None, exit_reason: str | None = None) -> int:
    """Save one order and return its order_id

    A buy is saved with status "submitting" before it's sent to Alpaca; bracket legs are saved
    after Alpaca answers, with their Alpaca IDs and parent_order_id. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        client_order_id (str): The bot's own ID for the order (Alpaca's for a bracket leg)
        side (str): "buy" or "sell"
        quantity (int): The number of shares asked for, above 0
        order_type (str): Alpaca's order type, e.g. "market", "stop", "limit"
        time_in_force (str): Alpaca's time in force, e.g. "day", "gtc"
        submitted_at (datetime): When the bot saved the order, in UTC
        status (str): "submitting" for a new order, Alpaca's status for a leg
        strategy_id (int): The strategy that placed it
        ticker_id (int): The ticker's id
        request_price (Decimal | None): The price risk sized with, or a leg's stop / limit price
        signal_id (int | None): The signal that produced it, if any
        position_id (int | None): The position an exit order closes, if known
        parent_order_id (int | None): The buy a bracket leg belongs to
        alpaca_order_id (str | None): Alpaca's ID, if already known
        exit_reason (str | None): Why a sell was placed, e.g. "end_of_day" or "stop_loss"; None on buys

    Returns:
        The new order_id as an int

    Raises:
        pyodbc.IntegrityError if the client_order_id is already saved or a CHECK / foreign key fails
    """
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO orders (client_order_id, alpaca_order_id, side, requested_quantity, order_type, time_in_force, submitted_at, [status], "
        "request_price, strategy_id, ticker_id, signal_id, position_id, parent_order_id, exit_reason) "
        "OUTPUT INSERTED.order_id "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (client_order_id, alpaca_order_id, side, quantity, order_type, time_in_force, submitted_at, status,
         request_price, strategy_id, ticker_id, signal_id, position_id, parent_order_id, exit_reason),
    )
    order_id = cursor.fetchone()[0]
    db_log.debug(f"orders row inserted (the caller commits): {client_order_id} as order_id {order_id} ({status})")
    return order_id

def insert_probe_order(conn, now: datetime, time_in_force: str) -> int | None:
    """Insert a probe order to learn whether an order row can be saved; the caller must roll it back

    The probe is a buy of 1 under the lowest strategy_id and ticker_id, status "probe", borrowed and inserted in one
    statement. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection that's never committed
        now (datetime): The UTC time to save it with
        time_in_force (str): One of TIME_IN_FORCE's values

    Returns:
        The probe's order_id, or None when there's no strategies or tickers row to borrow (nothing inserted)

    Raises:
        pyodbc.Error if the row can't be saved
    """
    row = conn.execute(
        "INSERT INTO orders (client_order_id, side, requested_quantity, order_type, time_in_force, submitted_at, "
        "[status], strategy_id, ticker_id) "
        "OUTPUT INSERTED.order_id "
        "SELECT ?, 'buy', 1, 'market', ?, ?, ?, s.strategy_id, t.ticker_id "
        "FROM (SELECT MIN(strategy_id) AS strategy_id FROM strategies) AS s "
        "CROSS JOIN (SELECT MIN(ticker_id) AS ticker_id FROM tickers) AS t "
        "WHERE s.strategy_id IS NOT NULL AND t.ticker_id IS NOT NULL",
        (f"{PROBE_STATUS}-{secrets.token_hex(8)}", time_in_force, now, PROBE_STATUS)).fetchone()
    return None if row is None else row[0]

def link_to_buy(conn, order_id: int, parent_order_id: int):
    """Link an order saved on its own to the buy it's a leg of, changing nothing else

    Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The leg's row
        parent_order_id (int): The buy's row

    Raises:
        LookupError if no order has that order_id
    """
    cursor = conn.cursor()
    cursor.execute("UPDATE orders SET parent_order_id = ? WHERE order_id = ?", (parent_order_id, order_id))
    _check_one_row(cursor, order_id)
    db_log.debug(f"orders updated: order_id {order_id} linked to its buy {parent_order_id}")

def adopt_leg(conn, order_id: int, *, parent_order_id: int, strategy_id: int, signal_id: int | None,
              position_id: int | None, exit_reason: str | None, request_price: Decimal | None) -> bool:
    """Turn an order saved as manual into the bracket leg it really is

    Only for an order with no position, so none of its fills is booked yet; any other is left alone. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row
        parent_order_id (int): The buy it's a leg of
        strategy_id (int): The buy's strategy
        signal_id (int | None): The signal that produced the buy, if any
        position_id (int | None): The buy's position, None while it has none
        exit_reason (str | None): "stop_loss" or "take_profit"
        request_price (Decimal | None): The leg's stop or limit price

    Returns:
        False if the order got a position meanwhile, so nothing changed
    """
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE orders SET parent_order_id = ?, strategy_id = ?, signal_id = ?, position_id = ?, exit_reason = ?, "
        "request_price = ? WHERE order_id = ? AND position_id IS NULL",
        (parent_order_id, strategy_id, signal_id, position_id, exit_reason, request_price, order_id),
    )
    if cursor.rowcount == 0:
        return False
    db_log.debug(f"orders updated: manual order_id {order_id} is a leg of {parent_order_id}")
    return True

def save_broker_answer(conn, order_id: int, alpaca_order_id: str, status: str, filled_quantity: int,
                       filled_price: Decimal | None):
    """Copy Alpaca's answer to a send onto the order's row, never moving it backwards

    The fill stream may have saved something newer meanwhile, so update_order_from_broker's rules apply. Leaves the
    request columns as they were. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row
        alpaca_order_id (str): Alpaca's ID for the order
        status (str): Alpaca's status, e.g. "accepted", "filled"
        filled_quantity (int): Shares filled so far, as Alpaca reports
        filled_price (Decimal | None): Alpaca's average fill price, None if nothing filled

    Raises:
        LookupError if no order has that order_id
    """
    if update_order_from_broker(conn, order_id, alpaca_order_id, status, filled_quantity, filled_price) != 1:
        raise LookupError(f"No order has order_id {order_id}")

def save_rejection(conn, order_id: int, reject_reason: str) -> bool:
    """Mark an order as rejected and keep Alpaca's reason, unless Alpaca has it after all

    Only an order still "submitting" or already "rejected" changes; Alpaca's own reason replaces one saved before it.
    The reason is cut to the column's 256 characters. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row
        reject_reason (str): Alpaca's error message

    Returns:
        False if the row already shows the order at Alpaca, so nothing changed

    Raises:
        LookupError if no order has that order_id
    """
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE orders SET [status] = 'rejected', reject_reason = ? "
        "WHERE order_id = ? AND [status] IN ('submitting', 'rejected')",
        (reject_reason[:REJECT_REASON_LENGTH], order_id),
    )
    if not _changed(conn, cursor, order_id):
        return False
    db_log.debug(f"orders updated: order_id {order_id} rejected")
    return True

def mark_unknown(conn, order_id: int) -> bool:
    """Mark an order no send got an answer for as "unknown", unless the fill stream saved it meanwhile

    Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row

    Returns:
        False if the row isn't "submitting" any more, so nothing changed

    Raises:
        LookupError if no order has that order_id
    """
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE orders SET [status] = 'unknown' WHERE order_id = ? AND [status] = 'submitting'",
        (order_id,),
    )
    if not _changed(conn, cursor, order_id):
        return False
    db_log.debug(f"orders updated: order_id {order_id} is unknown")
    return True

def mark_not_sent(conn, order_id: int, read_status: str, read_filled: int = 0) -> bool:
    """Mark an order Alpaca has no record of as "not_sent", unless the fill stream changed it since it was read

    One that had filled partly before Alpaca lost it keeps its filled quantity. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row
        read_status (str): Its status when it was read, before Alpaca was asked
        read_filled (int): Its filled quantity when it was read

    Returns:
        False if its status or filled quantity changed meanwhile, so nothing was saved
    """
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE orders SET [status] = 'not_sent' WHERE order_id = ? AND [status] = ? AND filled_quantity = ?",
        (order_id, read_status, read_filled),
    )
    if cursor.rowcount == 0:
        return False
    db_log.debug(f"orders updated: order_id {order_id} is not_sent")
    return True

def save_settled_from(conn, order_id: int, stuck_status: str):
    """Record that settling is replacing an order's stuck status, the only trace that its answer was lost

    Saved only while the order is still at that status, so one the fill stream moved on meanwhile keeps none. Call it
    before the status changes. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        order_id (int): The order's row
        stuck_status (str): The status it was stuck at: "submitting" or "unknown"
    """
    cursor = conn.cursor()
    cursor.execute("UPDATE orders SET settled_from = ? WHERE order_id = ? AND [status] = ? AND settled_from IS NULL",
                   (stuck_status, order_id, stuck_status))
    db_log.debug(f"orders settled_from saved: order_id {order_id} from {stuck_status} ({cursor.rowcount} row)")

def get_stuck_orders(conn, before: datetime) -> list:
    """Return orders still "submitting" or "unknown" that were saved before a time

    Parameters:
        conn (Connection): An open database connection
        before (datetime): Only orders saved before this UTC time, e.g. now minus one minute

    Returns:
        A list of {"order_id", "client_order_id", "status", "strategy_id", "ticker_id", "signal_id"},
        oldest first
    """
    cursor = conn.cursor()
    cursor.execute(
        "SELECT order_id, client_order_id, [status], strategy_id, ticker_id, signal_id FROM orders WHERE [status] IN (?, ?) AND submitted_at < ? ORDER BY submitted_at",
        (*STUCK_STATUSES, before),
    )
    return [{"order_id": row.order_id, "client_order_id": row.client_order_id, "status": row.status,
             "strategy_id": row.strategy_id, "ticker_id": row.ticker_id, "signal_id": row.signal_id}
            for row in cursor.fetchall()]

def get_buys_without_legs(conn) -> list:
    """Return the bot's buys at Alpaca that have no leg rows while they still work or hold shares

    Left out: manual buys, buys still "submitting" or "unknown" (settling saves their legs), buys done with nothing
    bought, and buys whose position is closed.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A list of get_stuck_orders' dicts plus "position_id", "filled_quantity", "submitted_at" and "asset_class"
        ("stock" for every order until options are traded), oldest first
    """
    done = ", ".join("?" * len(DONE_STATUSES))
    rows = conn.cursor().execute(
        "SELECT o.order_id, o.client_order_id, o.[status], o.strategy_id, o.ticker_id, o.signal_id, o.position_id, "
        "o.filled_quantity, o.submitted_at FROM orders o "
        "JOIN strategies s ON s.strategy_id = o.strategy_id LEFT JOIN positions p ON p.position_id = o.position_id "
        "WHERE o.side = 'buy' AND o.parent_order_id IS NULL AND s.strategy <> 'manual' "
        f"AND o.[status] NOT IN ({', '.join('?' * len(STUCK_STATUSES))}) "
        "AND NOT EXISTS (SELECT 1 FROM orders l WHERE l.parent_order_id = o.order_id) "
        f"AND (p.[status] = 'open' OR (p.position_id IS NULL AND (o.[status] NOT IN ({done}) "
        "OR o.filled_quantity > 0))) ORDER BY o.order_id",
        (*STUCK_STATUSES, *DONE_STATUSES),
    ).fetchall()
    return [{"order_id": row.order_id, "client_order_id": row.client_order_id, "status": row.status,
             "strategy_id": row.strategy_id, "ticker_id": row.ticker_id, "signal_id": row.signal_id,
             "position_id": row.position_id, "filled_quantity": row.filled_quantity,
             "submitted_at": row.submitted_at, "asset_class": "stock"} for row in rows]

def get_open_orders(conn) -> list:
    """Return every order that isn't done yet, leaving out bracket legs

    "Not done" = any status but DONE_STATUSES, so "submitting" and "unknown" count (they may be at Alpaca).
    Legs are left out, so they never count as an open sell order.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A list of {"strategy_id", "ticker", "side"}, one per order
    """
    placeholders = ", ".join("?" * len(DONE_STATUSES))
    rows = conn.cursor().execute(
        "SELECT o.strategy_id, t.ticker, o.side FROM orders o JOIN tickers t ON t.ticker_id = o.ticker_id "
        f"WHERE o.parent_order_id IS NULL AND o.[status] NOT IN ({placeholders})",
        DONE_STATUSES,
    ).fetchall()
    return [{"strategy_id": row.strategy_id, "ticker": row.ticker, "side": row.side} for row in rows]

def get_pending_buys(conn) -> list:
    """Return the buy orders not done yet with shares still to fill, for risk's exposure

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A list of {"strategy_id", "ticker", "unfilled", "request_price", "position_id"}; request_price is
        None for an order the bot didn't size (a manual trade)
    """
    placeholders = ", ".join("?" * len(DONE_STATUSES))
    rows = conn.cursor().execute(
        "SELECT o.strategy_id, t.ticker, o.requested_quantity - o.filled_quantity AS unfilled, o.request_price, "
        "o.position_id FROM orders o JOIN tickers t ON t.ticker_id = o.ticker_id "
        f"WHERE o.side = 'buy' AND o.filled_quantity < o.requested_quantity AND o.[status] NOT IN ({placeholders}) "
        "ORDER BY o.order_id",
        DONE_STATUSES,
    ).fetchall()
    return [{"strategy_id": row.strategy_id, "ticker": row.ticker, "unfilled": row.unfilled,
             "request_price": row.request_price, "position_id": row.position_id} for row in rows]
