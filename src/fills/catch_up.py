"""
catch_up.py
Find what the stream missed (fills and order status changes) and retry fills whose handling didn't finish
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import CATCH_UP_HOLD_HOURS, CATCH_UP_MARGIN_SECONDS, UNKNOWN_ORDER_WAIT_SECONDS
from data import NEW_YORK
from execution.broker import AnswerUnreadable
from fills.events import UNREADABLE_ERRORS, activity_time, from_activity, from_broker_order, from_saved
from fills.handler import process_update
from logger import ChangeLog, trades_log
from storage.fills import (fill_seen, get_catch_up_time, get_last_event_time, get_open_orders, get_unhandled_fills,
                           trade_exists)

@dataclass
class CatchUpResult:
    """What one catch-up found: new fills, status changes, retried fills and fills kept raw only

    complete_to is the time up to which every fill was read.
    """
    fills: int = 0
    status_changes: int = 0
    retried: int = 0
    untracked: int = 0
    complete_to: datetime | None = None

    @property
    def found_anything(self) -> bool:
        """Check whether the catch-up found or retried anything

        Returns:
            True when any fill, status change, retry or raw-only fill was found
        """
        return bool(self.fills or self.status_changes or self.retried or self.untracked)

    @property
    def summary(self) -> str:
        """Describe the counts, for the log and the fill_catch_up bot_events row

        Returns:
            One line of the four counts, e.g. "1 missed fills, 2 status changes, 0 fills retried, 0 fills kept raw only"
        """
        return (f"{self.fills} missed fills, {self.status_changes} status changes, {self.retried} fills retried, "
                f"{self.untracked} fills kept raw only")

def catch_up_start(conn, now: datetime, margin_seconds: int = CATCH_UP_MARGIN_SECONDS) -> datetime:
    """Return the time the catch-up asks Alpaca for fills from

    The time the catch-ups have found every fill up to, or the newest saved event's when that's older, minus a safety
    margin: a fill missed since then is found even when the stream saved newer events, and one Alpaca lists late is
    found in a quiet hour. Never later than now, so a clock that ran ahead hides nothing. The start of today (New York)
    when nothing is saved.

    Parameters:
        conn (Connection): An open database connection
        now (datetime): The UTC time now, naive
        margin_seconds (int): How far before that time to start

    Returns:
        A naive UTC datetime
    """
    known = [moment for moment in (get_catch_up_time(conn), get_last_event_time(conn)) if moment is not None]
    if known:
        return min(*known, now) - timedelta(seconds=margin_seconds)
    today = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(NEW_YORK)).date()
    return datetime.combine(today, time(0), ZoneInfo(NEW_YORK)).astimezone(timezone.utc).replace(tzinfo=None)

def retry_unhandled(conn, now: datetime, wait_seconds: int = UNKNOWN_ORDER_WAIT_SECONDS) -> list:
    """Handle again every saved fill that has no trades row yet

    A saved message that can't be read (alerted when it arrived) is skipped; the end-of-day audit records its fill
    from Alpaca's activities.

    Parameters:
        conn (Connection): An open database connection; commits after each fill
        now (datetime): The UTC time now, naive
        wait_seconds (int): How long a fill may wait for its order row

    Returns:
        The HandleResult of each retried fill
    """
    results = []
    for row in get_unhandled_fills(conn):
        try:
            update = from_saved(row["event_type"], row["raw_json"])
        except UNREADABLE_ERRORS as error:
            trades_log.warning(f"Skipped unreadable saved fill {row['broker_event_id']}: {type(error).__name__}: "
                               f"{error}")
            continue
        results.append(process_update(conn, update, now, save_raw=False, wait_seconds=wait_seconds))
    return results

def _activity_order(activity) -> str:
    """Sort key: the activity's transaction time as Alpaca wrote it; one that can't be read sorts first"""
    return str(activity.get("transaction_time") or "") if isinstance(activity, dict) else ""

def _complete_to(skipped: list, start: datetime, now: datetime) -> datetime:
    """Return up to when every fill was read: the oldest skipped one's time, at most CATCH_UP_HOLD_HOURS back"""
    oldest = min([now, *(activity_time(activity) or start + timedelta(seconds=CATCH_UP_MARGIN_SECONDS)
                         for activity in skipped)])
    return max(oldest, now - timedelta(hours=CATCH_UP_HOLD_HOURS))

