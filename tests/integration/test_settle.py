"""
test_settle.py
Integration tests for settling orders: one bad order never stops the rest, and a buy's missing legs are repaired
"""

#Standard Library
from dataclasses import replace
from datetime import timedelta, timezone
from decimal import Decimal

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
import execution.legs
import fills.handler
from execution import (OrderRequest, SettleWatch, orders_blocking_buys, place_order, settle_stuck_orders,
                       unsettled_orders)
from execution.broker import AnswerUnreadable, BrokerOrder, BrokerUnavailable, LookupRefused
from exit_samples import OPEN, FakeExitBroker, bracket_position
from exits import ExitWatch, close_position
from fill_samples import (NOW, CommitCounter, add_bracket, add_sell, add_strategy, fill, order, positions, ticker_id,
                          trades)
from fills import process_update
from fills.catch_up import retry_unhandled
from storage.exits import get_open_position, save_close_start
from storage.orders import adopt_leg, insert_order

@pytest.fixture
def conn(bot_conn):
    """The bot connection, with commits and rollbacks counted instead of made"""
    return CommitCounter(bot_conn)

@pytest.fixture
def alerts(capture_critical):
    """Capture the critical alerts order placement and settling send"""
    return capture_critical("execution.orders", "execution.settle")

def alpaca_buy(number=1, status="filled", filled=10, client_order_id=None) -> BrokerOrder:
    """Return Alpaca's version of add_bracket's buy, with its open target and held stop"""
    target = BrokerOrder(f"alpaca-limit-{number}", f"leg-limit-{number}", "sell", "limit", "day", "new", 10, 0, None,
                         None, Decimal("5.20"))
    stop = BrokerOrder(f"alpaca-stop-{number}", f"leg-stop-{number}", "sell", "stop", "day", "held", 10, 0, None,
                       Decimal("4.90"), None)
    return BrokerOrder(f"alpaca-buy-{number}", client_order_id or f"momentum-AAPL-buy-{number}", "buy", "market",
                       "day", status, 10, filled, Decimal("5.00") if filled else None, None, None, (target, stop))

def leg_rows(conn, buy_id) -> list:
    """Return (order type, status, exit_reason, position_id) of a buy's saved legs, target first"""
    rows = conn.execute("SELECT order_type, [status], exit_reason, position_id FROM orders WHERE parent_order_id = ? "
                        "ORDER BY order_type", buy_id).fetchall()
    return [tuple(row) for row in rows]

class FillsBeforeTheAnswer:
    """A broker whose buy fills, and is handled by the fill stream, before the bot gets its answer"""

    def __init__(self, conn):
        self.conn = conn

    def submit_bracket_buy(self, client_order_id, *args):
        update = fill("alpaca-buy-1", 10, "5.00", "fill-1", client_order_id=client_order_id)
        process_update(self.conn, update, NOW)
        return alpaca_buy(status="accepted", filled=0, client_order_id=client_order_id)

def test_legs_of_a_buy_that_filled_before_they_were_saved_get_its_position(conn, alerts):
    """Link both legs to the position the fill stream opened while the buy's answer was on its way"""
    request = OrderRequest(strategy="momentum", strategy_id=add_strategy(conn), ticker="AAPL",
                           ticker_id=ticker_id(conn), side="buy", quantity=10, holding_type="day",
                           price=Decimal("5.00"), stop_price=Decimal("4.90"), target_price=Decimal("5.20"))

    result = place_order(request, conn, FillsBeforeTheAnswer(conn), now=NOW)

    [position] = positions(conn)
    assert leg_rows(conn, result.order_id) == [("limit", "new", "take_profit", position.position_id),
                                               ("stop", "held", "stop_loss", position.position_id)]

class Alpaca:
    """Stands in for AlpacaBroker: answers each lookup by client_order_id (None if unknown), raising an error given"""

    def __init__(self, **answers):
        self.answers = {name.replace("_", "-"): answer for name, answer in answers.items()}
        self.asked = []

    def find_order(self, client_order_id):
        self.asked.append(client_order_id)
        answer = self.answers.get(client_order_id)
        if isinstance(answer, Exception):
            raise answer
        return answer

def stuck_buys(conn, *names):
    """Save one buy per name at "submitting", as a failed save after the send leaves it, a second apart from NOW - 1h"""
    strategy_id = add_strategy(conn)
    for index, name in enumerate(names):
        insert_order(conn, client_order_id=name, side="buy", quantity=10, order_type="market", time_in_force="day",
                     submitted_at=NOW - timedelta(hours=1, seconds=-index), status="submitting",
                     strategy_id=strategy_id, ticker_id=ticker_id(conn))

def statuses(conn) -> dict:
    """Return {client_order_id: status} of every order that isn't a leg"""
    rows = conn.execute("SELECT client_order_id, [status] FROM orders WHERE parent_order_id IS NULL").fetchall()
    return {row.client_order_id: row.status for row in rows}

TOO_LONG = replace(alpaca_buy(), status="a status longer than the column's 25 characters")
"""An answer the database refuses"""

