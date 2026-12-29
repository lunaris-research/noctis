"""
test_exit_close.py
Integration tests for exits.close_position: a FakeExitBroker stands in for Alpaca, rows go to noctis_test
"""

#Standard Library
from datetime import timedelta
from decimal import Decimal

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from execution import AnswerNotSaved
from execution.broker import OrderRejected
from exits import ExitWatch, ShareBook, close_position
from exit_samples import (MIDDAY, CommitCounter, FakeExitBroker, add_strategy, alpaca_unavailable,
                          bracket_position, leg, order_rows, sell_rows)
from fill_samples import FailingConnection, StatementLog
from risk_samples import add_signal
from storage.exits import get_unfinished_cancels
from storage.orders import insert_order

CANCEL_SAVE = "UPDATE orders SET alpaca_order_id = COALESCE"

@pytest.fixture
def conn(bot_conn):
    """The bot connection, with commits counted instead of made"""
    return CommitCounter(bot_conn)

@pytest.fixture
def alerts(capture_critical):
    """Capture Discord critical alerts instead of sending them"""
    return capture_critical("exits.close", "execution.orders")

def close(conn, broker, sample, exit_reason="signal", sleeps=None, now=MIDDAY, **options):
    """Call close_position at midday, or at now, with no real waiting"""
    options.setdefault("watch", ExitWatch())
    return close_position(sample["position"], exit_reason, conn, broker, now=now,
                          sleep=(sleeps if sleeps is not None else []).append, **options)

def test_close_cancels_both_legs_then_sells_every_share(conn, alerts):
    """Cancel the stop and target, then sell all 10 shares with the exit reason and position on the sell"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    result = close(conn, broker, sample)

    assert (result.status, result.quantity) == ("sent", 10)
    assert ("cancel", "stop-1") in broker.calls and ("cancel", "target-1") in broker.calls
    assert broker.sells() == [("AAPL", 10)]
    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert (sell.exit_reason, sell.requested_quantity, sell.time_in_force) == ("signal", 10, "day")

def test_signal_sell_carries_its_signal_id(conn, alerts):
    """Save the signal's id on a signal sell, so the sell's outcome joins to the signal that asked for it"""
    strategy_id = add_strategy(conn)
    sample = bracket_position(conn, strategy_id)
    signal_id = add_signal(conn, strategy_id, MIDDAY)

    close(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), sample, signal_id=signal_id)

    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert sell.signal_id == signal_id

def test_close_saves_the_cancelled_legs(conn, alerts):
    """Save each leg's canceled status, so a restart sees the close was started"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    close(conn, broker, sample)

    legs = [row for row in order_rows(conn, sample["position"]["position_id"]) if row.parent_order_id is not None]
    assert {row.status for row in legs} == {"canceled"}

def test_cancels_that_cannot_be_saved_raise_answer_not_saved_and_sell_nothing(bot_conn, alerts):
    """Raise AnswerNotSaved and sell nothing when the cancelled legs' answers can't be saved"""
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    with pytest.raises(AnswerNotSaved):
        close(FailingConnection(bot_conn, CANCEL_SAVE, denied), broker, sample)

    assert sell_rows(bot_conn, sample["position"]["position_id"]) == []

def test_cancels_whose_save_loses_the_connection_raise_the_connection_error(bot_conn, alerts):
    """Raise a connection lost while saving the cancels as it is, never AnswerNotSaved, so the sweep stops"""
    lost = pyodbc.OperationalError("08S01", "Communication link failure")
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    with pytest.raises(pyodbc.OperationalError) as raised:
        close(FailingConnection(bot_conn, CANCEL_SAVE, lost), broker, sample)

    assert isinstance(raised.value, AnswerNotSaved) is False

def test_close_cancels_before_selling(conn, alerts):
    """Send the sell only after both legs were cancelled, since they reserve the shares"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    close(conn, broker, sample)

    kinds = [call[0] for call in broker.calls]
    assert kinds.index("sell") > max(i for i, kind in enumerate(kinds) if kind == "cancel")

def test_stop_partly_filled_during_cancel_sells_only_the_rest(conn, alerts):
    """Sell 6 when the stop sold 4 before its cancel landed, even though the database still says 10"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 6},
                            polls={"stop-1": [leg(sample, "stop", "canceled", filled=4)]})

    result = close(conn, broker, sample)

    assert (result.status, result.quantity) == ("sent", 6)
    assert broker.sells() == [("AAPL", 6)]

