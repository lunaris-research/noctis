"""
test_engine_answers.py
Integration tests for "order_answers": the cycle blocks buys while the saved orders may not match Alpaca
"""

#Standard Library
from dataclasses import replace
from datetime import datetime, timedelta

#Third Party Libraries
import pyodbc

#Local Imports
from cycle_samples import (ANSWER_DENIED, ANSWER_SQL, LOST, NOW, Alpha, CycleConnection, Notes, cancelled, criticals,
                           held_by_seller, inputs, priced, saved_signals, seen_before)
from engine import CycleState, run_cycle
from engine_samples import Buyer, FakeDataClient, Seller, TradingBroker
from execution.broker import BrokerUnavailable
from exit_samples import bracket_position
from fill_samples import fill
from fills import process_update
from risk_samples import add_strategy, as_admin

SOON, LATER = NOW + timedelta(seconds=30), NOW + timedelta(seconds=90)
"""Before and after an unanswered order is old enough to settle"""

CANCEL_SAVE = "UPDATE orders SET alpaca_order_id = COALESCE"
"""The statement that saves a cancelled leg's answer"""

def cycle(conn, broker, state, runnable, *, now=NOW, tickers=("AAPL",), sql="never runs", error=None, notes=None):
    """Run one cycle at now with fresh $3.00 prices, the connection failing on sql"""
    prices = FakeDataClient(*tickers, prices={ticker: 3.0 for ticker in tickers},
                            traded_at=now - timedelta(seconds=5))
    return run_cycle(inputs(CycleConnection(conn, sql, error), {s.NAME: s for s in runnable}, now=now, broker=broker,
                            data_client=prices, watchlist=tickers, notes=notes), state)

def unanswered_buy(conn, broker, state):
    """Send buyer's AAPL buy and fail to save Alpaca's answer, which leaves its row at "submitting" """
    for name in ("alpha", "buyer"):
        add_strategy(conn, name=name, mode="live")
    cycle(conn, broker, state, [Buyer()], sql=ANSWER_SQL, error=ANSWER_DENIED)

def test_unanswered_order_still_blocks_buys_after_a_restart(bot_conn):
    """Block buys from the database alone: a fresh cycle state knows nothing of the failed save"""
    broker = TradingBroker()
    unanswered_buy(bot_conn, broker, seen_before())
    restarted = seen_before()

    cycle(bot_conn, broker, restarted, [Alpha()], now=SOON, tickers=("MSFT",))

    assert ([buy[0] for buy in broker.buys()], restarted.failed_writes, saved_signals(bot_conn)[-1][5]) == \
        (["AAPL"], {"order_answers"}, "database_write_failed")

def test_buys_go_out_again_in_the_cycle_that_settles_the_unanswered_order(bot_conn):
    """Clear "order_answers" and buy once settling copied Alpaca's answer and legs, with no other order saved"""
    broker, state = TradingBroker(), seen_before()
    unanswered_buy(bot_conn, broker, state)

    cycle(bot_conn, broker, state, [Alpha()], now=LATER, tickers=("MSFT",))

    assert ([buy[0] for buy in broker.buys()], state.failed_writes) == (["AAPL", "MSFT"], set())