@pytest.mark.parametrize("bad, error", [(TOO_LONG, "ProgrammingError"), (ValueError("qty '1.5x'"), "ValueError")])
def test_one_order_that_cannot_be_settled_never_stops_the_rest(conn, alerts, bad, error, caplog):
    """Roll back an order the database refuses or whose answer can't be read, alert it, and settle the others"""
    stuck_buys(conn, "bad", "good")

    settled = settle_stuck_orders(conn, Alpaca(bad=bad), now=NOW)

    assert ([status for _, status in settled], statuses(conn)["good"], conn.rollbacks) == (["not_sent"], "not_sent", 1)
    assert len(alerts) == 1 and alerts[0].startswith("Couldn't check an order: bad.")
    assert f"Order bad couldn't be settled: {error}" in caplog.text

def test_order_that_keeps_failing_is_alerted_once_and_once_when_it_settles(conn, alerts):
    """Alert an order's failure once over several passes, and once more when it settles, when one watch is shared"""
    stuck_buys(conn, "bad")
    watch, broker = SettleWatch(), Alpaca(bad=ValueError("boom"))

    settle_stuck_orders(conn, broker, now=NOW, watch=watch)
    settle_stuck_orders(conn, broker, now=NOW, watch=watch)
    broker.answers["bad"] = BrokerUnavailable("timeout")
    settle_stuck_orders(conn, broker, now=NOW, watch=watch)
    failing = list(alerts)
    broker.answers["bad"] = None
    settle_stuck_orders(conn, broker, now=NOW, watch=watch)

    assert (len(failing), alerts[1:]) == (1, ["The bot can check this order again: bad."])

def test_lost_connection_stops_settling(conn, alerts):
    """Raise a lost connection instead of trying the other orders on it"""
    stuck_buys(conn, "bad", "good")
    broker = Alpaca(bad=pyodbc.OperationalError("08S01", "Communication link failure"))

    with pytest.raises(pyodbc.OperationalError, match="Communication link failure"):
        settle_stuck_orders(conn, broker, now=NOW)

    assert (broker.asked, alerts) == (["bad"], [])

def test_outage_stops_settling_and_leaves_every_order_for_the_next_pass(conn, alerts):
    """Ask Alpaca nothing more once it doesn't answer, so the exits never wait on each order in turn"""
    stuck_buys(conn, "first", "second")
    filled_buy_without_legs(conn, name="other")
    outage = BrokerUnavailable("No answer from Alpaca: read timed out")
    broker = Alpaca(first=outage, second=outage, momentum_AAPL_buy_1=alpaca_buy())

    settle(conn, broker)

    assert (len(broker.asked), set(statuses(conn).values()), alerts) == (1, {"submitting", "filled"}, [])

@pytest.mark.parametrize("error", [LookupRefused("Lookup of refused refused: forbidden"),
                                   AnswerUnreadable("Alpaca's answer can't be read: Expecting value")])
def test_refused_lookup_skips_only_its_order_and_is_alerted_once_until_it_settles(conn, alerts, error):
    """Settle the others past a lookup refused or unreadable, alert it once over two passes, and once when it settles"""
    stuck_buys(conn, "refused", "next")
    watch, broker = SettleWatch(), Alpaca(refused=error)

    settle(conn, broker, watch)
    settle(conn, broker, watch)
    failing = list(alerts)
    broker.answers["refused"] = None
    settle(conn, broker, watch)

    assert statuses(conn) == {"refused": "not_sent", "next": "not_sent"}
    assert len(failing) == 1 and failing[0].startswith("Couldn't check an order: refused.")
    assert alerts[1:] == ["The bot can check this order again: refused."]

def test_pass_an_outage_stopped_sends_no_recovery_for_the_orders_it_never_reached(conn, alerts):
    """Keep failing orders and a buy without legs at Alpaca alerted when an outage stops the pass before them"""
    stuck_buys(conn, "refused", "bad")
    filled_buy_without_legs(conn, name="other")
    watch = SettleWatch()
    broker = Alpaca(refused=LookupRefused("refused"), bad=ValueError("boom"),
                    momentum_AAPL_buy_1=replace(alpaca_buy(), legs=()))
    settle(conn, broker, watch)
    alerted = list(alerts)
    broker.answers.update(refused=BrokerUnavailable("timeout"), bad=BrokerUnavailable("timeout"))

    settle(conn, broker, watch)

    assert (watch.failing.failing, watch.no_legs.failing) == ({"refused", "bad"}, {"momentum-AAPL-buy-1"})
    assert (len(alerted), alerts) == (3, alerted)

def test_order_alpaca_never_answers_about_waits_at_the_end_so_the_others_still_settle(conn, alerts):
    """Settle the other orders and repair missing legs on the next pass, asking last about the order that stopped one"""
    stuck_buys(conn, "silent", "next")
    saved = filled_buy_without_legs(conn, name="other")
    watch = SettleWatch()
    broker = Alpaca(silent=BrokerUnavailable("timeout"), next=None, momentum_AAPL_buy_1=alpaca_buy())

    settle(conn, broker, watch)
    settle(conn, broker, watch)

    assert (statuses(conn)["next"], len(leg_rows(conn, saved["buy"])), alerts) == ("not_sent", 2, [])
    assert broker.asked == ["silent", "next", "momentum-AAPL-buy-1", "silent"]