def test_stop_filled_during_cancel_sells_nothing(conn, alerts):
    """Send no sell when the stop sold everything while the bot was cancelling it"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={},
                            polls={"stop-1": [leg(sample, "stop", "filled", filled=10)]})

    result = close(conn, broker, sample)

    assert result.status == "nothing_to_sell"
    assert broker.sells() == []

def test_refused_cancel_reads_the_final_status(conn, alerts):
    """Treat "not cancelable" as the race already over and sell by the leg's final fill"""
    sample = bracket_position(conn, add_strategy(conn))
    orders = [o if o.alpaca_order_id != "target-1" else leg(sample, "target", "filled", filled=10)
              for o in sample["orders"]]
    broker = FakeExitBroker(orders, positions={})

    result = close(conn, broker, sample)

    assert result.status == "nothing_to_sell"

def test_slow_cancel_waits_then_sells(conn, alerts):
    """Read the stop every second while it's pending_cancel and sell once it's canceled"""
    sample = bracket_position(conn, add_strategy(conn))
    pending = leg(sample, "stop", "pending_cancel")
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10},
                            polls={"stop-1": [pending, pending, leg(sample, "stop", "canceled")]})
    sleeps = []

    result = close(conn, broker, sample, sleeps=sleeps)

    assert result.status == "sent"
    assert sleeps == [1, 1]

def test_cancel_not_final_after_the_wait_sells_nothing(conn, alerts):
    """Send no sell while a leg is still pending_cancel after the whole wait"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10},
                            polls={"stop-1": [leg(sample, "stop", "pending_cancel")]})
    sleeps = []

    result = close(conn, broker, sample, sleeps=sleeps, wait_seconds=10)

    assert result.status == "cancel_pending"
    assert broker.sells() == []
    assert len(sleeps) == 10

def test_two_strategies_in_one_ticker_each_sell_their_own_shares(conn, alerts):
    """Sell 20 for B (its stop sold 30, not booked yet) and 50 for A, whichever closes first"""
    first = bracket_position(conn, add_strategy(conn, "alpha"), shares=50, number=1)
    second = bracket_position(conn, add_strategy(conn, "beta"), shares=50, number=2)
    broker = FakeExitBroker(first["orders"] + second["orders"], positions={"AAPL": 70},
                            polls={"stop-2": [leg(second, "stop", "canceled", filled=30)]})
    book = ShareBook(broker)

    b = close(conn, broker, second, book=book)
    a = close(conn, broker, first, book=book)

    assert (b.quantity, a.quantity) == (20, 50)
    assert book.available("AAPL") == 0

def test_alpaca_holding_less_caps_the_sell(conn, alerts):
    """Sell no more than Alpaca holds, so a stale count can never open a short"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 7})

    result = close(conn, broker, sample)

    assert result.quantity == 7

def test_alpaca_short_sells_nothing_keeps_the_exit_orders_and_alerts(conn, alerts):
    """Send no sell and alert critical on a negative share count at Alpaca, keeping the stop and target"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": -5})

    result = close(conn, broker, sample)

    assert result.status == "short"
    assert [call for call in broker.calls if call[0] in ("sell", "cancel")] == []
    assert "short" in alerts[0]

def test_sell_already_out_does_nothing(conn, alerts):
    """Leave the position alone while an earlier sell for it is still at Alpaca"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    close(conn, broker, sample)
    broker.calls.clear()

    result = close(conn, broker, sample)

    assert result.status == "order_pending"
    assert broker.calls == []

def test_alpaca_down_during_cancel_sells_nothing(conn, alerts):
    """Send no sell when the cancel gets no answer"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, cancel_error=alpaca_unavailable())

    result = close(conn, broker, sample)

    assert result.status == "broker_unavailable"
    assert broker.sells() == []

def test_no_share_counts_sells_nothing_and_keeps_the_exit_orders(conn, alerts):
    """Never sell blind: no sell when Alpaca's positions can't be read, and the stop and target stay working"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions_error=alpaca_unavailable())

    result = close(conn, broker, sample)

    assert result.status == "broker_unavailable"
    assert [call for call in broker.calls if call[0] in ("sell", "cancel")] == []

