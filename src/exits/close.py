"""
close.py
Close one position: cancel what's still working on it, work out its real shares from Alpaca, then sell them
"""

#Standard Library
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

#Local Imports
from config.constants import CANCEL_WAIT_SECONDS, CLOSING_ALERT_MINUTES
from execution.broker import BrokerUnavailable, OrderRejected
from execution.legs import order_name
from execution.orders import OrderRequest, OrderResult, place_order, saving_the_answer
from exits.shares import ShareBook
from exits.watch import ExitWatch
from logger import trades_log
from notifications import send
from storage.connections import is_lock_timeout, is_lost_connection, rollback_quietly
from storage.exits import (check_close_rows, get_legs_booked_elsewhere, get_position_orders, is_close_sell,
                           save_close_start)
from storage.fills import FINAL_STATUSES, update_order_from_broker
from storage.orders import DONE_STATUSES, mark_not_sent

@dataclass(frozen=True)
class ExitResult:
    """What one try at closing a position did

    status: "sent" (the sell is at Alpaca), "rejected" / "unknown" (place_order's), "nothing_to_sell" (its legs
    already sold everything), "order_pending" (a sell is still out, or one of its orders has no answer yet),
    "cancel_pending" (a leg didn't finish cancelling in time), "broker_unavailable" (no answer, or no share count:
    nothing touched), "spent" (another close of the ticker failed partway this cycle: nothing touched, left for
    the next sweep) or "short" (Alpaca shows fewer than 0 shares; nothing sold). The sweep adds "database_down"
    and "error" (the close failed on the database, or hit a bug).
    """
    position_id: int
    status: str
    quantity: int = 0
    order: OrderResult | None = None
    detail: str = ""

def remaining_shares(orders: list, answers: dict) -> int:
    """Return how many shares a position still holds by its own orders: filled buys minus filled sells

    Alpaca's answer counts for every order in answers, the saved filled_quantity for the rest, so a leg fill the
    fill stream hasn't saved yet can't make one strategy sell another strategy's shares.

    Parameters:
        orders (list): The position's orders from get_position_orders
        answers (dict): {alpaca_order_id: BrokerOrder} just read from Alpaca

    Returns:
        The shares left as an int (0 or below means nothing to sell)
    """
    total = 0
    for order in orders:
        answer = answers.get(order["alpaca_order_id"])
        filled = answer.filled_quantity if answer is not None else order["filled_quantity"]
        total += filled if order["side"] == "buy" else -filled
    return total

def oversold_elsewhere(legs: list, answers: dict) -> int:
    """Return how many of a position's shares its legs sold while booked to another position

    Such a leg sells the other position's shares first, as its trades say; only what it sold beyond them came out of
    this position's.

    Parameters:
        legs (list): The legs from get_legs_booked_elsewhere
        answers (dict): {alpaca_order_id: BrokerOrder} just read from Alpaca

    Returns:
        The shares to subtract as an int, 0 or more
    """
    sold, unbooked, held = {}, {}, {}
    for leg in legs:
        answer, there = answers.get(leg["alpaca_order_id"]), leg["position_id"]
        filled = max(leg["filled_quantity"], answer.filled_quantity if answer is not None else 0)
        sold[there] = sold.get(there, 0) + filled
        unbooked[there] = unbooked.get(there, 0) + max(filled - leg["booked"], 0)
        held[there] = leg["held_there"]
    return sum(min(max(unbooked[there] - held[there], 0), sold[there]) for there in sold)