def test_outage_while_repairing_legs_stops_the_repair_too(conn, alerts):
    """Ask about one buy without legs, not each in turn, when Alpaca doesn't answer"""
    first = filled_buy_without_legs(conn, name="first", number=1)
    second = filled_buy_without_legs(conn, name="second", number=2)
    outage = BrokerUnavailable("timeout")
    broker = Alpaca(momentum_AAPL_buy_1=outage, momentum_AAPL_buy_2=outage)

    settle(conn, broker)

    assert (len(broker.asked), leg_rows(conn, first["buy"]), leg_rows(conn, second["buy"]), alerts) == (1, [], [], [])

def test_refused_lookup_of_a_buy_without_legs_still_repairs_the_next(conn, alerts):
    """Repair the next buy's legs past one whose lookup Alpaca refuses, alerting that one once until it's repaired"""
    refused = filled_buy_without_legs(conn, name="first", number=1)
    repaired = filled_buy_without_legs(conn, name="second", number=2)
    watch = SettleWatch()
    broker = Alpaca(momentum_AAPL_buy_1=LookupRefused("refused"), momentum_AAPL_buy_2=alpaca_buy(2))

    settle(conn, broker, watch)
    settle(conn, broker, watch)
    failing = list(alerts)
    broker.answers["momentum-AAPL-buy-1"] = alpaca_buy()
    settle(conn, broker, watch)

    assert (len(leg_rows(conn, repaired["buy"])), len(leg_rows(conn, refused["buy"]))) == (2, 2)
    assert len(failing) == 1 and failing[0].startswith("Couldn't check an order: momentum-AAPL-buy-1.")
    assert alerts[1:] == ["The bot can check this order again: momentum-AAPL-buy-1."]

def filled_buy_without_legs(conn, name="momentum", number=1) -> dict:
    """Save a buy whose legs were never saved and fill it, as the fill stream does; return its order_id and position"""
    buy_id = add_bracket(conn, add_strategy(conn, name), number=number, legs=False)["buy"]
    process_update(conn, fill(f"alpaca-buy-{number}", 10, "5.00", f"fill-{number}"), NOW)
    return {"buy": buy_id, "position": order(conn, buy_id).position_id}

def settle(conn, broker, watch=None) -> list:
    """Settle at NOW"""
    return settle_stuck_orders(conn, broker, now=NOW, watch=watch)

def test_missing_legs_are_saved_from_alpaca_with_the_buys_position(conn, alerts):
    """Save both legs of a filled buy that has none, linked to its position, and ask Alpaca only once"""
    saved = filled_buy_without_legs(conn)
    broker = Alpaca(momentum_AAPL_buy_1=alpaca_buy())

    settle(conn, broker)
    settle(conn, broker)

    assert leg_rows(conn, saved["buy"]) == [("limit", "new", "take_profit", saved["position"]),
                                            ("stop", "held", "stop_loss", saved["position"])]
    assert (broker.asked, alerts) == (["momentum-AAPL-buy-1"], [])

def test_repair_never_moves_the_buy_backwards(conn, alerts):
    """Keep a filled buy filled when Alpaca's answer is older than the fill stream's"""
    saved = filled_buy_without_legs(conn)

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy(status="accepted", filled=0)))

    row = order(conn, saved["buy"])
    assert (row.status, row.filled_quantity, len(leg_rows(conn, saved["buy"]))) == ("filled", 10, 2)

def test_working_buy_without_legs_is_repaired_before_it_fills(conn, alerts):
    """Save the legs of a buy still waiting to fill; the fill then links them to its position"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy(status="accepted", filled=0)))
    process_update(conn, fill("alpaca-buy-1", 10, "5.00", "fill-1"), NOW)

    [position] = positions(conn)
    assert [leg[3] for leg in leg_rows(conn, buy_id)] == [position.position_id] * 2

def test_only_open_bot_buys_without_legs_are_repaired(conn, alerts):
    """Leave alone a buy with its legs, a manual buy, a cancelled unfilled buy and one whose position closed"""
    strategy = add_strategy(conn)
    add_bracket(conn, strategy, number=1)
    process_update(conn, fill("alpaca-manual", 5, "5.00", "fill-manual"), NOW)
    cancelled = add_bracket(conn, strategy, number=2, legs=False)["buy"]
    conn.execute("UPDATE orders SET [status] = 'canceled' WHERE order_id = ?", cancelled)
    closed = filled_buy_without_legs(conn, name="other", number=3)
    add_sell(conn, strategy, closed["position"])
    process_update(conn, fill("alpaca-sell-1", 10, "5.10", "fill-sell", side="sell"), NOW)
    broker = Alpaca()

    settle(conn, broker)

    assert (broker.asked, [p.status for p in positions(conn)]) == ([], ["open", "closed"])

def test_asset_class_without_brackets_expects_no_legs(conn, alerts, monkeypatch):
    """Ask for no legs when the asset class isn't one whose buys are sent as brackets"""
    monkeypatch.setattr("execution.settle.BRACKET_ASSET_CLASSES", [])
    filled_buy_without_legs(conn)
    broker = Alpaca()

    settle(conn, broker)

    assert broker.asked == []