def test_spent_ticker_is_left_alone_for_the_next_sweep(conn, alerts):
    """Leave a spent ticker's position untouched, its close started in the watch for the next sweep"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    book, watch = ShareBook(broker), ExitWatch()
    book.sending("AAPL")

    result = close(conn, broker, sample, book=book, watch=watch)

    assert (result.status, broker.calls) == ("spent", [])
    assert watch.reason(sample["position"]["position_id"]) == "signal"

def test_rejected_sell_keeps_the_share_count(conn, alerts):
    """Leave the running count alone when Alpaca rejects the sell, since no shares left"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, sell_error=OrderRejected("asset AAPL is halted"))
    book = ShareBook(broker)

    result = close(conn, broker, sample, book=book)

    assert (result.status, result.detail) == ("rejected", "asset AAPL is halted")
    assert book.available("AAPL") == 10

def test_price_given_is_saved_as_request_price(conn, alerts):
    """Save the latest price on the sell, or the entry price when none is given"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    close(conn, broker, sample, price=Decimal("5.37"))

    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert sell.request_price == Decimal("5.37")

def test_close_starts_the_watch_clock(conn, alerts):
    """Record the position, its reason and the time in the watch"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    watch = ExitWatch()

    close(conn, broker, sample, watch=watch)

    assert watch.closing[sample["position"]["position_id"]].since == MIDDAY
    assert watch.reason(sample["position"]["position_id"]) == "signal"

def test_cancel_alpaca_has_no_answer_for_stays_unsaved(conn, alerts):
    """Keep a position's cancels unsaved while Alpaca can't find one of its legs, and finish once it can"""
    sample = bracket_position(conn, add_strategy(conn))
    broker, watch = FakeExitBroker(sample["orders"], positions={"AAPL": 10}), ExitWatch()
    position_id, target = sample["position"]["position_id"], broker.orders["target-1"]
    broker.polls = {"target-1": [None]}

    result = close(conn, broker, sample, watch=watch)
    unsaved = set(watch.unsaved_cancels)
    broker.polls = {}
    broker.orders["target-1"] = target
    close(conn, broker, sample, watch=watch)

    assert (result.status, unsaved) == ("cancel_pending", {position_id})
    assert (broker.sells(), watch.unsaved_cancels) == ([("AAPL", 10)], set())

START_SAVE = "UPDATE positions SET closing_started_at"
START_DENIED = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'positions'")
LOCK_TIMEOUT = pyodbc.ProgrammingError("42000", "[SQL Server]Lock request time out period exceeded. (1222)")
CLOSE_ROWS_CHECK = "SELECT 1 FROM positions WITH (READCOMMITTEDLOCK)"

def saved_start(conn, sample) -> tuple:
    """Return the saved start of a sample position's close: (time, reason, signal_id)"""
    return tuple(conn.execute("SELECT closing_started_at, closing_reason, closing_signal_id FROM positions "
                              "WHERE position_id = ?", sample["position"]["position_id"]).fetchone())

class StartSeenByCancels(FakeExitBroker):
    """FakeExitBroker that notes, at each cancel, the commits made so far and the close's saved start"""

    def __init__(self, conn, sample):
        super().__init__(sample["orders"], positions={"AAPL": 10})
        self.conn, self.sample, self.seen = conn, sample, []

    def cancel_order(self, alpaca_order_id):
        self.seen.append((self.conn.commits, saved_start(self.conn, self.sample)))
        super().cancel_order(alpaca_order_id)

def test_close_saves_its_start_before_the_first_cancel(conn, alerts):
    """Commit when, why and for which signal the close started before any order is cancelled"""
    strategy_id = add_strategy(conn)
    sample, signal_id = bracket_position(conn, strategy_id), add_signal(conn, strategy_id, MIDDAY)
    broker = StartSeenByCancels(conn, sample)

    close(conn, broker, sample, signal_id=signal_id)

    assert broker.seen[0] == (1, (MIDDAY, "signal", signal_id))

def test_close_that_waited_saves_when_it_first_started(conn, alerts):
    """Save the watch's start time, not the retry's, for a close that first had to wait for Alpaca"""
    sample, watch = bracket_position(conn, add_strategy(conn)), ExitWatch()
    watch.start(sample["position"]["position_id"], "end_of_day", MIDDAY - timedelta(minutes=2))

    close(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), sample, "end_of_day", watch=watch)

    assert saved_start(conn, sample) == (MIDDAY - timedelta(minutes=2), "end_of_day", None)

