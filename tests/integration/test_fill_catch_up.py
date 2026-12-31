"""
test_fill_catch_up.py
Integration tests for fills.catch_up: missed fills, missed status changes and the retry pass
"""

#Standard Library
import json
from datetime import datetime, timedelta
from decimal import Decimal

#Third Party Libraries
import pytest

#Local Imports
from config.constants import CATCH_UP_HOLD_HOURS
from execution.broker import BrokerOrder, BrokerUnavailable
from fill_samples import (NOW, CommitCounter, add_bracket, add_strategy, fill, order, positions, trades)
from fills.catch_up import CatchUpResult, catch_up, catch_up_start, retry_unhandled
from fills.handler import Alert, process_update
from logger import ChangeLog, trades_log
from storage.fills import get_catch_up_time, save_broker_event, save_catch_up_time

class FakeBroker:
    """Stands in for AlpacaBroker: returns the given activities and orders, and records what was asked"""

    def __init__(self, activities=(), orders=None):
        self.activities = list(activities)
        self.orders = orders or {}
        self.asked_since = None

    def get_fill_activities(self, since):
        self.asked_since = since
        return self.activities

    def get_order(self, alpaca_order_id):
        return self.orders.get(alpaca_order_id)

def run(conn, broker, now=NOW, sent=None, **options) -> CatchUpResult:
    """Run catch_up with a fresh watch unless one is given, collecting every alert it sends in sent"""
    sent = [] if sent is None else sent
    options.setdefault("watch", ChangeLog(trades_log))
    options.setdefault("alert", lambda message: sent.append(Alert("critical", message)))
    return catch_up(conn, broker, now, send=sent.append, **options)

def activity(alpaca_order_id, fill_id, quantity=10, price="5.01", side="buy", cum=10, leaves=0,
             at="2026-11-02T14:31:04.000000Z", status="filled"):
    """Return a FILL activity as Alpaca's endpoint sends it"""
    return {"id": f"20261102093104000::{fill_id}", "activity_type": "FILL", "transaction_time": at, "type": "fill",
            "price": price, "qty": str(quantity), "side": side, "symbol": "AAPL", "leaves_qty": str(leaves),
            "order_id": alpaca_order_id, "cum_qty": str(cum), "order_status": status}

def broker_order(alpaca_order_id, status, order_type="stop", filled=0):
    """Return Alpaca's current version of an order as a lookup gives it"""
    return BrokerOrder(alpaca_order_id, f"coid-{alpaca_order_id}", "sell", order_type, "day", status, 10, filled,
                       None, Decimal("4.90"), None)

@pytest.fixture
def conn(bot_conn):
    """Return the test connection with its commits counted"""
    return CommitCounter(bot_conn)

@pytest.fixture
def strategy_id(bot_conn):
    """Return a new strategy's id"""
    return add_strategy(bot_conn)

def raw_events(conn, event_type):
    """Return the saved broker events of one type, oldest first"""
    return conn.execute("SELECT * FROM broker_events WHERE event_type = ? ORDER BY broker_event_id",
                        event_type).fetchall()

def test_first_catch_up_starts_at_new_york_midnight(conn):
    """Ask for today's fills from 00:00 New York (04:00 or 05:00 UTC) when nothing is saved yet"""

    start = catch_up_start(conn, datetime(2026, 11, 2, 15, 0))

    assert start == datetime(2026, 11, 2, 5, 0)

def test_later_catch_ups_start_before_the_newest_saved_event(conn, strategy_id):
    """Start 5 minutes before the newest saved event, so nothing near the edge is missed"""
    add_bracket(conn, strategy_id)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    start = catch_up_start(conn, NOW)

    assert start == datetime(2026, 11, 2, 14, 26, 4)

def test_catch_up_starts_before_the_last_one_that_finished(conn, strategy_id):
    """Start 5 minutes before the last finished catch-up, even when the stream saved newer events since"""
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 20), NOW)
    add_bracket(conn, strategy_id)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    assert catch_up_start(conn, NOW) == datetime(2026, 11, 2, 14, 15)