def _utc_now() -> datetime:
    """Return the current UTC time without a time zone, as the database stores it"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

def _cancel_and_wait(broker, working: list, wait_seconds: int, sleep) -> tuple:
    """Cancel every working order and wait for them to be final; return (answers by ID, IDs still not final)"""
    for order in working:
        try:
            broker.cancel_order(order["alpaca_order_id"])
        except OrderRejected as error:
            trades_log.info(f"Cancel of {order['client_order_id']} refused ({error}); reading its final status")
    answers = {}
    pending = [order["alpaca_order_id"] for order in working]
    for second in range(wait_seconds + 1):
        for alpaca_order_id in pending:
            answer = broker.get_order(alpaca_order_id)
            if answer is not None:
                answers[alpaca_order_id] = answer
        pending = [i for i in pending if i not in answers or answers[i].status not in FINAL_STATUSES]
        if not pending or second == wait_seconds:
            break
        sleep(1)
    return answers, pending

def _save_answers(conn, working: list, answers: dict):
    """Copy Alpaca's answers onto the orders' rows and commit; raise a data error as AnswerNotSaved"""
    with saving_the_answer():
        for order in working:
            answer = answers.get(order["alpaca_order_id"])
            if answer is not None:
                update_order_from_broker(conn, order["order_id"], answer.alpaca_order_id, answer.status,
                                         answer.filled_quantity, answer.filled_price)
        conn.commit()

def _alert(message: str):
    """Send one critical alert"""
    send("critical", message)

def _save_start(conn, position: dict, watch: ExitWatch):
    """Commit the close's start (or newer signal); a failure is alerted once, but a lost link or lock timeout raises"""
    position_id = position["position_id"]
    closing = watch.closing[position_id]
    if closing.start_saved and closing.saved_signal_id == closing.signal_id:
        return
    named = (f"The start of closing position {position_id} ({position['strategy']} {position['ticker']}, "
             f"{closing.exit_reason})")
    try:
        saved = save_close_start(conn, position_id, closing.since, closing.exit_reason, closing.signal_id)
        conn.commit()
    except Exception as error:
        if (is_lost_connection(error) or is_lock_timeout(error)
                or not rollback_quietly(conn, f"the start of closing position {position_id}")):
            raise
        if closing.start_saved:
            trades_log.warning(f"Signal {closing.signal_id} couldn't be saved on the close of position {position_id}; "
                               f"a restart retries it with the one before: {error}")
            return
        trades_log.error(f"{named} couldn't be saved; the close goes on", exc_info=error)
        closing.name = f"{position['ticker']} ({position['strategy']})"
        watch.unsaved_starts.failed(position_id, f"The bot is selling {closing.name} but couldn't save that. Check "
                                    "Alpaca before restarting the bot.", _alert,
                                    detail=f"{named} couldn't be saved: {type(error).__name__}: {error}. Until its "
                                           "sell is saved, a restart forgets this close.")
        return
    if not saved:
        trades_log.info(f"{named} wasn't saved: position {position_id} isn't open any more")
        return
    watch.mark_saved(position_id, closing.signal_id)
    watch.unsaved_starts.recovered(position_id, _sale_saved(position), _alert,
                                   detail=f"{named} is saved now; a restart no longer forgets this close.")

def _sale_saved(position: dict) -> str:
    """Return the message that a close is saved after all"""
    return f"The sale of {position['ticker']} ({position['strategy']}) is saved now. A restart won't forget it."

def _sell_is_saved(watch: ExitWatch, position: dict):
    """End the alert about an unsaved start: the close's sell row is saved, and a restart finds it by that"""
    position_id = position["position_id"]
    watch.unsaved_starts.recovered(position_id, _sale_saved(position), _alert,
                                   detail=f"The start of closing position {position_id} no longer matters: its sell is "
                                          "saved, so a restart finds this close.")

def _back_at_alpaca(broker, orders: list, watch: ExitWatch) -> list:
    """Return the orders saved as not_sent that Alpaca has after all, so the close cancels them; alert each once"""
    given_up = [order for order in orders if order["status"] == "not_sent" and order["alpaca_order_id"] is not None]
    back = [order for order in given_up if broker.get_order(order["alpaca_order_id"]) is not None]
    for order in back:
        trades_log.warning(f"{order['client_order_id']} was saved as not_sent, but Alpaca has it; cancelling it")
        if watch.first_time(("back", order["alpaca_order_id"])):
            _alert(f"Alpaca has the order after all: {order_name(order['client_order_id'])}. The bot cancels it before "
                   "it sells.")
    return back