@pytest.mark.parametrize("broker_options", [{"positions_error": alpaca_unavailable()}, {"positions": {"AAPL": -5}}])
def test_close_that_touched_nothing_saves_no_start(conn, alerts, broker_options):
    """Save no start when nothing was cancelled (no share count, a short): the stop and target still work"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], **broker_options)

    close(conn, broker, sample, watch=ExitWatch())

    assert (saved_start(conn, sample), [call for call in broker.calls if call[0] == "cancel"]) == (
        (None, None, None), [])

def starts_alerted(alerts) -> list:
    """Return the alerts about a close's start"""
    return [alert for alert in alerts if "start of closing" in alert]

@pytest.mark.parametrize("error", [START_DENIED, TypeError("boom")])
def test_start_that_cannot_be_saved_never_stops_the_sell(bot_conn, alerts, error):
    """Roll back, alert and still sell every share when the close's start can't be saved"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    position_id, broker = sample["position"]["position_id"], FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    failing = FailingConnection(bot_conn, START_SAVE, error)

    result = close(failing, broker, sample, watch=ExitWatch())

    assert (result.status, broker.sells(), failing.rollbacks) == ("sent", [("AAPL", 10)], 1)
    assert starts_alerted(alerts) == [
        f"The start of closing position {position_id} (momentum AAPL, signal) couldn't be saved: "
        f"{type(error).__name__}: {error}. The bot still tries to sell it. Check Alpaca before restarting: until its "
        "sell is saved, a restart forgets this close.",
        f"The start of closing position {position_id} no longer matters: its sell is saved, so a restart finds this "
        "close."]

@pytest.mark.parametrize("statement", [START_SAVE, CLOSE_ROWS_CHECK])
def test_locked_row_stops_the_close_before_anything_is_cancelled(bot_conn, alerts, statement):
    """Raise before any cancel when a row the close writes is held by another connection, so the stop keeps working"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    failing = FailingConnection(bot_conn, statement, LOCK_TIMEOUT)

    with pytest.raises(pyodbc.ProgrammingError):
        close(failing, broker, sample, watch=ExitWatch())

    assert ([call for call in broker.calls if call[0] in ("cancel", "sell")], starts_alerted(alerts)) == ([], [])

def test_close_checks_its_rows_before_the_first_cancel(bot_conn):
    """Check the position, strategy, ticker and working order rows with a locking read before cancelling anything"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    log = StatementLog(bot_conn)

    close(log, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), sample, watch=ExitWatch())

    checked = next(i for i, sql in enumerate(log.statements) if sql.startswith(CLOSE_ROWS_CHECK))
    cancel_saved = next(i for i, sql in enumerate(log.statements) if sql.startswith(CANCEL_SAVE))
    assert checked < cancel_saved

def test_start_that_keeps_failing_alerts_once_and_once_when_it_saves(bot_conn, alerts):
    """Alert a close's unsaved start on its first try only, and once when a later try saves it"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    position_id, broker = sample["position"]["position_id"], FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}
    failing = FailingConnection(bot_conn, START_SAVE, START_DENIED)

    for conn in (failing, failing, CommitCounter(bot_conn), CommitCounter(bot_conn)):
        close(conn, broker, sample, watch=watch)

    assert len(starts_alerted(alerts)) == 2
    assert starts_alerted(alerts)[1] == (f"The start of closing position {position_id} (momentum AAPL, signal) is "
                                         "saved now; a restart no longer forgets this close.")

def test_unsaved_start_stops_mattering_once_the_sell_is_found_still_out(bot_conn, alerts):
    """End the unsaved start's alert when a retry finds the sell row of a close whose answer never saved"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    failing = FailingConnection(bot_conn, START_SAVE, START_DENIED)
    broker.submit_market_sell = lambda *args: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        close(failing, broker, sample, watch=watch)

    result = close(failing, broker, sample, watch=watch)

    assert (result.status, watch.unsaved_starts.failing, len(starts_alerted(alerts))) == ("order_pending", set(), 2)

def test_saved_start_is_not_saved_again_by_a_retry(bot_conn, alerts):
    """Save a close's start once: a retry that couldn't save it again never calls the saved one forgotten"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}
    close(CommitCounter(bot_conn), broker, sample, watch=watch)

    close(FailingConnection(bot_conn, START_SAVE, START_DENIED), broker, sample, watch=watch)

    assert (starts_alerted(alerts), watch.unsaved_starts.failing) == ([], set())