def test_catch_up_in_a_quiet_hour_still_starts_at_the_newest_event(conn, strategy_id):
    """Look back to the newest saved event when it's older than the last catch-up, so a late activity is found"""
    add_bracket(conn, strategy_id)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 59), NOW)

    assert catch_up_start(conn, NOW) == datetime(2026, 11, 2, 14, 26, 4)

def test_time_saved_by_a_clock_that_ran_ahead_hides_no_fill(conn):
    """Start from now, and save the right time again, when the saved time is later than now"""
    save_catch_up_time(conn, NOW + timedelta(hours=1), NOW + timedelta(hours=1))

    start = catch_up_start(conn, NOW)
    save_catch_up_time(conn, NOW, NOW)

    assert (start, get_catch_up_time(conn)) == (NOW - timedelta(minutes=5), NOW)

def test_gap_the_stream_slept_through_is_found_by_the_next_catch_up(conn, strategy_id):
    """Record a buy that filled during a 20-minute outage although the stream saved a newer event first"""
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 30), NOW)
    add_bracket(conn, strategy_id)
    add_bracket(conn, strategy_id, number=2)
    process_update(conn, fill("alpaca-buy-2", 10, Decimal("5.02"), "exec-buy-2", at="2026-11-02T14:50:00Z"), NOW)

    class SinceBroker(FakeBroker):
        def get_fill_activities(self, since):
            super().get_fill_activities(since)
            return [a for a in self.activities if a["transaction_time"] >= f"{since:%Y-%m-%dT%H:%M:%S}"]

    result = run(conn, SinceBroker([activity("alpaca-buy-1", "exec-buy-1")]), NOW)

    assert (result.fills, result.complete_to, len(positions(conn))) == (1, NOW, 2)

def test_catch_up_time_never_moves_back(conn):
    """Keep the newest time when an older one is saved after it"""
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 20), NOW)
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 10), NOW)
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 21), NOW)

    assert get_catch_up_time(conn) == datetime(2026, 11, 2, 14, 21)

def test_saved_part_share_fill_is_not_counted_as_retried_every_minute(conn):
    """Find nothing in a catch-up whose only unhandled fill is half a share an older version saved as a fill"""
    half = fill("alpaca-dashboard-1", Decimal("0.5"), Decimal("5.00"), "exec-1", quantity=Decimal("0.5"))
    save_broker_event(conn, event_type="fill", alpaca_order_id="alpaca-dashboard-1", client_order_id=None,
                      execution_id="exec-1", ticker="AAPL", event_at=half.event_at, raw_json=half.raw_json)

    result = run(conn, FakeBroker(), NOW)

    assert (result.found_anything, trades(conn)) == (False, [])

def test_order_that_cannot_be_read_never_stops_the_catch_up(conn, strategy_id):
    """Skip one order Alpaca answers unreadably, alert it, and still check the orders after it"""
    ids = add_bracket(conn, strategy_id)
    broker = FakeBroker(orders={"alpaca-stop-1": broker_order("alpaca-stop-1", "canceled")})
    answer = broker.get_order

    def get_order(alpaca_order_id):
        if alpaca_order_id == "alpaca-buy-1":
            raise TypeError("no quantity")
        return answer(alpaca_order_id)

    broker.get_order = get_order

    sent = []
    run(conn, broker, NOW, sent=sent)

    assert order(conn, ids["stop"]).status == "canceled"
    assert [a.kind for a in sent if "Couldn't read an order" in a.message] == ["critical"]

def test_missed_fill_is_saved_raw_and_handled_like_a_stream_fill(conn, strategy_id):
    """Record a fill the stream never sent: raw catch_up_fill row, trade and position"""
    add_bracket(conn, strategy_id)
    broker = FakeBroker(activities=[activity("alpaca-buy-1", "exec-buy-1")])

    result = run(conn, broker, NOW)

    assert (result.fills, len(raw_events(conn, "catch_up_fill"))) == (1, 1)
    assert (trades(conn)[0].alpaca_fill_id, positions(conn)[0].entry_quantity) == ("exec-buy-1", 10)