def test_another_orders_full_save_never_clears_an_unanswered_one(bot_conn):
    """Keep "order_answers" failing when a sell saves in full while the first buy's answer is still missing"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    add_strategy(bot_conn, name="buyer", mode="live")
    cycle(bot_conn, broker, state, [Buyer()], tickers=("MSFT",), sql=ANSWER_SQL, error=ANSWER_DENIED)

    cycle(bot_conn, broker, state, [Seller()], now=SOON)

    assert (broker.sells(), state.failed_writes) == ([("AAPL", 10)], {"order_answers"})

def test_buy_lost_with_the_connection_blocks_the_next_cycles_buys(bot_conn):
    """Block buys after the connection dropped right after a send, which no failed save recorded"""
    broker, state = TradingBroker(), seen_before()
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")
    cycle(bot_conn, broker, state, [Buyer()], sql=ANSWER_SQL, error=LOST)

    cycle(bot_conn, broker, state, [Alpha()], now=SOON, tickers=("MSFT",))

    assert ([buy[0] for buy in broker.buys()], state.failed_writes) == (["AAPL"], {"order_answers"})

def test_buy_with_missing_legs_blocks_buys_but_never_a_sell(bot_conn):
    """Skip buys and still send a sell while a position's legs can't be looked up"""
    sample = held_by_seller(bot_conn)
    other_id = add_strategy(bot_conn, name="other", mode="live")
    bracket_position(bot_conn, other_id, ticker="MSFT", number=2, opened_at=datetime(2026, 11, 25, 15, 0))
    as_admin(bot_conn, "DELETE FROM orders WHERE client_order_id IN ('exit-2-stop', 'exit-2-target')")
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10, "MSFT": 10}), seen_before()
    broker.lookup_error = BrokerUnavailable("timeout")

    cycle(bot_conn, broker, state, [Seller(), Buyer()], tickers=("AAPL", "TSLA"))

    assert (broker.sells(), broker.buys(), state.failed_writes) == ([("AAPL", 10)], [], {"order_answers"})

class LeglessBroker(TradingBroker):
    """TradingBroker whose bracket buys come back without their stop and target"""

    def submit_bracket_buy(self, *args):
        return replace(super().submit_bracket_buy(*args), legs=())

def test_buy_answered_without_legs_blocks_the_rest_of_its_cycles_buys(bot_conn):
    """Block the cycle's second buy once the first comes back with no stop or target, without calling it a failed save"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = LeglessBroker(), seen_before()

    cycle(bot_conn, broker, state, [Buyer()], tickers=("AAPL", "MSFT"))

    assert (len(broker.buys()), state.failed_writes, saved_signals(bot_conn)[-1][5]) == \
        (1, set(), "database_write_failed")

def test_check_that_cannot_read_the_orders_blocks_that_cycles_buys_only(bot_conn):
    """Block buys when the database can't say whether an order is unanswered, and buy again once it can"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")
    broker, state, notes = TradingBroker(), seen_before(), Notes()
    denied = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")

    cycle(bot_conn, broker, state, [Buyer()], notes=notes, error=denied,
          sql="SELECT o.order_id, o.client_order_id, o.[status], o.strategy_id")
    blocked = broker.buys()
    cycle(bot_conn, broker, state, [Alpha()], now=LATER, tickers=("MSFT",), notes=notes)

    assert (blocked, [buy[0] for buy in broker.buys()], state.failed_writes) == ([], ["MSFT"], set())
    assert [message for _, message in notes.sent if "saved orders" in message] == [
        "Part of the bot's cycle failed: comparing saved orders with Alpaca. Buying stopped; sells still work.",
        "This works again: comparing saved orders with Alpaca."]

def leftover(conn) -> TradingBroker:
    """Give "other" 10 AAPL since yesterday, which the sweep closes; return the broker that holds it"""
    other_id = add_strategy(conn, name="other", mode="live")
    sample = bracket_position(conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))
    add_strategy(conn, name="buyer", mode="live")
    return TradingBroker(sample["orders"], positions={"AAPL": 10})

def test_sweep_close_whose_cancels_cannot_be_saved_blocks_buys_until_they_are(bot_conn):
    """Keep "order_answers" failing after a sweep's unsaved cancels, and clear it once the retried close saved them"""
    broker, state = leftover(bot_conn), seen_before()
    cycle(bot_conn, broker, state, [], sql=CANCEL_SAVE, error=ANSWER_DENIED)

    cycle(bot_conn, broker, state, [], now=SOON, sql=CANCEL_SAVE, error=ANSWER_DENIED)
    still_failing = set(state.failed_writes)
    cycle(bot_conn, broker, state, [], now=SOON + timedelta(seconds=10))
    cycle(bot_conn, broker, state, [], now=SOON + timedelta(seconds=20))

    assert (still_failing, broker.sells(), state.failed_writes) == ({"order_answers"}, [("AAPL", 10)], set())

