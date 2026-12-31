"""
legs.py
Save a bracket buy's stop and target legs, linked to the buy and to its position
"""

#Standard Library
import re
from datetime import datetime
from decimal import Decimal

#Local Imports
from storage.fills import find_order_row, get_order_position, update_order_from_broker
from storage.orders import adopt_leg, insert_order, link_to_buy

LEG_EXIT_REASONS = {"stop": "stop_loss", "limit": "take_profit"}
LEG_NAMES = {"stop": "stop", "limit": "target"}
MANUAL = "manual"
BOT_ORDER_ID = re.compile(r"(?P<strategy>.+)-(?P<ticker>[^-]+)-(?P<side>buy|sell)-\d{8}T\d{6}Z-[0-9a-f]{4}")
"""The bot's own order IDs, as make_client_order_id builds them"""

def order_name(client_order_id: str) -> str:
    """Return an order as messages name it

    Parameters:
        client_order_id (str): The order's ID

    Returns:
        e.g. "momentum buy AAPL"; an ID the bot didn't build comes back as it is
    """
    match = BOT_ORDER_ID.fullmatch(client_order_id)
    return client_order_id if match is None else f"{match['strategy']} {match['side']} {match['ticker']}"

def save_legs(conn, answer, order_id: int, strategy_id: int, ticker_id: int, signal_id: int | None,
              now: datetime) -> list:
    """Save each leg of a buy as its own row, with the position the buy already opened (if it filled first)

    Update the buy's own row first, in the same transaction: the fill stream then waits, so it can't open the
    position unseen. A leg whose fill was already saved as a manual order keeps that row: with no trade yet it becomes
    a normal leg, so the fill's retry books it right; with one, it's only linked to the buy (trades never change) and
    a message says so. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        answer (BrokerOrder): Alpaca's version of the buy, with its legs
        order_id (int): The buy's row
        strategy_id (int): The strategy that placed the buy
        ticker_id (int): The ticker's id
        signal_id (int | None): The signal that produced the buy, if any
        now (datetime): The UTC time to save the legs with

    Returns:
        A critical (message, detail for the log) per leg already booked as a manual sell, for the caller to send
        once it committed
    """
    position_id = get_order_position(conn, order_id)
    booked = []
    for leg in answer.legs:
        saved = find_order_row(conn, leg.alpaca_order_id, leg.client_order_id)
        exit_reason = LEG_EXIT_REASONS.get(leg.order_type)
        manual = saved is not None and saved["strategy"] == MANUAL
        adopted = manual and saved["position_id"] is None and adopt_leg(
            conn, saved["order_id"], parent_order_id=order_id, strategy_id=strategy_id, signal_id=signal_id,
            position_id=position_id, request_price=_leg_price(leg), exit_reason=exit_reason)
        if not manual:
            leg_id = insert_order(conn, client_order_id=leg.client_order_id, alpaca_order_id=leg.alpaca_order_id,
                                  side=leg.side, quantity=leg.quantity, order_type=leg.order_type,
                                  time_in_force=leg.time_in_force, submitted_at=now, status=leg.status,
                                  request_price=_leg_price(leg), strategy_id=strategy_id, ticker_id=ticker_id,
                                  signal_id=signal_id, position_id=position_id, parent_order_id=order_id,
                                  exit_reason=exit_reason)
        else:
            leg_id = saved["order_id"]
        if manual and not adopted:
            # Read again: the fill stream may have booked it since the first read
            saved = find_order_row(conn, leg.alpaca_order_id, leg.client_order_id)
            link_to_buy(conn, leg_id, order_id)
            booked.append(_booked_message(leg, saved, answer.client_order_id, position_id))
        # A leg can have filled already: a close subtracts what its legs sold, so it must never read 0 here
        update_order_from_broker(conn, leg_id, leg.alpaca_order_id, leg.status, leg.filled_quantity,
                                 leg.filled_price)
    return booked

def _leg_price(leg) -> Decimal | None:
    """Return a leg's stop price, or a target's limit price"""
    return leg.stop_price if leg.stop_price is not None else leg.limit_price

def _booked_message(leg, saved: dict, buy_id: str, position_id: int | None) -> tuple:
    """Return the (alert, detail for the log) of a leg whose fill is already a manual trade"""
    if saved["position_id"] == position_id:
        where = "which is its own; only its exit reason says manual"
    else:
        where = "it belongs to " + ("its buy's position, not open yet" if position_id is None
                                    else f"position {position_id}")
    short = f"A stop or target fill of {order_name(buy_id)} was recorded as a manual sell. Check that trade by hand."
    return short, (f"Order {saved['client_order_id']}, the {LEG_NAMES.get(leg.order_type, leg.order_type)} of buy "
                   f"{buy_id}, was already booked as a manual sell to position {saved['position_id']}; {where}. The "
                   "trade is left as it is; check both by hand.")