def test_missed_fill_saves_the_orders_price(conn, strategy_id):
    """Fill in orders.filled_price from the trade: an activity has no average price and the status sync skips filled orders"""
    ids = add_bracket(conn, strategy_id)

    run(conn, FakeBroker(activities=[activity("alpaca-buy-1", "exec-buy-1", price="5.01")]), NOW)

    assert order(conn, ids["buy"]).filled_price == Decimal("5.01")

def test_missed_partial_fills_save_the_average_price(conn, strategy_id):
    """Average the order's trades by shares: 4 @ 5.00 and 6 @ 5.10 is 5.06, even after the stream saved the first piece"""
    ids = add_bracket(conn, strategy_id)
    process_update(conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-buy-1", filled=4), NOW)
    broker = FakeBroker(activities=[activity("alpaca-buy-1", "exec-buy-2", quantity=6, price="5.10")])

    run(conn, broker, NOW)

    assert order(conn, ids["buy"]).filled_price == Decimal("5.06")

def test_fill_the_stream_already_saved_is_skipped(conn, strategy_id):
    """Skip an activity whose fill is already in broker_events, so nothing is saved twice"""
    add_bracket(conn, strategy_id)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)
    broker = FakeBroker(activities=[activity("alpaca-buy-1", "exec-buy-1")])

    result = run(conn, broker, NOW)

    assert (result.fills, raw_events(conn, "catch_up_fill"), len(trades(conn))) == (0, [], 1)

def test_missed_fills_are_handled_oldest_first(conn, strategy_id):
    """Handle the buy before the sell even if Alpaca lists them the other way"""
    ids = add_bracket(conn, strategy_id)
    broker = FakeBroker(activities=[
        activity("alpaca-stop-1", "exec-stop-1", price="4.90", side="sell", at="2026-11-02T14:45:00Z"),
        activity("alpaca-buy-1", "exec-buy-1", at="2026-11-02T14:31:04Z")])

    run(conn, broker, NOW)

    assert [t.side for t in trades(conn)] == ["buy", "sell"]
    assert (positions(conn)[0].status, positions(conn)[0].exit_reason) == ("closed", "stop_loss")
    assert order(conn, ids["stop"]).status == "filled"

def test_status_changed_while_away_is_saved_and_applied(conn, strategy_id):
    """Look up open orders and save a leg canceled while the stream wasn't listening"""
    ids = add_bracket(conn, strategy_id)
    broker = FakeBroker(orders={"alpaca-limit-1": broker_order("alpaca-limit-1", "canceled", "limit")})

    result = run(conn, broker, NOW)

    assert (result.status_changes, order(conn, ids["target"]).status) == (1, "canceled")
    assert raw_events(conn, "catch_up_status")[0].alpaca_order_id == "alpaca-limit-1"

def test_unchanged_orders_are_not_saved_again(conn, strategy_id):
    """Save nothing when Alpaca's status matches the row"""
    add_bracket(conn, strategy_id)
    broker = FakeBroker(orders={"alpaca-stop-1": broker_order("alpaca-stop-1", "held")})

    result = run(conn, broker, NOW)

    assert (result.found_anything, raw_events(conn, "catch_up_status")) == (False, [])

def test_waiting_fill_is_handled_once_its_order_row_exists(conn, strategy_id):
    """Retry a stream fill that arrived before its order row was saved, once the row is there"""
    early = datetime(2026, 11, 2, 14, 31, 10)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), early)
    add_bracket(conn, strategy_id)

    result = run(conn, FakeBroker(), NOW)

    assert (result.retried, len(trades(conn)), positions(conn)[0].strategy_id) == (1, 1, strategy_id)

def test_still_waiting_fill_is_not_counted_as_retried(conn):
    """Leave a fill that's still inside its wait for the next catch-up"""
    early = datetime(2026, 11, 2, 14, 31, 10)
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), early)

    result = run(conn, FakeBroker(), early)

    assert (result.retried, trades(conn)) == (0, [])