def test_repair_that_fails_on_one_buy_still_repairs_the_next(conn, alerts):
    """Roll back and alert a buy whose legs can't be read, and save the legs of the other buy"""
    bad, good = filled_buy_without_legs(conn), filled_buy_without_legs(conn, name="other", number=2)

    settle(conn, Alpaca(momentum_AAPL_buy_1=ValueError("boom"), momentum_AAPL_buy_2=alpaca_buy(2)))

    assert (len(leg_rows(conn, bad["buy"])), len(leg_rows(conn, good["buy"]))) == (0, 2)
    assert [message.split(":")[0] for message in alerts] == ["Couldn't check an order"]

def target_filled_as_manual(conn, shares=10):
    """Handle a fill of the first buy's target with no leg row, long enough ago that it's saved as a manual sell"""
    process_update(conn, fill("alpaca-limit-1", shares, "5.20", "fill-target", quantity=10, side="sell",
                              client_order_id="leg-limit-1", order_type="limit"), NOW)

def older_position(conn, shares):
    """Give another strategy an older AAPL position, which a manual sell takes shares from first"""
    buy_id = add_bracket(conn, add_strategy(conn, "other"), number=9, quantity=shares)["buy"]
    process_update(conn, fill("alpaca-buy-9", shares, "5.00", "fill-9", quantity=shares, at="2026-11-02T14:30:00Z"),
                   NOW)
    return order(conn, buy_id).position_id

def test_unbooked_manual_fill_of_a_leg_is_booked_to_its_own_position_after_the_repair(conn, alerts):
    """Turn a leg's manual row into a real leg, so the retry books its fill as the strategy's take_profit"""
    older_position(conn, shares=5)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn)
    booked_before = len(trades(conn))

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))
    retry_unhandled(conn, NOW)

    trade = trades(conn)[-1]
    assert (booked_before, trade.side, trade.exit_reason, trade.position_id) == (2, "sell", "take_profit",
                                                                              saved["position"])
    target = order(conn, trade.order_id)
    assert (target.parent_order_id, target.strategy_id) == (saved["buy"], order(conn, saved["buy"]).strategy_id)
    assert ([leg[0] for leg in leg_rows(conn, saved["buy"])], alerts) == (["limit", "stop"], [])

def test_leg_fill_already_booked_as_manual_is_linked_and_alerted_once(conn, alerts, caplog):
    """Leave the trade as it was booked, link the row to its buy and name the order and both positions"""
    other = older_position(conn, shares=10)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn)
    broker = Alpaca(momentum_AAPL_buy_1=alpaca_buy())

    settle(conn, broker)
    settle(conn, broker)

    trade = trades(conn)[-1]
    assert (trade.exit_reason, trade.position_id, order(conn, trade.order_id).parent_order_id) == \
        ("manual", other, saved["buy"])
    assert broker.asked == ["momentum-AAPL-buy-1"]
    assert alerts == ["A stop or target fill of momentum-AAPL-buy-1 was recorded as a manual sell. Check that trade by "
                      "hand."]
    assert (f"Order leg-limit-1, the target of buy momentum-AAPL-buy-1, was already booked as a manual sell to "
            f"position {other}; it belongs to position {saved['position']}.") in caplog.text

@pytest.mark.parametrize("answer", [None, replace(alpaca_buy(), legs=())])
def test_buy_alpaca_shows_without_legs_is_alerted_once_until_its_position_closes(conn, alerts, answer):
    """Alert once that a position has no stop or target at Alpaca, sell nothing, and say once when it's over"""
    saved = filled_buy_without_legs(conn)
    watch, broker = SettleWatch(), Alpaca(momentum_AAPL_buy_1=answer)

    settle(conn, broker, watch)
    settle(conn, broker, watch)
    while_open = list(alerts)
    add_sell(conn, order(conn, saved["buy"]).strategy_id, saved["position"])
    process_update(conn, fill("alpaca-sell-1", 10, "5.10", "fill-sell", side="sell"), NOW)
    settle(conn, broker, watch)

    assert len(while_open) == 1 and while_open[0].startswith("momentum-AAPL-buy-1 has no stop or target at "
                                                             "Alpaca")
    assert alerts[1:] == ["No stop or target is missing any more: momentum-AAPL-buy-1."]