def test_signal_close_whose_cancels_cannot_be_saved_blocks_buys_until_they_are(bot_conn):
    """Keep "order_answers" failing after a signal sell's unsaved cancels until the sweep's retry saves them"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    cycle(bot_conn, broker, state, [Seller()], sql=CANCEL_SAVE, error=ANSWER_DENIED)

    cycle(bot_conn, broker, state, [], now=SOON)
    in_the_retry = set(state.failed_writes)
    cycle(bot_conn, broker, state, [], now=SOON + timedelta(seconds=10))

    assert (in_the_retry, broker.sells(), state.failed_writes) == ({"order_answers"}, [("AAPL", 10)], set())

def test_order_that_cannot_be_settled_is_alerted_once_and_counted_every_cycle(bot_conn, criticals):
    """Count a failing order as one error each cycle and alert it once, while the rest of the cycle runs"""
    broker, state = TradingBroker(), seen_before()
    unanswered_buy(bot_conn, broker, state)
    broker.lookup_error = ValueError("qty '1.5x'")
    criticals.clear()

    reports = [cycle(bot_conn, broker, state, [], now=LATER + timedelta(seconds=n)) for n in (0, 10)]

    assert [report.errors for report in reports] == [1, 1]
    assert len([message for message in criticals if "Couldn't check an order" in message]) == 1

class DropsMidCancel(TradingBroker):
    """TradingBroker that takes one cancel and then stops answering cancels, while down is set"""
    down = True

    def cancel_order(self, alpaca_order_id):
        if self.down and cancelled(self):
            raise BrokerUnavailable("timeout")
        super().cancel_order(alpaca_order_id)

def test_close_cut_off_between_its_cancels_blocks_buys_until_it_is_finished(bot_conn):
    """Block buys from the cycle Alpaca stopped answering mid-cancel until a retry saved every cancel"""
    held = leftover(bot_conn)
    broker, state = DropsMidCancel(held.orders.values(), positions={"AAPL": 10}), seen_before()
    cycle(bot_conn, broker, state, [Buyer()], tickers=("MSFT",))
    same_cycle = broker.buys()

    cycle(bot_conn, broker, state, [], now=SOON)
    next_cycle = set(state.failed_writes)
    broker.down = False
    cycle(bot_conn, broker, state, [], now=SOON + timedelta(seconds=10))
    cycle(bot_conn, broker, state, [], now=SOON + timedelta(seconds=20))

    assert (same_cycle, next_cycle, broker.sells(), state.failed_writes) == \
        ([], {"order_answers"}, [("AAPL", 10)], set())

def half_cancelled(conn, orders=()) -> tuple:
    """Leave other's MSFT position with one leg cancelled and one not; return (the broker, the cycle state)"""
    other_id = add_strategy(conn, name="other", mode="live")
    sample = bracket_position(conn, other_id, ticker="MSFT", number=2, opened_at=datetime(2026, 11, 24, 15, 0))
    broker = DropsMidCancel([*sample["orders"], *orders], positions={"AAPL": 10, "MSFT": 10})
    state = seen_before()
    cycle(conn, broker, state, [])
    return broker, state

def test_unfinished_cancels_alone_are_known_as_a_slow_cancel(bot_conn):
    """Mark the mismatch as cancels only, also after a restart, when a started close is all that's behind it"""
    broker, state = half_cancelled(bot_conn)
    restarted = seen_before()

    for running in (state, restarted):
        cycle(bot_conn, broker, running, [], now=SOON)

    assert [(s.failed_writes, s.failed_writes.cancels_only) for s in (state, restarted)] == \
        [({"order_answers"}, True)] * 2

def test_unanswered_order_beside_unfinished_cancels_is_no_slow_cancel(bot_conn):
    """Never call the mismatch cancels only while an order's answer is missing too"""
    first = TradingBroker()
    unanswered_buy(bot_conn, first, seen_before())
    broker, state = half_cancelled(bot_conn, orders=first.orders.values())

    cycle(bot_conn, broker, state, [], now=SOON)

    assert (state.failed_writes, state.failed_writes.cancels_only) == ({"order_answers"}, False)