def test_unreadable_saved_fill_is_skipped_by_the_retry_pass(conn, strategy_id):
    """Skip a saved fill message that can't be read and still retry the readable ones"""
    add_bracket(conn, strategy_id)
    save_broker_event(conn, event_type="fill", alpaca_order_id=None, client_order_id=None, execution_id=None,
                      ticker=None, event_at=None, raw_json='{"event": "fill"}')
    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-1"), datetime(2026, 11, 2, 14, 31, 5),
                   wait_seconds=10 ** 6)

    results = retry_unhandled(conn, NOW)

    assert [r.outcome for r in results] == []
    assert len(trades(conn)) == 1

def test_fill_whose_stream_message_was_unreadable_is_recorded_from_the_activity(conn, strategy_id):
    """Record a fill whose stream message was saved unreadable: the catch-up doesn't count it as already seen"""
    add_bracket(conn, strategy_id)
    save_broker_event(conn, event_type="fill", alpaca_order_id=None, client_order_id=None, execution_id="exec-buy-1",
                      ticker=None, event_at=None, raw_json='{"event": "fill"}')

    run(conn, FakeBroker(activities=[activity("alpaca-buy-1", "exec-buy-1")]), NOW)

    assert len(trades(conn)) == 1

def test_retry_pass_goes_on_past_a_saved_fill_it_cant_read(conn, strategy_id):
    """Skip a saved fill whose message can't be read and still handle the next one"""
    add_bracket(conn, strategy_id)
    save_broker_event(conn, event_type="catch_up_fill", alpaca_order_id="alpaca-buy-1", client_order_id=None,
                      execution_id="garbled", ticker="AAPL", event_at=None, raw_json='{"garbled": true}')
    unhandled = fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-1")
    save_broker_event(conn, event_type=unhandled.event_type, alpaca_order_id=unhandled.alpaca_order_id,
                      client_order_id=unhandled.client_order_id, execution_id=unhandled.execution_id,
                      ticker=unhandled.ticker, event_at=unhandled.event_at, raw_json=unhandled.raw_json)

    results = retry_unhandled(conn, NOW)

    assert [r.outcome for r in results] == ["handled"]
    assert len(trades(conn)) == 1

@pytest.mark.parametrize("raw_json", ['{"garbled": true}', '"not a record"', None])
def test_retry_pass_goes_on_past_any_unreadable_saved_fill(conn, strategy_id, raw_json):
    """Skip a saved fill that can't be read and handle the next one"""
    add_bracket(conn, strategy_id)
    garbled_number = json.dumps(activity("alpaca-buy-1", "garbled", price="abc"))
    save_broker_event(conn, event_type="catch_up_fill", alpaca_order_id="alpaca-buy-1", client_order_id=None,
                      execution_id="garbled", ticker="AAPL", event_at=None, raw_json=raw_json or garbled_number)
    unhandled = fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-1")
    save_broker_event(conn, event_type=unhandled.event_type, alpaca_order_id=unhandled.alpaca_order_id,
                      client_order_id=unhandled.client_order_id, execution_id=unhandled.execution_id,
                      ticker=unhandled.ticker, event_at=unhandled.event_at, raw_json=unhandled.raw_json)

    results = retry_unhandled(conn, NOW)

    assert [r.outcome for r in results] == ["handled"]

def test_catch_up_goes_on_past_an_unreadable_activity(conn, strategy_id):
    """Skip an activity the catch-up can't read (the end-of-day audit records it) and still record the next fill"""
    add_bracket(conn, strategy_id)
    broken = {"id": "20261102093000000::broken", "activity_type": "FILL"}

    result = run(conn, FakeBroker(activities=[broken, activity("alpaca-buy-1", "exec-buy-1")]), NOW)

    assert (result.fills, len(trades(conn))) == (1, 1)

def unreadable(at="2026-11-02T14:40:00Z") -> dict:
    """Return a FILL activity with no price, at this time"""
    broken = {**activity("alpaca-buy-1", "broken"), "transaction_time": at}
    del broken["price"]
    return broken