def test_buy_cancelled_at_alpaca_with_nothing_filled_needs_no_legs(conn, alerts):
    """Save the cancelled status and alert nothing when a buy without legs turns out to have bought nothing"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]

    settle(conn, Alpaca(momentum_AAPL_buy_1=replace(alpaca_buy(status="canceled", filled=0), legs=())))

    assert (order(conn, buy_id).status, alerts) == ("canceled", [])

def test_buy_with_missing_legs_is_unsettled_until_alpaca_confirms_it_has_none(conn, alerts):
    """Hold the audit for legs not repaired yet, and stop holding it once Alpaca shows the buy has none"""
    filled_buy_without_legs(conn)
    watch, broker = SettleWatch(), Alpaca(momentum_AAPL_buy_1=BrokerUnavailable("timeout"))
    settle(conn, broker, watch)
    waiting = unsettled_orders(conn, NOW, watch=watch)
    broker.answers["momentum-AAPL-buy-1"] = replace(alpaca_buy(), legs=())

    settle(conn, broker, watch)

    assert (waiting, unsettled_orders(conn, NOW, watch=watch)) == (["momentum-AAPL-buy-1"], [])

def test_buys_are_blocked_by_unanswered_orders_and_missing_legs_but_not_unknown_ones(conn, alerts):
    """Name an order still at "submitting" however new it is and a buy without legs, never an "unknown" order"""
    stuck_buys(conn, "unanswered", "unknown")
    conn.execute("UPDATE orders SET submitted_at = ? WHERE client_order_id = 'unanswered'", NOW)
    conn.execute("UPDATE orders SET [status] = 'unknown' WHERE client_order_id = 'unknown'")
    add_bracket(conn, add_strategy(conn, "complete"), number=2)
    filled_buy_without_legs(conn, name="other", number=1)
    watch = SettleWatch()
    settle(conn, Alpaca(unknown=BrokerUnavailable("timeout"), unanswered=BrokerUnavailable("timeout"),
                        momentum_AAPL_buy_1=replace(alpaca_buy(), legs=())), watch)

    assert orders_blocking_buys(conn) == ["unanswered", "momentum-AAPL-buy-1"]

def test_buys_are_blocked_by_a_started_close_until_its_cancels_are_final(conn, alerts):
    """Name a started close's leg that isn't final yet, and nothing for a position that isn't being closed"""
    strategy = add_strategy(conn)
    position_id = bracket_position(conn, strategy)["position"]["position_id"]
    bracket_position(conn, strategy, number=2)
    untouched = orders_blocking_buys(conn)

    save_close_start(conn, position_id, OPEN, "signal", None)

    assert (untouched, orders_blocking_buys(conn)) == ([], ["exit-1-stop", "exit-1-target"])

def test_repaired_legs_are_cancelled_before_the_position_is_sold(conn, alerts):
    """Cancel both repaired legs and then sell, instead of selling shares the legs still hold at Alpaca"""
    saved = filled_buy_without_legs(conn)
    buy = alpaca_buy()
    settle(conn, Alpaca(momentum_AAPL_buy_1=buy))
    broker = FakeExitBroker(buy.legs, positions={"AAPL": 10})

    result = close_position(get_open_position(conn, saved["position"]), "end_of_day", conn, broker, now=NOW,
                            watch=ExitWatch())

    sent = [call[:2] for call in broker.calls if call[0] in ("cancel", "sell")]
    assert (result.status, sent) == ("sent", [("cancel", "alpaca-limit-1"), ("cancel", "alpaca-stop-1"),
                                              ("sell", "AAPL")])

def test_manual_order_booked_meanwhile_is_never_adopted(conn, alerts):
    """Refuse to turn a manual order into a leg once it has a position, so a booked fill keeps its own"""
    other = older_position(conn, shares=10)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn)
    booked = trades(conn)[-1].order_id

    adopted = adopt_leg(conn, booked, parent_order_id=saved["buy"], strategy_id=order(conn, saved["buy"]).strategy_id,
                        signal_id=None, position_id=saved["position"], exit_reason="take_profit", request_price=None)

    assert (adopted, order(conn, booked).position_id) == (False, other)

def test_manual_fill_booked_while_its_leg_is_repaired_is_linked_without_a_failure(conn, alerts, monkeypatch, caplog):
    """Link a leg the fill stream booked after settling read it, instead of alerting a failed settle"""
    other = older_position(conn, shares=10)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn)
    booked = trades(conn)[-1].order_id
    real = execution.legs.find_order_row

    def read_before_it_was_booked(*args):
        monkeypatch.setattr("execution.legs.find_order_row", real)
        return {**real(*args), "position_id": None}

    monkeypatch.setattr("execution.legs.find_order_row", read_before_it_was_booked)
    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))

    assert (order(conn, booked).position_id, order(conn, booked).parent_order_id) == (other, saved["buy"])
    assert len(alerts) == 1 and f"was already booked as a manual sell to position {other};" in caplog.text

def close_first_position(conn, position_id, broker, watch=None):
    """Close a position at NOW for the end of the day"""
    return close_position(get_open_position(conn, position_id), "end_of_day", conn, broker, now=NOW,
                          watch=watch or ExitWatch())

@pytest.mark.parametrize("status, filled, sold", [("filled", 10, []), ("canceled", 4, [("AAPL", 6)])])
def test_repaired_leg_that_already_sold_is_never_sold_again(conn, alerts, status, filled, sold):
    """Count what a repaired leg already sold, so a close can't sell another strategy's shares of the ticker"""
    older_position(conn, shares=10)
    saved = filled_buy_without_legs(conn)
    buy = alpaca_buy()
    target = replace(buy.legs[0], status=status, filled_quantity=filled, filled_price=Decimal("5.20"))
    stop = replace(buy.legs[1], status="canceled")
    settle(conn, Alpaca(momentum_AAPL_buy_1=replace(buy, legs=(target, stop))))
    broker = FakeExitBroker(positions={"AAPL": 20 - filled})

    close_first_position(conn, saved["position"], broker)

    assert broker.sells() == sold

def test_leg_adopted_while_its_fill_is_retried_keeps_its_exit_reason(conn, alerts, monkeypatch):
    """Book a retried fill by the row as it is once locked, not as it was read before settling adopted it"""
    older_position(conn, shares=5)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn)
    real = fills.handler.update_order_from_broker

    def adopted_first(*args, **kwargs):
        monkeypatch.setattr("fills.handler.update_order_from_broker", real)
        settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))
        return real(*args, **kwargs)

    monkeypatch.setattr("fills.handler.update_order_from_broker", adopted_first)
    retry_unhandled(conn, NOW)

    trade = trades(conn)[-1]
    assert (trade.side, trade.exit_reason, trade.position_id) == ("sell", "take_profit", saved["position"])