def _activity_key(activity) -> tuple:
    """Return what an unreadable activity is remembered by: its ID, or the activity itself without one"""
    activity_id = activity.get("id") if isinstance(activity, dict) else None
    return "fill", str(activity_id or activity)[:200]

def catch_up(conn, broker, now: datetime, wait_seconds: int = UNKNOWN_ORDER_WAIT_SECONDS, *, watch: ChangeLog, alert,
             send) -> CatchUpResult:
    """Record what the stream missed, then retry unfinished fills

    Every FILL activity since catch_up_start not saved yet, and every changed status or filled quantity of an order
    not in a final status, is saved raw ("catch_up_fill", "catch_up_status") and handled like a stream message. Then
    saved fills with no trades row yet are handled again. A fill or an order that can't be read is skipped, alerted once
    and once when that ends. A skipped fill holds complete_to back, so the next catch-ups ask for it again for
    CATCH_UP_HOLD_HOURS; by then the end-of-day audit has saved it as a failure.

    Parameters:
        conn (Connection): An open database connection; commits as it goes
        broker (AlpacaBroker): The broker to ask
        now (datetime): The UTC time now, naive
        wait_seconds (int): How long a fill may wait for its order row
        watch (ChangeLog): What earlier catch-ups couldn't read
        alert (callable): Sends a critical message at once when something can't be read, or can be again
        send (callable): Sends each Alert of what a handled update found, as soon as it's recorded, so nothing found
            is lost if a later step raises

    Returns:
        The CatchUpResult with counts and complete_to

    Raises:
        BrokerUnavailable if Alpaca can't be asked (the next catch-up tries again); AnswerUnreadable (one) if its list
        of fills can't be read
    """
    result = CatchUpResult()
    skipped, unreadable = [], set()
    start = catch_up_start(conn, now)
    activities = broker.get_fill_activities(start)
    for activity in sorted(activities, key=_activity_order):
        try:
            update = from_activity(activity)
        except UNREADABLE_ERRORS as error:
            key = _activity_key(activity)
            skipped.append(activity)
            unreadable.add(key)
            if key not in watch:
                trades_log.warning(f"Catch-up skipped an activity it can't read: {activity!r}")
            watch.failed(key, "Couldn't read a fill from Alpaca, so it isn't recorded. Check it by hand.", alert,
                         detail=f"The catch-up can't read a fill from Alpaca ({key[1]}; {type(error).__name__}: "
                                f"{error}); every catch-up tries it again for a day")
            continue
        if fill_seen(conn, update.execution_id) or trade_exists(conn, update.execution_id):
            continue
        handled = process_update(conn, update, now, wait_seconds=wait_seconds)
        if handled.outcome == "untracked":
            result.untracked += 1
        else:
            result.fills += 1
        for found in handled.alerts:
            send(found)

    for row in get_open_orders(conn):
        try:
            found = broker.get_order(row["alpaca_order_id"])
        except (AnswerUnreadable, *UNREADABLE_ERRORS) as error:
            unreadable.add(("order", row["alpaca_order_id"]))
            watch.failed(("order", row["alpaca_order_id"]), f"Couldn't read an order for {row['ticker']} from Alpaca. "
                         "Check it by hand.", alert,
                         detail=f"The catch-up can't read order {row['alpaca_order_id']} ({row['ticker']}) from Alpaca "
                                f"({type(error).__name__}: {error}); its status isn't checked until it can")
            continue
        if found is None or (found.status, found.filled_quantity) == (row["status"], row["filled_quantity"]):
            continue
        handled = process_update(conn, from_broker_order(found, row["ticker"], now), now, wait_seconds=wait_seconds)
        result.status_changes += 1
        for found in handled.alerts:
            send(found)

    for handled in retry_unhandled(conn, now, wait_seconds):
        if handled.outcome not in ("waiting", "untracked"):
            result.retried += 1
        for found in handled.alerts:
            send(found)

    for kind, name in sorted(watch.failing - unreadable):
        ended = ("it was read, or the end-of-day audit has it" if kind == "fill" else "it was read, or it's done")
        watch.recovered((kind, name), f"The {kind} the bot couldn't read is cleared: {ended}.", alert,
                        detail=f"The catch-up no longer has trouble reading {kind} {name}: {ended}.")
    result.complete_to = _complete_to(skipped, start, now)
    if result.found_anything:
        trades_log.info(f"Catch-up: {result.summary}")
    return result