def _give_up_missing(conn, position: dict, working: list, answers: dict, unsettled: list, now: datetime,
                     watch: ExitWatch) -> list:
    """Save each order Alpaca had no record of for CLOSING_ALERT_MINUTES in a row as not_sent; return those left"""
    absent = [order for order in working if order["alpaca_order_id"] not in answers]
    since = watch.still_missing(position["position_id"], [order["alpaca_order_id"] for order in absent], now)
    limit = timedelta(minutes=CLOSING_ALERT_MINUTES)
    due = [order for order in absent if now - since[order["alpaca_order_id"]] >= limit]
    if not due:
        return unsettled
    with saving_the_answer():
        gone = [order for order in due
                if mark_not_sent(conn, order["order_id"], order["status"], order["filled_quantity"])]
        conn.commit()
    for order in gone:
        filled = f" {order['filled_quantity']} of its shares had filled." if order["filled_quantity"] else ""
        trades_log.warning(f"Alpaca has no order {order['client_order_id']}, which position {position['position_id']} "
                           f"was waiting to cancel.{filled} It's saved as not_sent and the close goes on")
        _alert(f"Alpaca has no record of an order the bot was cancelling to sell {position['ticker']} "
               f"({position['strategy']}). The sale goes on. Check Alpaca if you didn't reset the account.")
    given_up = {order["alpaca_order_id"] for order in gone}
    return [alpaca_order_id for alpaca_order_id in unsettled if alpaca_order_id not in given_up]