def test_close_never_cancels_a_linked_leg_of_another_positions_buy(conn, alerts):
    """Wait, as for any open sell, when a position's order is a leg of a buy that isn't its own"""
    other = older_position(conn, shares=10)
    filled_buy_without_legs(conn)
    target_filled_as_manual(conn, shares=4)
    buy = alpaca_buy()
    target = replace(buy.legs[0], status="partially_filled", filled_quantity=4, filled_price=Decimal("5.20"))
    settle(conn, Alpaca(momentum_AAPL_buy_1=replace(buy, legs=(target, buy.legs[1]))))
    broker = FakeExitBroker((target, buy.legs[1]), positions={"AAPL": 16})

    result = close_first_position(conn, other, broker)

    assert (result.status, broker.calls) == ("order_pending", [])

def test_unfilled_buy_alpaca_does_not_have_stops_blocking_buys(conn, alerts):
    """Finish a buy Alpaca has no order for and nothing was bought with, and alert it once"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]
    broker, watch = Alpaca(), SettleWatch()

    settle(conn, broker, watch)
    settle(conn, broker, watch)

    assert (order(conn, buy_id).status, orders_blocking_buys(conn)) == ("not_sent", [])
    assert len(alerts) == 1 and alerts[0].startswith("Alpaca has no record of an order: momentum-AAPL-buy-1.")

def test_buy_alpaca_does_not_have_is_finished_when_now_has_a_time_zone(conn, alerts):
    """Finish it for every caller: the startup and the end-of-day audit pass the time with its time zone"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]

    settle_stuck_orders(conn, Alpaca(), now=NOW.replace(tzinfo=timezone.utc))

    assert (order(conn, buy_id).status, len(alerts)) == ("not_sent", 1)
    assert alerts[0].startswith("Alpaca has no record of an order")

def test_settling_never_moves_a_buy_the_fill_stream_just_filled_backwards(conn, alerts):
    """Keep the fill booked between Alpaca's older answer and its save"""
    stuck_buys(conn, "momentum-AAPL-buy-1")

    class FillsDuringTheLookup(Alpaca):
        def find_order(self, client_order_id):
            process_update(conn, fill("alpaca-buy-1", 10, "5.00", "fill-1", client_order_id=client_order_id), NOW)
            return alpaca_buy(status="accepted", filled=0)

    settle(conn, FillsDuringTheLookup())

    row = conn.execute("SELECT [status], filled_quantity FROM orders WHERE alpaca_order_id = 'alpaca-buy-1'").fetchone()
    assert tuple(row) == ("filled", 10)

def test_legs_that_appear_after_the_alert_end_it_once(conn, alerts):
    """Save legs Alpaca shows later, with one recovery; an outage in between never counts as recovered"""
    saved = filled_buy_without_legs(conn)
    watch, broker = SettleWatch(), Alpaca(momentum_AAPL_buy_1=replace(alpaca_buy(), legs=()))
    settle(conn, broker, watch)
    broker.answers["momentum-AAPL-buy-1"] = BrokerUnavailable("timeout")
    settle(conn, broker, watch)
    before = len(alerts)
    broker.answers["momentum-AAPL-buy-1"] = alpaca_buy()

    settle(conn, broker, watch)
    settle(conn, broker, watch)

    assert (before, len(alerts), len(leg_rows(conn, saved["buy"]))) == (1, 2, 2)
    assert alerts[1].startswith("No stop or target is missing any more: momentum-AAPL-buy-1.")

def test_failing_repair_whose_position_closes_is_not_called_settled(conn, alerts):
    """Say an order needs no settling any more, not that it can be settled, when it only dropped off the list"""
    saved = filled_buy_without_legs(conn)
    watch, broker = SettleWatch(), Alpaca(momentum_AAPL_buy_1=ValueError("boom"))
    settle(conn, broker, watch)
    add_sell(conn, order(conn, saved["buy"]).strategy_id, saved["position"])
    process_update(conn, fill("alpaca-sell-1", 10, "5.10", "fill-sell", side="sell"), NOW)

    settle(conn, broker, watch)

    assert alerts[1:] == ["This order needs no more checks: momentum-AAPL-buy-1."]

def test_leg_adopted_before_its_buys_fill_is_booked_is_linked_by_that_fill(conn, alerts):
    """Adopt an unbooked leg with no position, then book both fills to the position the buy's fill opens"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]
    target_filled_as_manual(conn)

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))
    process_update(conn, fill("alpaca-buy-1", 10, "5.00", "fill-1"), NOW)
    retry_unhandled(conn, NOW)

    [position] = positions(conn)
    assert (position.status, position.exit_reason, order(conn, buy_id).position_id) == \
        ("closed", "take_profit", position.position_id)

@pytest.mark.parametrize("buy_filled, where", [(True, "which is its own"),
                                              (False, "it belongs to its buy's position, not open yet")])
def test_booked_leg_alert_names_the_right_position(conn, alerts, caplog, buy_filled, where):
    """Say when a manual sell hit the buy's own position, and when the buy has none yet"""
    if buy_filled:
        filled_buy_without_legs(conn)
    else:
        older_position(conn, shares=10)
        add_bracket(conn, add_strategy(conn), legs=False)
    target_filled_as_manual(conn, shares=4)

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))

    assert len(alerts) == 1 and where in caplog.text