def test_answer_lost_in_the_same_cycle_as_a_slow_cancel_is_no_slow_cancel(bot_conn):
    """Stop calling the mismatch cancels only once a signal close's answers couldn't be saved later in the cycle"""
    sample = held_by_seller(bot_conn)
    broker, state = half_cancelled(bot_conn, orders=sample["orders"])
    broker.down = False

    cycle(bot_conn, broker, state, [Seller()], now=SOON, sql=ANSWER_SQL, error=ANSWER_DENIED)

    assert (state.failed_writes, state.failed_writes.cancels_only) == ({"order_answers"}, False)

def test_close_cut_off_between_its_cancels_still_blocks_buys_after_a_restart(bot_conn):
    """Block buys from the database alone after a restart mid-cancel, and clear it once every cancel is saved"""
    held = leftover(bot_conn)
    broker = DropsMidCancel(held.orders.values(), positions={"AAPL": 10})
    cycle(bot_conn, broker, seen_before(), [])
    restarted = seen_before()

    cycle(bot_conn, broker, restarted, [Buyer()], now=SOON, tickers=("MSFT",))
    after_restart = (broker.buys(), set(restarted.failed_writes))
    broker.down = False
    cycle(bot_conn, broker, restarted, [], now=SOON + timedelta(seconds=10))
    cycle(bot_conn, broker, restarted, [], now=SOON + timedelta(seconds=20))

    assert after_restart == ([], {"order_answers"})
    assert (broker.sells(), restarted.failed_writes) == ([("AAPL", 10)], set())

def test_signal_close_cut_off_between_its_cancels_blocks_that_cycles_buys(bot_conn):
    """Skip the cycle's buys after a signal sell whose cancels Alpaca only half answered"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = DropsMidCancel(sample["orders"], positions={"AAPL": 10})

    cycle(bot_conn, broker, seen_before(), [Seller(), Buyer()], tickers=("AAPL", "MSFT"))

    assert (broker.sells(), broker.buys()) == ([], [])

def test_position_that_closes_with_unsaved_cancels_stops_blocking_buys(bot_conn):
    """Clear "order_answers" once the position is closed by a fill, though its cancels were never saved here"""
    broker, state = leftover(bot_conn), seen_before()
    cycle(bot_conn, broker, state, [], sql=CANCEL_SAVE, error=ANSWER_DENIED)
    target = fill("target-1", 10, "5.20", "target-fill", side="sell", order_type="limit", client_order_id="exit-1-target")
    process_update(CycleConnection(bot_conn), target, datetime(2026, 11, 25, 15, 16))

    for seconds in (30, 40):
        cycle(bot_conn, broker, state, [], now=NOW + timedelta(seconds=seconds))

    assert (broker.sells(), state.failed_writes) == ([], set())

def test_fallback_sell_cut_off_between_its_cancels_blocks_that_cycles_buys(bot_conn, monkeypatch):
    """Skip the cycle's buys when the sell that Alpaca only half cancelled went out without its review"""
    import engine.review
    real = engine.review.review_order

    def sells_break(request, *args, **kwargs):
        if request.signal.side == "sell":
            raise RuntimeError("boom")
        return real(request, *args, **kwargs)

    monkeypatch.setattr("engine.review.review_order", sells_break)
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = DropsMidCancel(sample["orders"], positions={"AAPL": 10})

    cycle(bot_conn, broker, seen_before(), [Seller(), Buyer()], tickers=("AAPL", "MSFT"))

    assert (len(cancelled(broker)), broker.sells(), broker.buys()) == (1, [], [])

def test_sweep_that_breaks_after_a_cancel_blocks_that_cycles_buys(bot_conn, monkeypatch):
    """Skip the cycle's buys when the whole sweep step failed with a close's cancels not saved"""
    def breaks_after_a_cancel(*args, **kwargs):
        state.exit_watch.start(1, "end_of_day", NOW)
        state.exit_watch.touch(1)
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.run_exits", breaks_after_a_cancel)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()

    cycle(bot_conn, broker, state, [Buyer()])

    assert (state.exit_watch.unsaved_cancels, broker.buys()) == ({1}, [])
