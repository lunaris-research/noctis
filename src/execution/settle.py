"""
settle.py
Make the saved orders match Alpaca after a failed save: settle orders left without an answer, repair missing legs
"""

#Standard Library
from datetime import datetime, timedelta, timezone

#Third Party Libraries
import pyodbc

#Local Imports
from config.constants import BRACKET_ASSET_CLASSES, STUCK_ORDER_SECONDS
from execution.broker import AnswerUnreadable, BrokerUnavailable, LookupRefused
from execution.legs import LEG_NAMES, order_name, save_legs
from logger import ChangeLog, trades_log
from notifications import send
from storage.connections import is_connection_error, rollback_quietly, to_db_time
from storage.exits import get_open_position, get_unfinished_cancels
from storage.fills import FINAL_STATUSES, get_order_position, update_order_from_broker
from storage.orders import DONE_STATUSES, get_buys_without_legs, get_stuck_orders, mark_not_sent, save_settled_from

class SettleWatch:
    """What settling remembers between passes, so each problem is alerted once (lost on a restart: alerted again)"""

    def __init__(self):
        self.failing = ChangeLog(trades_log)
        """client_order_ids of the orders whose settling fails on the database or a bug"""
        self.no_legs = ChangeLog(trades_log)
        """client_order_ids of the buys Alpaca itself shows without a stop and target"""
        self.stalled = set()
        """client_order_ids of the orders Alpaca didn't answer about, asked last so they can't stop the others"""

def _alert(message: str):
    """Send one critical alert"""
    send("critical", message)

def _alert_all(found: list):
    """Log the detail of each (message, detail) and send its message as a critical alert"""
    for message, detail in found:
        trades_log.warning(detail)
        _alert(message)