def ended_legs(stop, target, target_sold=0) -> BrokerOrder:
    """Return Alpaca's version of the filled buy with its stop and target at these statuses"""
    buy = alpaca_buy()
    price = Decimal("5.20") if target_sold else None
    return replace(buy, legs=(replace(buy.legs[0], status=target, filled_quantity=target_sold, filled_price=price),
                              replace(buy.legs[1], status=stop)))

@pytest.mark.parametrize("answer", [ended_legs("expired", "expired"), ended_legs("canceled", "canceled", 4),
                                    ended_legs("rejected", "new")])
def test_repaired_buy_whose_stop_already_ended_is_alerted_once(conn, alerts, answer):
    """Say that a position has no working stop when its legs ended before they had rows, and don't block buys"""
    filled_buy_without_legs(conn)
    watch, broker = SettleWatch(), Alpaca(momentum_AAPL_buy_1=answer)

    settle(conn, broker, watch)
    settle(conn, broker, watch)

    assert len(alerts) == 1 and alerts[0].startswith("momentum-AAPL-buy-1 holds shares with no working stop")
    assert orders_blocking_buys(conn) == []

def test_stuck_buy_settled_with_an_ended_stop_is_alerted(conn, alerts):
    """Alert the missing protection too when the buy itself was still waiting for its answer"""
    stuck_buys(conn, "late")

    settle(conn, Alpaca(late=replace(ended_legs("expired", "expired"), client_order_id="late")))

    assert len(alerts) == 1 and alerts[0].startswith("late holds shares with no working stop")

def test_ended_stop_of_a_buy_whose_shares_are_sold_is_not_alerted(conn, alerts):
    """Stay quiet when the target sold everything, or when the position closed another way"""
    filled_buy_without_legs(conn)
    settle(conn, Alpaca(momentum_AAPL_buy_1=ended_legs("canceled", "filled", 10)))
    closed = filled_buy_without_legs(conn, name="other", number=2)
    add_sell(conn, order(conn, closed["buy"]).strategy_id, closed["position"])
    process_update(conn, fill("alpaca-sell-1", 10, "5.10", "fill-sell", side="sell"), NOW)
    conn.execute("UPDATE orders SET [status] = 'submitting' WHERE order_id = ?", closed["buy"])

    legs = tuple(replace(leg, status="expired") for leg in alpaca_buy(2).legs)
    settle(conn, Alpaca(momentum_AAPL_buy_2=replace(alpaca_buy(2), legs=legs)))

    assert alerts == []

def settled_from(conn) -> dict:
    """Return {client_order_id: settled_from} of every order that isn't a leg"""
    rows = conn.execute("SELECT client_order_id, settled_from FROM orders WHERE parent_order_id IS NULL").fetchall()
    return {row.client_order_id: row.settled_from for row in rows}

@pytest.mark.parametrize("stuck_status", ["submitting", "unknown"])
def test_settled_order_keeps_the_status_it_was_stuck_at(conn, alerts, stuck_status):
    """Save the stuck status an order settled from, whether Alpaca has it or never got it"""
    stuck_buys(conn, "momentum-AAPL-buy-1", "lost")
    conn.execute("UPDATE orders SET [status] = ? WHERE parent_order_id IS NULL", stuck_status)

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))

    assert statuses(conn) == {"momentum-AAPL-buy-1": "filled", "lost": "not_sent"}
    assert settled_from(conn) == {"momentum-AAPL-buy-1": stuck_status, "lost": stuck_status}

def test_order_never_stuck_has_no_settled_from(conn, alerts):
    """Leave settled_from empty on a buy whose missing legs are repaired: its answer wasn't lost"""
    add_bracket(conn, add_strategy(conn), legs=False)

    settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))

    assert set(settled_from(conn).values()) == {None}

class FillsThenAnswers(Alpaca):
    """Fills the buy, as the fill stream books it, before Alpaca's lookup answers with the filled order"""

    def __init__(self, conn):
        super().__init__(momentum_AAPL_buy_1=alpaca_buy())
        self.conn = conn

    def find_order(self, client_order_id):
        if not self.asked:
            process_update(self.conn, fill("alpaca-buy-1", 10, "5.00", "fill-1", client_order_id=client_order_id), NOW)
        return super().find_order(client_order_id)

def test_order_the_fill_stream_moved_on_during_the_lookup_has_no_settled_from(conn, alerts):
    """Leave settled_from empty when the fill stream, not settling, replaced the stuck status"""
    stuck_buys(conn, "momentum-AAPL-buy-1")

    settle(conn, FillsThenAnswers(conn))

    assert statuses(conn) == {"momentum-AAPL-buy-1": "filled"}
    assert settled_from(conn) == {"momentum-AAPL-buy-1": None}

class FillsButIsNotFound(Alpaca):
    """Fills the buy, as the fill stream books it, while Alpaca's lookup answers that it has no such order"""

    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    def find_order(self, client_order_id):
        if not self.asked:
            process_update(self.conn, fill("alpaca-buy-1", 10, "5.00", "fill-1", client_order_id=client_order_id), NOW)
        return super().find_order(client_order_id)