@pytest.mark.parametrize("at, complete_to", [
    ("2026-11-02T14:40:00Z", datetime(2026, 11, 2, 14, 40)),
    ("not a time", datetime(2026, 11, 2, 14, 30)),
    ("2026-10-30T14:40:00Z", NOW - timedelta(hours=CATCH_UP_HOLD_HOURS)),
])
def test_unreadable_activity_holds_the_next_start_back(conn, at, complete_to):
    """Count as complete only up to the fill it couldn't read (the old start without its time), at most a day back"""
    save_catch_up_time(conn, datetime(2026, 11, 2, 14, 30), NOW)

    result = run(conn, FakeBroker(activities=[unreadable(at)]), NOW)

    assert result.complete_to == complete_to

def test_unreadable_activity_is_alerted_once_and_its_recovery_once(conn, strategy_id):
    """Alert a fill the catch-up can't read once, and once when it can be read and is recorded"""
    add_bracket(conn, strategy_id)
    watch, sent = ChangeLog(trades_log), []
    readable = activity("alpaca-buy-1", "broken")

    for found in ([unreadable()], [unreadable()], [readable], [readable]):
        run(conn, FakeBroker(activities=found), NOW, watch=watch, alert=sent.append)

    assert [("Couldn't read a fill" in text, "is cleared" in text) for text in sent] == [(True, False), (False, True)]
    assert len(trades(conn)) == 1

def test_unreadable_order_is_alerted_once_and_its_recovery_once(conn, strategy_id):
    """Alert an order the catch-up can't read once, once when it can again, and again if it breaks again"""
    add_bracket(conn, strategy_id, legs=False)
    watch, sent, broker = ChangeLog(trades_log), [], FakeBroker()
    answers = [TypeError("no quantity"), TypeError("no quantity"), None, TypeError("no quantity")]

    def get_order(alpaca_order_id):
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    broker.get_order = get_order

    for _ in range(4):
        run(conn, broker, NOW, watch=watch, alert=sent.append)

    assert ["Couldn't read an order for AAPL" in text for text in sent] == [True, False, True]

def test_alerts_are_sent_as_they_are_found(conn):
    """Send a manual trade's alert as soon as it's recorded, so it's out when a later lookup gets no answer"""
    broker, sent = FakeBroker(activities=[activity("alpaca-dashboard-1", "exec-1", cum=4, leaves=6, quantity=4,
                                                   status="partially_filled")]), []

    def get_order(alpaca_order_id):
        raise BrokerUnavailable("timeout")

    broker.get_order = get_order

    with pytest.raises(BrokerUnavailable):
        catch_up(conn, broker, NOW, watch=ChangeLog(trades_log), alert=[].append, send=sent.append)

    assert [alert.kind for alert in sent] == ["trades"]

OPTION = "AAPL261120C00150000"

def test_option_fill_is_kept_once_and_never_retried(conn):
    """Keep an option fill once: later catch-ups count it as seen and the retry pass skips it"""
    option = {**activity("alpaca-opt-1", "exec-opt", quantity=1, price="1.25"), "symbol": OPTION}
    broker = FakeBroker(activities=[option])

    first_sent, second_sent = [], []
    first = run(conn, broker, NOW, sent=first_sent)
    second = run(conn, broker, NOW, sent=second_sent)

    assert (first.fills, first.untracked, len(first_sent)) == (0, 1, 1)
    assert (second.untracked, second.retried, second_sent) == (0, 0, [])
    assert len(raw_events(conn, "untracked_catch_up_fill")) == 1

def test_part_shares_found_by_the_catch_up_add_up_to_whole_ones(conn):
    """Record 1 share from two missed fills of 0.75, read from Alpaca's activities"""
    halves = [activity("alpaca-dashboard-1", f"exec-{number}", quantity="0.75", cum=cum, leaves=leaves, status=status)
              for number, cum, leaves, status in ((1, "0.75", "0.75", "partially_filled"), (2, "1.5", "0", "filled"))]

    result = run(conn, FakeBroker(activities=halves), NOW)

    assert (result.untracked, result.fills, [trade.quantity for trade in trades(conn)]) == (1, 1, [1])