def test_newer_signal_that_cannot_be_saved_never_calls_the_saved_start_forgotten(bot_conn, alerts):
    """Stay quiet when only a newer signal's id couldn't be saved: a restart still finds the close"""
    strategy_id = add_strategy(bot_conn)
    sample, watch = bracket_position(bot_conn, strategy_id), ExitWatch()
    first, newer = add_signal(bot_conn, strategy_id, MIDDAY), add_signal(bot_conn, strategy_id, MIDDAY)
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}
    close(CommitCounter(bot_conn), broker, sample, watch=watch, signal_id=first)

    close(FailingConnection(bot_conn, START_SAVE, START_DENIED), broker, sample, watch=watch, signal_id=newer)

    assert (starts_alerted(alerts), saved_start(bot_conn, sample)[2]) == ([], first)

def test_newer_signal_is_saved_while_the_sell_is_still_out(conn, alerts):
    """Save a newer signal on a started close even while its sell is out, so a restart retries with that signal"""
    strategy_id, watch = add_strategy(conn), ExitWatch()
    sample = bracket_position(conn, strategy_id)
    first, newer = add_signal(conn, strategy_id, MIDDAY), add_signal(conn, strategy_id, MIDDAY)
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    close(conn, broker, sample, watch=watch, signal_id=first)

    result = close(conn, broker, sample, watch=watch, signal_id=newer)

    assert (result.status, saved_start(conn, sample)) == ("order_pending", (MIDDAY, "signal", newer))

def test_start_of_a_position_closed_meanwhile_is_never_called_saved(bot_conn, alerts):
    """Send no "saved now" alert when the retry found the position closed, so nothing was written"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}
    close(FailingConnection(bot_conn, START_SAVE, START_DENIED), broker, sample, watch=watch)
    bot_conn.execute("UPDATE positions SET [status] = 'closed', closed_at = ?, exit_reason = 'stop_loss' "
                     "WHERE position_id = ?", MIDDAY, sample["position"]["position_id"])

    close(CommitCounter(bot_conn), broker, sample, watch=watch)

    assert [alert for alert in starts_alerted(alerts) if "saved now" in alert] == []

class DeadConnection(FailingConnection):
    """A FailingConnection whose rollback fails too, as on a connection that's gone"""

    def rollback(self):
        raise pyodbc.OperationalError("08S01", "Communication link failure")

def test_start_that_cannot_even_be_rolled_back_cancels_nothing(bot_conn, alerts):
    """Stop with the stop and target untouched when the rollback fails: the connection is gone, whatever the error"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    killed = pyodbc.Error("HY000", "the session is in the kill state")

    with pytest.raises(pyodbc.Error, match="kill state"):
        close(DeadConnection(bot_conn, START_SAVE, killed), broker, sample, watch=watch)

    assert [call for call in broker.calls if call[0] in ("cancel", "sell")] == []
    assert watch.unsaved_cancels == set()

def test_first_cancel_without_an_answer_keeps_the_saved_start(conn, alerts):
    """Keep the saved start and block buys when Alpaca stops answering at the very first cancel"""
    sample, watch = bracket_position(conn, add_strategy(conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, cancel_error=alpaca_unavailable())

    result = close(conn, broker, sample, watch=watch)

    assert (result.status, saved_start(conn, sample)) == ("broker_unavailable", (MIDDAY, "signal", None))
    assert watch.unsaved_cancels == {sample["position"]["position_id"]}

def test_slow_cancel_blocks_buys_from_its_own_cycle(conn, alerts):
    """Keep a close's cancels unsettled while a leg isn't final, the same rule the database check uses"""
    sample, watch = bracket_position(conn, add_strategy(conn)), ExitWatch()
    position_id, broker = sample["position"]["position_id"], FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}

    result = close(conn, broker, sample, watch=watch)
    slow = set(watch.unsaved_cancels)
    broker.polls = {"target-1": [leg(sample, "target", "canceled")]}
    close(conn, broker, sample, watch=watch)

    assert (result.status, slow, watch.unsaved_cancels) == ("cancel_pending", {position_id}, set())

def target_row(conn, sample):
    """Return the saved row of a sample position's target leg"""
    return next(row for row in order_rows(conn, sample["position"]["position_id"]) if row.alpaca_order_id == "target-1")

def gone_alerts(alerts) -> list:
    """Return the alerts about orders Alpaca has no record of"""
    return [alert for alert in alerts if "Alpaca has no order" in alert]