@pytest.mark.parametrize("stuck", [True, False])
def test_buy_that_fills_during_the_lookup_never_becomes_not_sent(conn, alerts, stuck):
    """Keep a fill booked between reading the order and Alpaca's "no such order", for a stuck buy and a repair"""
    if stuck:
        stuck_buys(conn, "momentum-AAPL-buy-1")
    else:
        add_bracket(conn, add_strategy(conn), legs=False)

    settled = settle(conn, FillsButIsNotFound(conn))

    row = conn.execute("SELECT [status], filled_quantity, settled_from FROM orders "
                       "WHERE alpaca_order_id = 'alpaca-buy-1'").fetchone()
    assert (tuple(row), settled) == (("filled", 10, None), [])
    assert not [message for message in alerts if "Alpaca has no order" in message]

def test_new_buy_alpaca_does_not_show_yet_is_asked_again_before_it_counts_as_not_sent(conn, alerts):
    """Keep a buy without legs as it is, still blocking buys, until it's old enough to count as stuck"""
    buy_id = add_bracket(conn, add_strategy(conn), legs=False)["buy"]
    conn.execute("UPDATE orders SET submitted_at = ? WHERE order_id = ?", NOW - timedelta(seconds=5), buy_id)

    settle(conn, Alpaca())

    assert (order(conn, buy_id).status, orders_blocking_buys(conn), alerts) == \
        ("accepted", ["momentum-AAPL-buy-1"], [])

def leg_booked_elsewhere(conn, held_there, sold, status="partially_filled") -> tuple:
    """Book the first 4 sold by buy 1's target to another strategy's position, repair it, and return the legs"""
    other = older_position(conn, shares=held_there)
    saved = filled_buy_without_legs(conn)
    target_filled_as_manual(conn, shares=4)
    buy = alpaca_buy()
    target = replace(buy.legs[0], status="partially_filled", filled_quantity=4, filled_price=Decimal("5.20"))
    settle(conn, Alpaca(momentum_AAPL_buy_1=replace(buy, legs=(target, buy.legs[1]))))
    if sold > 4:
        process_update(conn, fill("alpaca-limit-1", sold - 4, "5.20", "fill-rest", filled=sold, quantity=10,
                                  side="sell", client_order_id="leg-limit-1", order_type="limit"), NOW)
    return saved["position"], other, (replace(target, status=status, filled_quantity=sold), buy.legs[1])

def test_shares_a_leg_oversold_from_another_position_are_not_sold_again(conn, alerts):
    """Sell only the 4 shares left of the buy's 10 after its leg sold 10 while the position it's booked to held 4"""
    position, _, legs = leg_booked_elsewhere(conn, held_there=4, sold=10, status="filled")
    third = add_bracket(conn, add_strategy(conn, "third"), number=8)["buy"]
    process_update(conn, fill("alpaca-buy-8", 10, "5.00", "fill-8"), NOW)
    broker = FakeExitBroker(legs, positions={"AAPL": 14})

    close_first_position(conn, position, broker)

    assert (broker.sells(), order(conn, third).filled_quantity) == ([("AAPL", 4)], 10)

def test_close_cancels_its_buys_leg_booked_to_another_position(conn, alerts):
    """Cancel the buy's own target though its first fill went to another position, then sell all of its shares"""
    position, other, legs = leg_booked_elsewhere(conn, held_there=10, sold=4)
    broker = FakeExitBroker(legs, positions={"AAPL": 16})

    close_first_position(conn, position, broker)

    assert ([call[1] for call in broker.calls if call[0] == "cancel"], broker.sells()) == \
        (["alpaca-stop-1", "alpaca-limit-1"], [("AAPL", 10)])
    assert (get_open_position(conn, other)["shares_held"], len(trades(conn))) == (6, 3)

def test_shares_a_leg_sells_during_the_cancel_count_before_they_are_booked(conn, alerts):
    """Count the 6 shares the leg sold since its last booked fill: only 4 were left where it's booked"""
    position, _, legs = leg_booked_elsewhere(conn, held_there=8, sold=4)
    rest = replace(legs[0], status="filled", filled_quantity=10)
    broker = FakeExitBroker(legs, positions={"AAPL": 14}, polls={"alpaca-limit-1": [rest]})

    close_first_position(conn, position, broker)

    assert broker.sells() == [("AAPL", 8)]

@pytest.mark.parametrize("linked", [True, False])
def test_signal_sell_waiting_for_a_manual_sell_or_foreign_leg_is_retried(conn, alerts, linked):
    """Remember a close that has to wait for another sell, so the sweep retries it with its signal"""
    other = older_position(conn, shares=10)
    filled_buy_without_legs(conn)
    target_filled_as_manual(conn, shares=4)
    if linked:
        settle(conn, Alpaca(momentum_AAPL_buy_1=alpaca_buy()))
    watch = ExitWatch()

    result = close_position(get_open_position(conn, other), "signal", conn, FakeExitBroker(), now=NOW, watch=watch,
                            signal_id=7)

    assert (result.status, watch.reason(other), watch.signal_id(other)) == ("order_pending", "signal", 7)
    assert (watch.closing[other].touched, watch.unsaved_cancels) == (False, set())
