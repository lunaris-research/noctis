"""
handler.py
Apply one TradeUpdate to the database: the order's status, its trades row and the position it opens or closes
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import UNKNOWN_ORDER_WAIT_SECONDS
from data import NEW_YORK
from logger import trades_log
from notifications import et_day, et_time, feed
from storage.connections import is_duplicate_error
from storage.fills import (UNTRACKED_PREFIX, add_to_position, close_position, fill_seen,
                           find_order_row, fits_ticker, get_entry_defaults, get_last_sell,
                           get_open_positions_for_ticker, get_order_position, get_position, get_position_totals,
                           get_strategy_id, insert_position, insert_trade, lock_open_positions_for_ticker,
                           lock_position, raise_requested_quantity, reopen_position, save_broker_event,
                           set_legs_position, set_order_position, set_order_price_from_trades, trade_exists,
                           update_order_from_broker)
from storage.orders import insert_order, save_rejection
from storage.watchlist import get_or_create_ticker

MANUAL = "manual"
LATE_REJECTION = "Rejected by Alpaca after it was accepted (the stream gives no reason)"
FILL_ID_INDEX = "uq_trades_alpaca_fill_id"

class Alert(NamedTuple):
    """One message to send after the commit: kind and asset as notifications.send takes them, detail for the log"""
    kind: str
    message: str
    asset: str | None = None
    detail: str | None = None

    def post(self, notify):
        """Log the detail, if any, then send the message

        Parameters:
            notify (callable): Sends (kind, message, asset, detail) like notifications.send
        """
        if self.detail is not None:
            trades_log.warning(self.detail)
        notify(self.kind, self.message, self.asset, detail=self.detail)

@dataclass
class HandleResult:
    """What handling one update did, plus the alerts to send once it's committed

    outcome is one of: "handled", "duplicate" (fill already saved), "waiting" (no order row yet; retried),
    "no_order" (a non-fill event for an order the bot doesn't have), "unresolved" (needs a person; alerted),
    "failed" (an error; rolled back and retried), "untracked" (a symbol too long to record, e.g. an option, or a
    fill that completes no whole share; kept raw only).
    alerts is a list of Alert: "critical", or "trades" with the position's holding type as the asset.
    """
    outcome: str
    alerts: list = field(default_factory=list)

def _new_york_date(utc_time: datetime):
    """Return the New York date of a naive UTC time"""
    return utc_time.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(NEW_YORK)).date()

def _record_manual_order(conn, update) -> dict:
    """Save an order the bot didn't place under the manual strategy and return its row"""
    insert_order(conn, client_order_id=update.client_order_id or f"manual-{update.alpaca_order_id}",
                 alpaca_order_id=update.alpaca_order_id, side=update.side,
                 quantity=max(update.requested_quantity or 0, update.filled_quantity, update.fill_quantity),
                 order_type=update.order_type or "unknown", time_in_force=update.time_in_force or "unknown",
                 submitted_at=update.event_at, status=update.status, strategy_id=get_strategy_id(conn, MANUAL),
                 ticker_id=get_or_create_ticker(conn, update.ticker, _new_york_date(update.event_at)),
                 exit_reason=MANUAL if update.side == "sell" else None)
    return find_order_row(conn, update.alpaca_order_id, None)

def _link_leg(conn, order: dict):
    """Copy the buy's position onto a bracket leg that doesn't have one yet (the buy can fill first)"""
    if order["parent_order_id"] is not None and order["position_id"] is None:
        position_id = get_order_position(conn, order["parent_order_id"])
        if position_id is not None:
            set_order_position(conn, order["order_id"], position_id)
            order["position_id"] = position_id

def _settle_late_buy(conn, position_id: int, update, alerts: list, now: datetime):
    """Close the position a buy fill brought to 0 shares, or reopen a closed one it left shares in"""
    status, totals = get_position(conn, position_id)["status"], get_position_totals(conn, position_id)
    last_sell = get_last_sell(conn, position_id)
    if status == "open" and totals["shares_held"] == 0 and last_sell is not None:
        close_position(conn, position_id, max(last_sell["filled_at"], update.event_at), last_sell["exit_reason"],
                       totals["sold"] - totals["bought"])
        trades_log.info(f"Closed position {position_id} ({update.ticker}): its last buy fill arrived after the sell")
    elif status == "closed" and totals["shares_held"] > 0:
        closing = reopen_position(conn, position_id, now)
        what = "The bot sells them while the market is open." if closing else "Check Alpaca now."
        alerts.append(Alert("critical", f"{update.ticker} is open again with {totals['shares_held']} shares: a buy "
                                        f"filled after the position closed. They may have no stop. {what}",
                            detail=f"Position {position_id} ({update.ticker}) is open again with "
                                   f"{totals['shares_held']} shares: buy fill {update.execution_id} arrived after it "
                                   "closed"))

def _record_buy_fill(conn, order: dict, update, alerts: list, now: datetime):
    """Save the trade under the order's position, opened by its first fill and added to by later ones"""
    is_first = order["position_id"] is None
    position_id = order["position_id"]
    if position_id is None:
        time_frame, holding_type = get_entry_defaults(conn, order["strategy_id"], order["signal_id"])
        position_id = insert_position(conn, strategy_id=order["strategy_id"], ticker_id=order["ticker_id"],
                                      signal_id=order["signal_id"], time_frame=time_frame,
                                      holding_type=holding_type, opened_at=update.event_at,
                                      quantity=update.fill_quantity, price=update.fill_price)
        set_order_position(conn, order["order_id"], position_id)
        set_legs_position(conn, order["order_id"], position_id)
    else:
        add_to_position(conn, position_id, update.fill_quantity, update.fill_price)
    insert_trade(conn, fill_id=update.execution_id, side="buy", quantity=update.fill_quantity,
                 filled_at=update.event_at, fill_price=update.fill_price,
                 time_frame=get_position(conn, position_id)["time_frame"], exit_reason=None,
                 position_id=position_id, order_id=order["order_id"])
    if not is_first:
        _settle_late_buy(conn, position_id, update, alerts, now)
    trades_log.info(f"Fill: buy {update.fill_quantity} {update.ticker} @ {update.fill_price} "
                    f"({order['strategy']}, position {position_id})")
    return "handled"

def _position_for_manual_sell(conn, order: dict, update, alerts: list) -> int | None:
    """Pick the position a manual sell takes shares from: a manual one first, else the oldest open one"""
    lock_open_positions_for_ticker(conn, order["ticker_id"])
    positions = get_open_positions_for_ticker(conn, order["ticker_id"])
    if not positions:
        alerts.append(Alert("critical", f"A manual sell of {update.fill_quantity} {update.ticker} isn't recorded: the "
                                        f"bot holds no {update.ticker}. Fix it by hand.",
                            detail=f"Manual sell of {update.fill_quantity} {update.ticker} ({update.alpaca_order_id}) "
                                   "not recorded as a trade: no open position holds it"))
        return None
    first = positions[0]
    if first["shares_held"] < update.fill_quantity:
        alerts.append(Alert("critical", f"A manual sell of {update.fill_quantity} {update.ticker} isn't recorded: it's "
                                        f"more than one position holds. {update.ticker} buys are stopped. Fix it by "
                                        "hand.",
                            detail=f"Manual sell of {update.fill_quantity} {update.ticker} ({update.alpaca_order_id}) "
                                   f"not recorded as a trade: it's more than position {first['position_id']} "
                                   f"({first['strategy']}, {first['shares_held']} shares) holds, so it spans "
                                   "positions. Buys stay blocked until the share counts match"))
        return None
    return first["position_id"]

def _record_sell_fill(conn, order: dict, update, alerts: list):
    """Save the trade against the position it sells from and close the position when no shares are left"""
    position_id = order["position_id"]
    if position_id is None and order["strategy"] == MANUAL:
        position_id = _position_for_manual_sell(conn, order, update, alerts)
        if position_id is None:
            return "unresolved"
        set_order_position(conn, order["order_id"], position_id)
    if position_id is None:
        alerts.append(Alert("critical", f"A sell of {update.fill_quantity} {update.ticker} isn't recorded: it has no "
                                        "position to close. Fix it by hand.",
                            detail=f"Sell fill for {order['client_order_id']} ({update.fill_quantity} {update.ticker}) "
                                   "not recorded as a trade: no position to close"))
        return "unresolved"
    exit_reason = order["exit_reason"]
    if exit_reason is None:
        alerts.append(Alert("critical", f"A sell of {update.fill_quantity} {update.ticker} isn't recorded: its order "
                                        "doesn't say why it sold. Fix it by hand.",
                            detail=f"Sell fill for {order['client_order_id']} ({update.fill_quantity} {update.ticker}) "
                                   "not recorded as a trade: no exit_reason on its order"))
        return "unresolved"

    lock_position(conn, position_id)
    insert_trade(conn, fill_id=update.execution_id, side="sell", quantity=update.fill_quantity,
                 filled_at=update.event_at, fill_price=update.fill_price,
                 time_frame=get_position(conn, position_id)["time_frame"], exit_reason=exit_reason,
                 position_id=position_id, order_id=order["order_id"])
    totals = get_position_totals(conn, position_id)
    trades_log.info(f"Fill: sell {update.fill_quantity} {update.ticker} @ {update.fill_price} "
                    f"({order['strategy']}, {exit_reason}, position {position_id}, {totals['shares_held']} left)")
    if totals["shares_held"] == 0:
        realized_pnl = totals["sold"] - totals["bought"]
        close_position(conn, position_id, update.event_at, exit_reason, realized_pnl)
        trades_log.info(f"Closed position {position_id} ({update.ticker}, {exit_reason}): {realized_pnl:+.2f}")
    elif totals["shares_held"] < 0:
        alerts.append(Alert("critical", f"More {update.ticker} was sold than bought. Check Alpaca.",
                            detail=f"Position {position_id} ({update.ticker}) now shows {totals['shares_held']} shares "
                                   f"after selling {update.fill_quantity}"))
    return "handled"

def _status_alerts(conn, order: dict, update, alerts: list):
    """Add alerts for a late rejection the row doesn't have yet or a bracket leg that expired with its position open"""
    if update.event_type == "rejected" and order["status"] == "rejected" and order["reject_reason"] is None:
        save_rejection(conn, order["order_id"], LATE_REJECTION)
        alerts.append(Alert("critical", f"Alpaca rejected an order after accepting it: {order['strategy']} "
                                        f"{update.side} {update.ticker}.",
                            detail=f"Order {order['client_order_id']} was rejected by Alpaca after it was accepted"))
    if (update.status == "expired" and order["parent_order_id"] is not None and order["position_id"] is not None
            and get_position(conn, order["position_id"])["status"] == "open"):
        protection = "target" if order["order_type"] == "limit" else "stop"
        alerts.append(Alert("critical", f"{update.ticker} ({order['strategy']}) is still open but its {protection} "
                                        "expired. Check Alpaca.",
                            detail=f"The {order['order_type']} leg of position {order['position_id']} "
                                   f"({update.ticker}) expired while the position is still open: it has no "
                                   f"{protection} at Alpaca now"))

def handle_update(conn, update, now: datetime, wait_seconds: int = UNKNOWN_ORDER_WAIT_SECONDS) -> HandleResult:
    """Apply one TradeUpdate to orders, trades and positions

    A fill whose order row doesn't exist yet waits; after wait_seconds it's recorded under the manual strategy. A
    fill of the same order handled by another process first is added to its position, never doubled. Doesn't commit
    and doesn't send alerts: the caller commits, then sends the result's alerts.

    Parameters:
        conn (Connection): An open database connection
        update (TradeUpdate): What Alpaca reported
        now (datetime): The UTC time now, naive
        wait_seconds (int): How long a fill may wait for its order row

    Returns:
        A HandleResult with the outcome and any alerts

    Raises:
        pyodbc.Error if a write fails (the caller rolls back)
    """
    alerts = []
    order = find_order_row(conn, update.alpaca_order_id, update.client_order_id)
    if order is None:
        if not update.is_fill:
            return HandleResult("no_order")
        if now - update.event_at < timedelta(seconds=wait_seconds):
            return HandleResult("waiting")
        order = _record_manual_order(conn, update)
        _, holding_type = get_entry_defaults(conn, order["strategy_id"], order["signal_id"])
        alerts.append(Alert("trades", f"Manual trade recorded: {update.side} {update.fill_quantity} {update.ticker} "
                                      f"@ {update.fill_price} ({update.alpaca_order_id})", feed(holding_type)))

    if order["strategy"] == MANUAL:
        raise_requested_quantity(conn, order["order_id"], update.filled_quantity)
    update_order_from_broker(conn, order["order_id"], update.alpaca_order_id, update.status,
                             update.filled_quantity, update.filled_price)
    # Read again now the row is locked: settling may have turned a manual order into a bracket leg meanwhile
    order = find_order_row(conn, update.alpaca_order_id, order["client_order_id"])
    _link_leg(conn, order)

    outcome = "handled"
    if update.is_fill:
        if trade_exists(conn, update.execution_id):
            outcome = "duplicate"
        elif update.side == "buy":
            outcome = _record_buy_fill(conn, order, update, alerts, now)
        else:
            outcome = _record_sell_fill(conn, order, update, alerts)
        if outcome == "handled" and update.filled_price is None:
            set_order_price_from_trades(conn, order["order_id"])
        if outcome == "handled" and update.is_cut:
            alerts.append(Alert("critical", f"A {update.side} of {update.exact_quantity} {update.ticker} is recorded "
                                            f"as {update.fill_quantity}: the bot keeps whole shares. Check the "
                                            "rest by hand.",
                                detail=f"Fill {update.execution_id} of {update.exact_quantity} {update.ticker} is "
                                       f"recorded as {update.fill_quantity} whole shares"))
    _status_alerts(conn, order, update, alerts)
    return HandleResult(outcome, alerts)

def event_name(update) -> str:
    """Return an update as messages name it

    Parameters:
        update (TradeUpdate): What Alpaca reported

    Returns:
        e.g. "a partial fill of AAPL"; "an order update for AAPL" when it isn't a fill
    """
    if update.is_fill:
        return f"a {'partial fill' if update.event_type == 'partial_fill' else 'fill'} of {update.ticker}"
    return f"an order update for {update.ticker}"

def _untracked_alert(update, reason: str) -> Alert:
    """Return the alert for a fill kept raw only, with what the owner needs to find it"""
    at = f" from {et_day(update.event_at)}, {et_time(update.event_at)}," if update.event_at else ""
    return Alert("critical", f"A {update.side} of {update.exact_quantity} {update.ticker}{at} isn't recorded: "
                             f"{reason}. Check it by hand.",
                 detail=f"A {update.side} fill of {update.exact_quantity} {update.ticker} at {update.fill_price} "
                        f"(order {update.alpaca_order_id}, fill {update.execution_id}) can't be recorded: {reason}. "
                        "Saved raw in broker_events")

def _untracked_reason(update) -> str | None:
    """Return why an update can only be kept raw: the bot records whole shares of stocks; None when it can be"""
    if update.ticker is not None and not fits_ticker(update.ticker):
        return "the bot only trades stocks, and this looks like an option"
    if update.is_fill and update.fill_quantity == 0:
        return "the bot keeps whole shares and this doesn't complete one"
    return None

def _keep_untracked(conn, update, save_raw: bool, reason: str) -> HandleResult:
    """Keep an update the records can't hold raw only; alert a fill's first save"""
    already_seen = update.is_fill and fill_seen(conn, update.execution_id)
    if save_raw:
        try:
            save_broker_event(conn, event_type=UNTRACKED_PREFIX + update.event_type if update.is_fill
                              else update.event_type, alpaca_order_id=update.alpaca_order_id,
                              client_order_id=update.client_order_id, execution_id=update.execution_id,
                              ticker=update.ticker if fits_ticker(update.ticker) else None,
                              event_at=update.event_at, raw_json=update.raw_json)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    trades_log.warning(f"{update.event_type} for {update.ticker!r} ({update.alpaca_order_id}) kept raw only: "
                       f"{reason}")
    if not update.is_fill or already_seen:
        return HandleResult("untracked")
    return HandleResult("untracked", [_untracked_alert(update, reason)])

def process_update(conn, update, now: datetime, save_raw: bool = True,
                   wait_seconds: int = UNKNOWN_ORDER_WAIT_SECONDS) -> HandleResult:
    """Save an update raw, then handle it in its own transaction

    The raw broker_events row is committed first, so a failure while handling can't lose the event;
    a failed handling is rolled back and the retry pass tries again later. Never raises for a handling
    error, so the stream keeps listening. Only a repeat of the same fill ID (another process saved it first)
    is a quiet duplicate; any other unique violation is a failure, alerted and retried.

    Parameters:
        conn (Connection): An open database connection; this function commits
        update (TradeUpdate): What Alpaca reported
        now (datetime): The UTC time now, naive
        save_raw (bool): False when the event is already in broker_events (the retry pass)
        wait_seconds (int): How long a fill may wait for its order row

    Returns:
        A HandleResult; outcome "failed" (with a critical alert) if handling raised

    Raises:
        pyodbc.Error if the raw row itself can't be saved (the catch-up recovers the event later)
    """
    untracked = _untracked_reason(update)
    if untracked is not None:
        return _keep_untracked(conn, update, save_raw, untracked)
    if save_raw:
        save_broker_event(conn, event_type=update.event_type, alpaca_order_id=update.alpaca_order_id,
                          client_order_id=update.client_order_id, execution_id=update.execution_id,
                          ticker=update.ticker, event_at=update.event_at, raw_json=update.raw_json)
        conn.commit()
    try:
        result = handle_update(conn, update, now, wait_seconds)
        conn.commit()
    except Exception as error:
        conn.rollback()
        if update.is_fill and is_duplicate_error(error) and FILL_ID_INDEX in str(error):
            return HandleResult("duplicate")
        trades_log.error(f"Couldn't handle {update.event_type} for {update.alpaca_order_id} ({update.ticker}): "
                         f"{type(error).__name__}: {error}")
        return HandleResult("failed", [Alert("critical", f"Couldn't record {event_name(update)}. It's saved, and the "
                                                         "bot retries every minute.",
                                             detail=f"Couldn't handle a {update.event_type} for {update.ticker} "
                                                    f"({update.alpaca_order_id}): {error}")])
    if result.outcome not in ("handled", "duplicate"):
        trades_log.info(f"{update.event_type} for {update.alpaca_order_id} ({update.ticker}): {result.outcome}")
    return result