def close_with_the_target_missing(conn, sample=None, **broker_options) -> tuple:
    """Try one close at midday whose target Alpaca has no record of; return (sample, broker, watch)"""
    sample, watch = sample or bracket_position(conn, add_strategy(conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, polls={"target-1": [None]}, **broker_options)
    close(conn, broker, sample, watch=watch)
    return sample, broker, watch

@pytest.mark.parametrize("minutes, status, sold", [(2, "cancel_pending", []), (3, "sent", [("AAPL", 10)])])
def test_leg_alpaca_keeps_not_having_stops_holding_the_close(conn, alerts, minutes, status, sold):
    """Save a leg as not_sent once Alpaca has had no record of it for 3 minutes, alert it, and sell"""
    sample, broker, watch = close_with_the_target_missing(conn)

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=minutes))

    assert (result.status, broker.sells()) == (status, sold)
    assert (target_row(conn, sample).status, len(gone_alerts(alerts))) == (("not_sent", 1) if sold else ("new", 0))

def test_old_close_never_gives_up_an_order_it_just_failed_to_find(conn, alerts):
    """Keep waiting for a leg missed for the first time, however long ago the close started (a restart, an outage)"""
    sample, watch = bracket_position(conn, add_strategy(conn)), ExitWatch()
    watch.restore(sample["position"]["position_id"], "signal", MIDDAY - timedelta(hours=1), None)
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, polls={"target-1": [None]})

    result = close(conn, broker, sample, watch=watch)

    assert (result.status, broker.sells(), target_row(conn, sample).status) == ("cancel_pending", [], "new")

@pytest.mark.parametrize("between", ["found", "outage"])
def test_only_three_minutes_in_a_row_without_an_order_give_it_up(conn, alerts, between):
    """Count again from the start when Alpaca showed the leg, or didn't answer at all, in between"""
    sample, broker, watch = close_with_the_target_missing(conn)
    if between == "found":
        broker.polls = {"target-1": [leg(sample, "target", "pending_cancel")]}
    else:
        broker.cancel_error = alpaca_unavailable()
    close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=2))
    broker.cancel_error, broker.polls = None, {"target-1": [None]}

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=4))

    assert (result.status, broker.sells()) == ("cancel_pending", [])

def test_leg_given_up_that_comes_back_is_cancelled_before_the_next_sell(conn, alerts):
    """Look an order given up on up again at each try, so a live target never works beside the sell"""
    sample, broker, watch = close_with_the_target_missing(conn)
    broker.sell_error = OrderRejected("insufficient qty available for order")
    refused = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=3))
    broker.sell_error, broker.polls, broker.calls = None, {}, []
    broker.orders["target-1"] = leg(sample, "target", "new")

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=4))

    kinds = [call[:2] for call in broker.calls if call[0] in ("cancel", "sell")]
    assert (refused.status, result.status, kinds) == ("rejected", "sent", [("cancel", "target-1"), ("sell", "AAPL")])
    assert target_row(conn, sample).status == "canceled"
    assert len([alert for alert in alerts if "Alpaca has order exit-1-target after all" in alert]) == 1

def test_partly_filled_leg_that_goes_missing_keeps_its_fills_and_stops_blocking_buys(conn, alerts):
    """Sell only what a missing leg left, keep its 4 filled shares on the row and end its buy block"""
    sample = bracket_position(conn, add_strategy(conn))
    conn.execute("UPDATE orders SET [status] = 'partially_filled', filled_quantity = 4 "
                 "WHERE alpaca_order_id = 'target-1'")
    sample, broker, watch = close_with_the_target_missing(conn, sample)
    blocking = get_unfinished_cancels(conn)

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=3))

    row = target_row(conn, sample)
    assert (result.status, broker.sells(), row.status, row.filled_quantity) == ("sent", [("AAPL", 6)], "not_sent", 4)
    assert (blocking, get_unfinished_cancels(conn)) == (["exit-1-target"], [])
    assert "4 of its shares had filled" in gone_alerts(alerts)[0]

def test_two_legs_that_go_missing_are_both_given_up(conn, alerts):
    """Save and alert each missing leg, and sell once none is left"""
    sample, watch = bracket_position(conn, add_strategy(conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, polls={"target-1": [None], "stop-1": [None]})
    close(conn, broker, sample, watch=watch)

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=3))

    assert (result.status, broker.sells(), len(gone_alerts(alerts))) == ("sent", [("AAPL", 10)], 2)