def _utc_now() -> datetime:
    """Return the current UTC time without a time zone, as the database stores it"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

def orders_blocking_buys(conn) -> list:
    """Return the orders whose record may not match Alpaca

    That's one still "submitting", a buy with its legs missing, or one a started close cancels that isn't final yet.
    Read right after settling, when no order is being sent. An "unknown" order isn't one: it's saved as what it is,
    and counts as a working order until it settles.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        Their client_order_ids; empty when buys may go out
    """
    unanswered = [row for row in get_stuck_orders(conn, before=datetime.max) if row["status"] == "submitting"]
    return [row["client_order_id"] for row in unanswered + _missing_legs(conn)] + get_unfinished_cancels(conn)

def unsettled_orders(conn, now: datetime, stuck_seconds: int = STUCK_ORDER_SECONDS,
                     watch: SettleWatch | None = None) -> list:
    """Return the orders settling left unfinished: stuck at "submitting" or "unknown", or a buy with legs to save

    A buy Alpaca itself shows without legs isn't one: there's nothing left to save.

    Parameters:
        conn (Connection): An open database connection
        now (datetime): The UTC time now
        stuck_seconds (int): How old a row must be before it counts as stuck
        watch (SettleWatch | None): The one settling was given, which knows the buys without legs at Alpaca

    Returns:
        Their client_order_ids, the stuck ones first
    """
    stuck = get_stuck_orders(conn, before=now - timedelta(seconds=stuck_seconds))
    confirmed = set() if watch is None else watch.no_legs.failing
    return [row["client_order_id"] for row in stuck + _missing_legs(conn) if row["client_order_id"] not in confirmed]

def settle_stuck_orders(conn, broker, now: datetime | None = None, stuck_seconds: int = STUCK_ORDER_SECONDS,
                        watch: SettleWatch | None = None) -> list:
    """Look up orders left at "submitting" or "unknown" and copy Alpaca's version onto them, then save missing legs

    An order Alpaca has gets its ID, status and legs saved; one Alpaca never got becomes "not_sent". Either way
    settled_from keeps the status it was stuck at. A buy that works
    or holds shares but has no leg rows gets them from Alpaca, linked to its position; when Alpaca has none either,
    that's alerted once and nothing is sold. Legs saved with the stop already ended while the buy holds shares are
    alerted too. If Alpaca doesn't answer, the pass stops there: the rest wait for the next pass, which asks about that
    order last, and it sends no recovery alert. An order whose lookup Alpaca refuses or answers unreadably, or that
    fails on the database or a bug, is rolled back and alerted, and the others still settle. Settling an "unknown" order
    sends one alert, closing the alert place_order sent.

    Parameters:
        conn (Connection): An open database connection; this function commits after each order
        broker (AlpacaBroker): The broker to look orders up with
        now (datetime | None): The UTC time now, with or without its time zone; the clock if None
        stuck_seconds (int): How old a row must be before it counts as stuck
        watch (SettleWatch | None): What earlier passes alerted; None alerts every failure of this pass

    Returns:
        A list of (order_id, new status) for every stuck order settled (repaired legs aren't listed)

    Raises:
        pyodbc.Error if the connection is lost or the orders can't be read
    """
    now = now or _utc_now()
    if now.tzinfo is not None:
        now = to_db_time(now)
    watch = SettleWatch() if watch is None else watch
    settled, left, worked, without, last = [], set(), set(), set(), []
    stuck_before = now - timedelta(seconds=stuck_seconds)

    def settle(row):
        new_status = _attempt(conn, row, watch, lambda: _settle(conn, broker, row, now))
        if new_status is None:
            left.add(row["client_order_id"])
        else:
            settled.append((row["order_id"], new_status))
            worked.add(row["client_order_id"])

    def repair(row):
        legs = _attempt(conn, row, watch, lambda: _repair_legs(conn, broker, row, now, stuck_before, watch))
        if legs is None:
            left.add(row["client_order_id"])
        else:
            worked.add(row["client_order_id"])
        if not legs:
            without.add(row["client_order_id"])

    try:
        for row in get_stuck_orders(conn, before=stuck_before):
            _now_or_last(row, settle, watch, last)
        for row in _missing_legs(conn):
            _now_or_last(row, repair, watch, last)
        for row, handle in last:
            handle(row)
    except BrokerUnavailable:
        return settled
    watch.stalled.clear()
    for client_order_id in sorted(watch.failing.failing - left):
        short, ended = (("The bot can check this order again", "can be settled again") if client_order_id in worked
                        else ("This order needs no more checks", "no longer needs settling"))
        watch.failing.recovered(client_order_id, f"{short}: {order_name(client_order_id)}.", _alert,
                                detail=f"Order {client_order_id} {ended}.")
    for client_order_id in sorted(watch.no_legs.failing - without):
        watch.no_legs.recovered(client_order_id, f"No stop or target is missing any more: "
                                f"{order_name(client_order_id)}.", _alert,
                                detail=f"Buy {client_order_id} no longer misses its stop and target: they're saved, or "
                                       "it holds nothing any more.")
    return settled

def _now_or_last(row: dict, handle, watch: SettleWatch, last: list):
    """Handle one order now, or keep it for the end of the pass if Alpaca didn't answer about it last time"""
    if row["client_order_id"] in watch.stalled:
        last.append((row, handle))
    else:
        handle(row)

def _missing_legs(conn) -> list:
    """Return the buys whose stop and target rows are missing, of the asset classes bought with brackets"""
    return [row for row in get_buys_without_legs(conn) if row["asset_class"] in BRACKET_ASSET_CLASSES]

def _attempt(conn, row: dict, watch: SettleWatch, action):
    """Run one order's action and return its result; None, rolled back and alerted once, if it fails; raise outages"""
    client_order_id = row["client_order_id"]
    watch.stalled.discard(client_order_id)
    try:
        return action()
    except Exception as error:
        outage = isinstance(error, BrokerUnavailable) and not isinstance(error, (LookupRefused, AnswerUnreadable))
        if outage:
            watch.stalled.add(client_order_id)
            trades_log.warning(f"Settling stopped until the next pass, which asks about {client_order_id} "
                               f"({row['status']}) last: {error}")
        if outage or (isinstance(error, pyodbc.Error) and is_connection_error(error)):
            raise
        rollback_quietly(conn, f"settling {client_order_id}")
        message = f"Couldn't check an order: {order_name(client_order_id)}. The bot retries every minute."
        detail = (f"Order {client_order_id} couldn't be settled: {type(error).__name__}: {error}. The other orders "
                  "still settle; the bot tries it again every cycle.")
        if watch.failing.failed(client_order_id, message, _alert, detail=detail):
            trades_log.error(f"Settling {client_order_id} failed", exc_info=error)
        return None

def _ended_stop(conn, found, order_id: int) -> list:
    """Return the (alert, detail) of a buy that holds shares while every stop Alpaca shows for it ended, if it's one"""
    sold = sum(leg.filled_quantity for leg in found.legs)
    stop_works = any(leg.order_type == "stop" and leg.status not in FINAL_STATUSES for leg in found.legs)
    if not found.legs or stop_works or sold >= found.filled_quantity:
        return []
    position_id = get_order_position(conn, order_id)
    if position_id is not None and get_open_position(conn, position_id) is None:
        return []
    legs = ", ".join(f"{LEG_NAMES.get(leg.order_type, leg.order_type)} {leg.status}" for leg in found.legs)
    short = (f"{order_name(found.client_order_id)} holds shares with no working stop at Alpaca. Check "
             "Alpaca.")
    return [(short, f"Buy {found.client_order_id} still holds shares with no working stop at Alpaca ({legs}): its legs "
            "were only saved now. The bot sells nothing because of it and buys go on; strategy sells and the "
            "end-of-day close still run.")]

def _settle(conn, broker, row: dict, now: datetime) -> str | None:
    """Copy Alpaca's version onto one stuck order, commit, and return its new status; None if it changed meanwhile"""
    client_order_id, order_id = row["client_order_id"], row["order_id"]
    booked = []
    found = broker.find_order(client_order_id)
    save_settled_from(conn, order_id, row["status"])
    if found is None:
        new_status = "not_sent"
        if not mark_not_sent(conn, order_id, row["status"]):
            conn.commit()
            trades_log.info(f"{client_order_id} changed while Alpaca was asked about it; the next pass reads it again")
            return None
    else:
        new_status = found.status
        update_order_from_broker(conn, order_id, found.alpaca_order_id, found.status, found.filled_quantity,
                                 found.filled_price)
        booked = save_legs(conn, found, order_id, row["strategy_id"], row["ticker_id"], row["signal_id"], now)
        booked += _ended_stop(conn, found, order_id)
    conn.commit()

    _alert_all(booked)
    trades_log.info(f"Settled {client_order_id}: {row['status']} → {new_status}")
    if row["status"] == "unknown":
        _alert(f"Alpaca answered about {order_name(client_order_id)}: {new_status.replace('_', ' ')}.")
    return new_status

def _repair_legs(conn, broker, row: dict, now: datetime, stuck_before: datetime, watch: SettleWatch) -> int | None:
    """Save a buy's missing legs, commit, and return how many Alpaca has (none: alert once); None to ask again"""
    client_order_id, order_id = row["client_order_id"], row["order_id"]
    found = broker.find_order(client_order_id)
    booked = []
    if found is None and row["position_id"] is None and row["filled_quantity"] == 0:
        marked = row["submitted_at"] < stuck_before and mark_not_sent(conn, order_id, row["status"])
        conn.commit()
        if not marked:
            trades_log.info(f"Alpaca doesn't show {client_order_id}, but it's new or just changed; asking again next "
                            "pass")
            return None
        trades_log.warning(f"Alpaca has no order {client_order_id}, which was {row['status']} with nothing bought; "
                           "saved as not_sent")
        _alert(f"Alpaca has no record of an order: {order_name(client_order_id)}. It no longer stops buys. Check "
               "Alpaca if you didn't reset the account.")
        return 0
    if found is not None:
        update_order_from_broker(conn, order_id, found.alpaca_order_id, found.status, found.filled_quantity,
                                 found.filled_price)
        booked = save_legs(conn, found, order_id, row["strategy_id"], row["ticker_id"], row["signal_id"], now)
        booked += _ended_stop(conn, found, order_id)
        conn.commit()
    _alert_all(booked)
    if found is not None and found.legs:
        trades_log.info(f"Saved the {len(found.legs)} missing legs of {client_order_id}")
        return len(found.legs)
    if found is None or found.status not in DONE_STATUSES or found.filled_quantity > 0:
        watch.no_legs.failed(client_order_id, f"{order_name(client_order_id)} has no stop or target at Alpaca. Buying "
                             "stopped until it does or it closes; sells still work. Check Alpaca.", _alert,
                             detail=f"Alpaca shows no stop or target for buy {client_order_id}, so its position isn't "
                                    "protected there. Buys are blocked until they appear or the position closes; the "
                                    "bot sells nothing because of it. Strategy sells and the end-of-day close still "
                                    "run.")
    return 0