def close_position(position: dict, exit_reason: str, conn, broker, *, watch: ExitWatch, book: ShareBook | None = None,
                   price=None, now: datetime | None = None, wait_seconds: int = CANCEL_WAIT_SECONDS,
                   sleep=time.sleep, signal_id: int | None = None) -> ExitResult:
    """Close one position with a market sell, safely: never two sells for the same shares, never a short

    Starts the close in the watch first, so the next sweep retries whatever has to wait. Returns "order_pending"
    while a sell or an unanswered order of it is still out (a leg of another position's buy counts as a sell: it's
    never cancelled here). When the cycle's share count can't be used for its ticker, it touches nothing. On a short
    at Alpaca it alerts and stops, the stop and target still working.
    Otherwise it commits that the close started (so a restart finds it; if that can't be saved it alerts once and goes
    on), cancels every order still working on it (a leg of its own buy that's booked to another position
    too), waits up to wait_seconds for the cancels (an order Alpaca had no record of for CLOSING_ALERT_MINUTES in a row
    is saved as not_sent, and looked up again if the close is tried again), and sells the smaller of what its own
    orders hold, less what such a leg oversold, and what Alpaca holds of the ticker. A failure while the sell may be out
    leaves the ticker spent for the cycle; a failure before that leaves the count right. Never raises for something
    Alpaca did; each outcome comes back as the result's status. Commits.

    Parameters:
        position (dict): An open position from storage.exits (position_id, strategy, ticker, holding_type ...)
        exit_reason (str): Why it's closed, e.g. "signal" or "end_of_day"
        conn (Connection): An open database connection
        broker (AlpacaBroker): The broker to cancel and sell through
        book (ShareBook | None): The cycle's one share count, shared by every close in it; None reads a fresh
            one for this close only
        price (Decimal | None): The latest price, saved as the sell's request_price; None uses the entry price
        now (datetime | None): The time now, naive UTC; the clock if None
        watch (ExitWatch): What the exits remember between cycles; starts this position's stuck-close clock
        wait_seconds (int): How long to wait for the cancels
        sleep (callable): How to wait
        signal_id (int | None): The signal that asked for this sell, saved on its order; None for exits

    Returns:
        An ExitResult

    Raises:
        pyodbc.Error if the database fails (nothing is sold after a failed read; nothing is cancelled when the
        connection is lost saving the start, or when a row the close needs is held longer than the lock wait)
    """
    now = now or _utc_now()
    position_id, ticker = position["position_id"], position["ticker"]
    watch.start(position_id, exit_reason, now, signal_id)
    orders = get_position_orders(conn, position_id)
    own = {o["order_id"] for o in orders}
    open_sells = [o for o in orders if o["side"] == "sell" and o["parent_order_id"] not in own
                  and o["status"] not in DONE_STATUSES]
    working = [o for o in orders if o["status"] not in DONE_STATUSES and o not in open_sells]
    unanswered = [o for o in working if o["alpaca_order_id"] is None]
    if open_sells or unanswered:
        waiting = (open_sells or unanswered)[-1]
        if watch.closing[position_id].start_saved:
            _save_start(conn, position, watch)
        if any(is_close_sell(o) for o in open_sells):
            _sell_is_saved(watch, position)
        return ExitResult(position_id, "order_pending",
                          detail=f"{waiting['client_order_id']} is still {waiting['status']}")
    elsewhere = get_legs_booked_elsewhere(conn, position_id)
    working += [leg for leg in elsewhere if leg["status"] not in DONE_STATUSES]

    book = ShareBook(broker) if book is None else book
    unusable = book.unusable(ticker)
    if unusable is not None:
        trades_log.warning(f"Close of position {position_id} ({ticker}) waits: {unusable}; nothing was touched")
        return ExitResult(position_id, unusable, detail=f"no usable share count for {ticker} ({unusable})")
    held = book.available(ticker)
    if held < 0:
        if watch.first_time(("short", ticker)):
            trades_log.warning(f"Alpaca shows {held} shares of {ticker} (a short); nothing was sold for position "
                               f"{position_id}")
            _alert(f"Alpaca shows {held} shares of {ticker} (a short), so {position['strategy']} sold nothing. Check "
                   "Alpaca.")
        return ExitResult(position_id, "short", detail=f"Alpaca shows {held} {ticker}")
    check_close_rows(conn, position_id=position_id, strategy_id=position["strategy_id"],
                     ticker_id=position["ticker_id"], order_ids=[order["order_id"] for order in working])
    _save_start(conn, position, watch)
    watch.touch(position_id)
    try:
        working += _back_at_alpaca(broker, orders + elsewhere, watch)
        answers, unsettled = _cancel_and_wait(broker, working, wait_seconds, sleep)
    except BrokerUnavailable as error:
        watch.reset_missing(position_id)
        trades_log.warning(f"Close of position {position_id} ({ticker}) waits: {error}")
        return ExitResult(position_id, "broker_unavailable", detail=str(error))
    _save_answers(conn, working, answers)
    unsettled = _give_up_missing(conn, position, working, answers, unsettled, now, watch)
    if not unsettled:
        watch.cancels_saved(position_id)
    if unsettled:
        statuses = ", ".join(answers[i].status if i in answers else "not found" for i in unsettled)
        trades_log.warning(f"Close of position {position_id} ({ticker}) waits: {len(unsettled)} order(s) not "
                           f"final after {wait_seconds} s ({statuses})")
        return ExitResult(position_id, "cancel_pending", detail=f"not final after {wait_seconds} s: {statuses}")

    remaining = remaining_shares(orders, answers) - oversold_elsewhere(elsewhere, answers)
    quantity = min(remaining, held)
    trades_log.info(f"Closing position {position_id} ({position['strategy']} {ticker}, {exit_reason}): "
                    f"database {position['shares_held']}, its orders {remaining}, Alpaca {held}, "
                    f"selling {max(quantity, 0)}")
    if quantity <= 0:
        return ExitResult(position_id, "nothing_to_sell")

    request = OrderRequest(strategy=position["strategy"], strategy_id=position["strategy_id"], ticker=ticker,
                           ticker_id=position["ticker_id"], side="sell", quantity=quantity,
                           holding_type=position["holding_type"],
                           price=Decimal(str(price if price is not None else position["avg_entry_price"])),
                           position_id=position_id, exit_reason=exit_reason, signal_id=signal_id)
    book.sending(ticker)
    result = place_order(request, conn, broker, now=now, sleep=sleep)
    book.sold(ticker, 0 if result.status == "rejected" else quantity)
    if result.order_id is not None:
        _sell_is_saved(watch, position)
    status = result.status if result.status in ("rejected", "unknown") else "sent"
    return ExitResult(position_id, status, quantity, result, detail=result.reject_reason or "")