def test_missing_leg_the_stream_just_updated_is_not_given_up(conn, alerts):
    """Wait another minute when the leg's row changed between reading it and giving it up"""
    sample, broker, watch = close_with_the_target_missing(conn)
    read = broker.get_order

    def get_order(alpaca_order_id):
        conn.execute("UPDATE orders SET [status] = 'pending_cancel' WHERE alpaca_order_id = 'target-1'")
        return read(alpaca_order_id)

    broker.get_order = get_order

    result = close(conn, broker, sample, watch=watch, now=MIDDAY + timedelta(minutes=3))

    assert (result.status, broker.sells(), gone_alerts(alerts)) == ("cancel_pending", [], [])

def test_give_up_that_cannot_be_saved_raises_answer_not_saved_and_sells_nothing(bot_conn, alerts):
    """Sell nothing and alert nothing when a missing leg couldn't be saved as not_sent"""
    sample, broker, watch = close_with_the_target_missing(CommitCounter(bot_conn))
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")

    with pytest.raises(AnswerNotSaved):
        close(FailingConnection(bot_conn, "UPDATE orders SET [status] = 'not_sent'", denied), broker, sample,
              watch=watch, now=MIDDAY + timedelta(minutes=3))

    assert (broker.sells(), gone_alerts(alerts)) == ([], [])

def test_manual_sell_never_ends_the_unsaved_start_alert(bot_conn, alerts):
    """Keep the unsaved start open while only a manual sell is out: a restart doesn't find the close by that"""
    strategy_id = add_strategy(bot_conn)
    sample, watch = bracket_position(bot_conn, strategy_id), ExitWatch()
    position_id = sample["position"]["position_id"]
    watch.unsaved_starts.failed(position_id, "not saved")
    insert_order(bot_conn, client_order_id="manual-sell", alpaca_order_id="manual-1", side="sell", quantity=10,
                 order_type="market", time_in_force="day", submitted_at=MIDDAY, status="new", strategy_id=strategy_id,
                 ticker_id=sample["position"]["ticker_id"], position_id=position_id, exit_reason="manual")

    result = close(CommitCounter(bot_conn), FakeExitBroker(sample["orders"], positions={"AAPL": 10}), sample,
                   watch=watch)

    assert (result.status, watch.unsaved_starts.failing) == ("order_pending", {position_id})

def test_start_of_a_position_closed_meanwhile_is_logged(bot_conn, alerts, caplog):
    """Log that nothing was saved when the position closed before its close's start could be"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    position_id = sample["position"]["position_id"]
    bot_conn.execute("UPDATE positions SET [status] = 'closed', closed_at = ?, exit_reason = 'stop_loss' "
                     "WHERE position_id = ?", MIDDAY, position_id)

    close(CommitCounter(bot_conn), FakeExitBroker(sample["orders"], positions={"AAPL": 10}), sample, watch=ExitWatch())

    assert f"position {position_id} isn't open any more" in caplog.text

def test_connection_lost_saving_the_start_cancels_nothing(bot_conn, alerts):
    """Raise a connection lost at the start's save with the stop and target untouched"""
    sample, watch = bracket_position(bot_conn, add_strategy(bot_conn)), ExitWatch()
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    lost = pyodbc.OperationalError("08S01", "Communication link failure")

    with pytest.raises(pyodbc.OperationalError, match="link failure"):
        close(FailingConnection(bot_conn, START_SAVE, lost), broker, sample, watch=watch)

    assert [call for call in broker.calls if call[0] in ("cancel", "sell")] == []
    assert (watch.closing[sample["position"]["position_id"]].touched, watch.unsaved_cancels) == (False, set())

def test_sell_the_stream_saved_meanwhile_counts_as_sold(conn, alerts):
    """Take the shares off the cycle's count when a sell that looked refused is at Alpaca after all"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    book = ShareBook(broker)

    def refused(client_order_id, *args):
        conn.execute("UPDATE orders SET [status] = 'accepted', alpaca_order_id = 'alpaca-sell' "
                     "WHERE client_order_id = ?", client_order_id)
        raise OrderRejected("insufficient qty available for order")

    broker.submit_market_sell = refused

    result = close(conn, broker, sample, book=book)

    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert (result.status, sell.status, book.available("AAPL")) == ("unknown", "accepted", 0)
