"""
test_engine_probe.py
Integration tests for the orders probe
"""

#Standard Library
import logging
from datetime import timedelta

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from credentials import MissingSecret
from cycle_samples import (NOW, PROBE_DENIED, Alpha, CycleConnection, Notes, Opener, held_by_seller, inputs, priced,
                           saved_signals, seen_before)
from engine import run_cycle
from engine.cycle import PROBE_OFF_MESSAGE
from engine.orders import probe_orders
from engine.saving import FailedWrites
from engine_samples import Buyer, FakeDataClient, Seller, TradingBroker
from fill_samples import FailingCursor, ticker_id
from logger import ChangeLog, db_log
from risk_samples import add_strategy
from storage.orders import insert_probe_order

ANSWER_DENIED = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")

class ProbeConnection:
    """Wraps a bot_role connection: commits counted, never made; the rest made; a statement starting sql raises"""

    def __init__(self, conn, sql="never runs", error=None):
        self._conn = conn
        self.sql, self.error = sql, error
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.timeouts = []
        self.statements = []

    def _check(self, sql):
        self.statements.append(sql.split()[0])
        if sql.lstrip().startswith(self.sql):
            raise self.error

    def execute(self, sql, *params):
        self._check(sql)
        return self._conn.execute(sql, *params)

    def cursor(self):
        return FailingCursor(self._conn.cursor(), self)

    @property
    def timeout(self):
        return self._conn.timeout

    @timeout.setter
    def timeout(self, seconds):
        self.timeouts.append(seconds)
        self._conn.timeout = seconds

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        self._conn.rollback()

    def close(self):
        self.closed += 1
        # pyodbc's pool can't reuse a connection closed while impersonating
        self._conn.execute("REVERT;")
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)

class DeadOnClose(ProbeConnection):
    """A ProbeConnection whose close raises the error a dropped connection gives, after closing"""

    def close(self):
        super().close()
        raise pyodbc.OperationalError("08S01", "Communication link failure")

class AutocommitOn(ProbeConnection):
    """A ProbeConnection that says autocommit is on, without turning it on, so nothing can be committed"""
    autocommit = True

class AutocommitUnreadable(ProbeConnection):
    """A ProbeConnection whose autocommit can't be read, as on a half-dead connection"""

    @property
    def autocommit(self):
        raise pyodbc.OperationalError("08S01", "Communication link failure")

class CycleConnectionFake:
    """Stands in for the cycle's own connection: records any rollback or close"""

    def __init__(self):
        self.calls = []

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")

def probe(connect, failed_writes, watch=None, cycle_conn=None, seconds=5):
    """Return what probe_orders returns at NOW, with a fresh watch unless given; connect gets no options"""
    return probe_orders(lambda **_: connect(), failed_writes, NOW, watch or ChangeLog(db_log), cycle_conn=cycle_conn, seconds=seconds)

def ready(conn):
    """Give the probe's connection a strategy and a ticker to borrow; return it"""
    add_strategy(conn)
    ticker_id(conn)
    return conn

def probe_rows(conn) -> int:
    """Count the probe order rows conn can see"""
    conn.execute("SET LOCK_TIMEOUT 5000;")
    return conn.execute("SELECT COUNT(order_id) FROM orders WHERE client_order_id LIKE 'probe-%'").fetchone()[0]

def probe_lines(caplog) -> list:
    """(level, message) of every db line at INFO or above that mentions the probe"""
    return [(record.levelname, record.getMessage()) for record in caplog.records
            if record.levelno >= logging.INFO and "probe" in record.getMessage().lower()]

def test_probe_that_inserts_clears_orders_and_keeps_no_row(bot_connect, admin_conn):
    """Clear only "orders" when the probe row inserts, rolled back and never committed, and close the connection"""
    conn = ready(ProbeConnection(bot_connect()))
    failed_writes = {"orders", "signals"}

    cleared = probe(lambda: conn, failed_writes)

    assert (cleared, failed_writes, conn.commits, conn.rollbacks, conn.closed, probe_rows(admin_conn)) == \
        (True, {"signals"}, 0, 1, 1, 0)

def test_probe_that_cannot_clear_an_orders_failure_from_this_cycle_says_so(bot_connect):
    """Return False when the row inserts but "orders" failed this cycle, since it can't be cleared until the next"""
    conn = ready(ProbeConnection(bot_connect()))
    failed_writes = FailedWrites()
    failed_writes.new_cycle()
    failed_writes.add("orders")

    cleared = probe(lambda: conn, failed_writes)

    assert (cleared, failed_writes) == (False, {"orders"})

def test_probe_queries_wait_at_most_the_given_seconds(bot_connect):
    """Set the probe connection's query timeout before it runs anything, so a lock can't hold up the exits"""
    conn = ready(ProbeConnection(bot_connect()))

    probe(lambda: conn, {"orders"}, seconds=7)

    assert conn.timeouts == [7]

def test_probe_inserts_its_row_in_one_statement(bot_connect):
    """Borrow and insert in one statement, so the probe waits on one query timeout at most"""
    conn = ready(ProbeConnection(bot_connect()))
    before = len(conn.statements)

    probe(lambda: conn, {"orders"})

    assert conn.statements[before:] == ["INSERT"]

def test_probe_connects_with_its_seconds_as_the_login_limit_and_logs_its_own_failure(bot_connect):
    """Ask connect for a login limit of the probe's seconds, and not to log a failure the probe logs once itself"""
    asked = []

    def connect(**options):
        asked.append(options)
        return ready(ProbeConnection(bot_connect()))

    probe_orders(connect, {"orders"}, NOW, ChangeLog(db_log), cycle_conn=None, seconds=7)

    assert asked == [{"login_seconds": 7, "log_failure": False}]

def test_probe_row_borrows_the_lowest_ids_and_saves_a_buy_of_one(bot_conn):
    """Save the probe as a market buy of 1 under the lowest strategy_id and ticker_id, with nothing else filled in"""
    for name in ("first", "second"):
        add_strategy(bot_conn, name=name)
    for ticker in ("MSFT", "AAPL"):
        ticker_id(bot_conn, ticker)
    moment = NOW.replace(tzinfo=None)

    order_id = insert_probe_order(bot_conn, moment, "day")

    row = bot_conn.execute(
        "SELECT client_order_id, alpaca_order_id, side, requested_quantity, order_type, time_in_force, submitted_at, "
        "[status], request_price, strategy_id, ticker_id, signal_id, position_id, parent_order_id, exit_reason "
        "FROM orders WHERE order_id = ?", order_id).fetchone()
    lowest = bot_conn.execute("SELECT (SELECT MIN(strategy_id) FROM strategies), "
                              "(SELECT MIN(ticker_id) FROM tickers)").fetchone()
    assert (row[0].startswith("probe-"), tuple(row[1:])) == \
        (True, (None, "buy", 1, "market", "day", moment, "probe", None, *lowest, None, None, None, None))

def test_probe_on_an_autocommit_connection_inserts_nothing_and_keeps_orders_failing(bot_connect, caplog):
    """Keep "orders" failing, insert nothing and still close on autocommit, since the insert would commit the row"""
    conn = ready(AutocommitOn(bot_connect()))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.timeouts, conn.closed) == ({"orders"}, [], 1)
    assert [level for level, message in probe_lines(caplog) if "autocommit" in message] == ["WARNING"]

def test_probe_whose_autocommit_cannot_be_read_keeps_orders_failing_and_closes(bot_connect):
    """Keep "orders" failing, raise nothing and still close the connection when even its autocommit can't be read"""
    conn = ready(AutocommitUnreadable(bot_connect()))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.closed) == ({"orders"}, 1)

@pytest.mark.parametrize("error", [pyodbc.OperationalError("HYT00", "Query timeout expired"),
                                   pyodbc.OperationalError("08S01", "Communication link failure")])
def test_probe_that_times_out_or_loses_its_connection_keeps_orders_failing(bot_connect, error):
    """Keep "orders" failing, raising nothing, rolling back and closing once, on a timeout or a drop"""
    conn = ready(ProbeConnection(bot_connect(), "INSERT INTO orders", error))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.rollbacks, conn.closed) == ({"orders"}, 1, 1)

def test_probe_never_clears_order_answers(bot_connect):
    """Never clear "order_answers", even when the probe row inserts"""
    conn = ready(ProbeConnection(bot_connect()))
    failed_writes = {"orders", "order_answers"}

    probe(lambda: conn, failed_writes)

    assert failed_writes == {"order_answers"}

def test_probe_whose_connection_fails_to_close_still_clears_orders(bot_connect, caplog):
    """Clear "orders", raise nothing and log the close failure when the row inserted but closing then failed"""
    conn = ready(DeadOnClose(bot_connect()))
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: conn, failed_writes)

    closes = [message for _, message in probe_lines(caplog) if message.startswith("Couldn't close")]
    assert (failed_writes, conn.commits, len(closes)) == (set(), 0, 1)

def test_probe_whose_insert_is_denied_keeps_orders_failing(bot_connect):
    """Keep "orders" failing when the probe row can't be inserted, and still roll back and close uncommitted"""
    conn = ready(ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED))
    failed_writes = {"orders"}

    cleared = probe(lambda: conn, failed_writes)

    assert (cleared, failed_writes, conn.commits, conn.rollbacks, conn.closed) == (False, {"orders"}, 0, 1, 1)

def test_probe_with_no_ticker_to_borrow_keeps_orders_failing_and_says_so(bot_connect, caplog):
    """Keep "orders" failing, raising nothing, and say why when there's no tickers row for the probe to borrow"""
    conn = ProbeConnection(bot_connect())
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: conn, failed_writes)

    [(level, message)] = probe_lines(caplog)
    assert (failed_writes, conn.closed, level, "borrow" in message) == ({"orders"}, 1, "WARNING", True)

def test_probe_that_cannot_connect_keeps_orders_failing(caplog):
    """Keep "orders" failing, raising nothing, and log one warning when the probe's connection can't be opened"""
    def unreachable():
        raise pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(unreachable, failed_writes)

    assert (failed_writes, [level for level, _ in probe_lines(caplog)]) == ({"orders"}, ["WARNING"])

def test_probe_whose_password_is_missing_keeps_orders_failing_and_names_the_error(caplog):
    """Keep "orders" failing without raising when the connection can't be built, and log the error's type"""
    def no_password():
        raise MissingSecret("DB_PASSWORD isn't in the secret store")
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(no_password, failed_writes)

    [(level, message)] = probe_lines(caplog)
    assert (failed_writes, level, "MissingSecret" in message) == ({"orders"}, "WARNING", True)

def test_probe_never_uses_the_cycles_own_connection(caplog):
    """Keep "orders" failing, and never roll back or close it, when connect hands back the cycle's own connection"""
    cycle_conn, failed_writes = CycleConnectionFake(), {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: cycle_conn, failed_writes, cycle_conn=cycle_conn)

    [(level, _)] = probe_lines(caplog)
    assert (failed_writes, cycle_conn.calls, level) == ({"orders"}, [], "WARNING")

def test_probe_never_connects_while_orders_saves_work():
    """Open no connection when "orders" isn't failing, even while other saves are ("order_answers" included)"""
    opened = []
    failed_writes = {"signals", "order_answers"}

    probe(lambda: opened.append(1), failed_writes)

    assert (opened, failed_writes) == ([], {"signals", "order_answers"})

def test_probe_logs_once_when_it_starts_failing_and_once_when_it_works(bot_connect, caplog):
    """Log a warning on the first failed probe, nothing on the second, and one line when a probe inserts"""
    watch, failed_writes = ChangeLog(db_log), {"orders"}
    caplog.set_level(logging.INFO, logger="db")
    for _ in range(2):
        probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)
    working = ready(ProbeConnection(bot_connect()))

    probe(lambda: working, failed_writes, watch)

    assert ([level for level, _ in probe_lines(caplog)], failed_writes) == (["WARNING", "INFO"], set())

def test_probe_failure_is_logged_again_after_an_order_cleared_orders(bot_connect, caplog):
    """Forget a failing probe once an order save cleared "orders", so the next outage's first failure is logged"""
    watch, failed_writes = ChangeLog(db_log), {"orders"}
    caplog.set_level(logging.INFO, logger="db")
    probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)
    failed_writes.discard("orders")
    opened = []
    probe(lambda: opened.append(1), failed_writes, watch)
    failed_writes.add("orders")

    probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)

    assert (opened, [level for level, _ in probe_lines(caplog)]) == ([], ["WARNING", "WARNING"])

def test_cycle_probe_runs_last_so_its_clear_counts_from_the_next_cycle(bot_conn):
    """Probe at the cycle's end: that cycle's buy stays blocked, "orders" clears for the next, the row uncommitted"""
    for name in ("buyer", "alpha"):
        add_strategy(bot_conn, name=name, mode="live")
    ticker_id(bot_conn)
    broker, state, opener = TradingBroker(), seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.add("orders")
    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)
    first = (broker.buys(), saved_signals(bot_conn)[-1][5], set(state.failed_writes))
    later = NOW + timedelta(seconds=90)
    fresh = FakeDataClient("MSFT", prices={"MSFT": 3.0}, traded_at=later - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha()}, now=later, watchlist=("MSFT",),
                     data_client=fresh, broker=broker), state)

    assert (first, [buy[0] for buy in broker.buys()], probe_rows(bot_conn),
            [probe.commits for probe in opener.probes]) == (([], "database_write_failed", set()), ["MSFT"], 0, [0])

def test_cycle_probe_leaves_an_orders_failure_from_its_own_cycle_for_the_next(bot_conn):
    """Don't probe an "orders" failure that began in this cycle, so it's alerted; the next cycle's probe clears it"""
    add_strategy(bot_conn, name="buyer", mode="live")
    state = seen_before()
    first = Opener(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), probe_conn=bot_conn)
    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=TradingBroker(), connect=first),
              state)
    after_first = (len(first.probes), set(state.failed_writes))
    second = Opener(CycleConnection(bot_conn))

    run_cycle(inputs(None, {}, now=NOW + timedelta(seconds=60), connect=second), state)

    assert (after_first, len(second.probes), state.failed_writes) == ((0, {"orders"}), 1, set())

def test_cycle_probe_skips_an_outage_that_failed_again_in_its_cycle(bot_conn):
    """Skip the probe when "orders" failed again during the cycle, so a working probe can't hide it"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.add("orders")
    opener = Opener(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), probe_conn=bot_conn)

    run_cycle(inputs(None, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)

    assert (broker.sells(), len(opener.probes), state.failed_writes) == ([], 0, {"orders"})

@pytest.mark.parametrize("failing", [set(), {"order_answers"}])
def test_cycle_opens_no_probe_while_orders_saves_work(bot_conn, failing):
    """Open no probe connection in a cycle where "orders" isn't failing, even while "order_answers" is"""
    state, opener = seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.update(failing)
    if failing:
        state.exit_watch.start(1, "end_of_day", NOW)
        state.exit_watch.touch(1)

    run_cycle(inputs(None, {}, connect=opener), state)

    assert (opener.probes, state.failed_writes) == ([], failing)

def test_cycle_probe_runs_even_when_the_strategies_step_fails(bot_conn, monkeypatch):
    """Still probe at the end of a cycle whose strategies step hit a bug"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.run_strategies", broken)
    ticker_id(bot_conn)
    state, opener = seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.add("orders")

    run_cycle(inputs(None, {"buyer": Buyer()}, connect=opener), state)

    assert (len(opener.probes), state.failed_writes) == (1, set())

def test_cycle_probe_that_fails_keeps_orders_failing_for_the_next_cycle(bot_conn):
    """Probe once at the end of the cycle, and when it can't insert keep "orders" failing, so buys stay blocked"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()
    opener = Opener(CycleConnection(bot_conn), PROBE_DENIED)
    state.failed_writes.add("orders")

    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)

    assert (len(opener.probes), broker.buys(), saved_signals(bot_conn)[-1][5], state.failed_writes) == \
        (1, [], "database_write_failed", {"orders"})

def test_cycle_probe_keeps_buys_blocked_while_a_sent_buys_answer_is_still_unsaved(bot_conn):
    """Keep buys blocked while a sent buy's answer is unsaved ("order_answers"), which the probe never clears"""
    for name in ("buyer", "alpha"):
        add_strategy(bot_conn, name=name, mode="live")
    broker, state = TradingBroker(), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders", ANSWER_DENIED), {"buyer": Buyer()},
                     data_client=priced("AAPL"), broker=broker), state)
    later = NOW + timedelta(seconds=90)
    fresh = FakeDataClient("MSFT", prices={"MSFT": 3.0}, traded_at=later - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders", ANSWER_DENIED), {"alpha": Alpha()}, now=later,
                     watchlist=("MSFT",), data_client=fresh, broker=broker), state)

    msft_buy = [row[5] for row in saved_signals(bot_conn) if row[:3] == ("alpha", "buy", "MSFT")]
    assert ([buy[0] for buy in broker.buys()], msft_buy, state.failed_writes) == \
        (["AAPL"], ["database_write_failed"], {"order_answers"})

def test_cycle_probe_stops_with_one_alert_when_orders_fails_again_after_its_clear(bot_conn):
    """Stop probing, alerting critical once, when "orders" fails again after the probe cleared it and no order saved"""
    for name in ("buyer", "alpha"):
        add_strategy(bot_conn, name=name, mode="live")
    state = seen_before()
    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), {"buyer": Buyer()},
                     data_client=priced("AAPL"), broker=TradingBroker()), state)
    run_cycle(inputs(None, {}, now=NOW + timedelta(seconds=60), connect=Opener(CycleConnection(bot_conn))), state)
    later = NOW + timedelta(seconds=120)
    fresh = FakeDataClient("MSFT", prices={"MSFT": 3.0}, traded_at=later - timedelta(seconds=5))
    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), {"alpha": Alpha()}, now=later,
                     watchlist=("MSFT",), data_client=fresh, broker=TradingBroker()), state)
    openers, notes = [Opener(CycleConnection(bot_conn)) for _ in range(2)], Notes()

    for number, opener in enumerate(openers, start=3):
        run_cycle(inputs(None, {}, now=NOW + timedelta(seconds=60 * number), connect=opener, notes=notes), state)

    probe_alerts = [kind for kind, message in notes.sent if message == PROBE_OFF_MESSAGE]
    assert ([len(opener.probes) for opener in openers], state.failed_writes, probe_alerts) == \
        ([0, 0], {"orders"}, ["critical"])

def test_cycle_probe_runs_again_after_a_real_order_and_alerts_again_when_it_stops_again(bot_conn):
    """Turn the probe back on once a real order saved in full, and alert again the next time it has to stop"""
    sample = held_by_seller(bot_conn)
    state, notes = seen_before(), Notes()
    state.failed_writes.add("orders")
    state.failed_writes.probe_cleared_orders = True
    later = NOW + timedelta(seconds=60)
    fresh = FakeDataClient("AAPL", prices={"AAPL": 3.0}, traded_at=later - timedelta(seconds=5))
    openers = [Opener(CycleConnection(bot_conn)) for _ in range(4)]
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})
    run_cycle(inputs(None, {}, connect=openers[0], notes=notes), state)
    run_cycle(inputs(None, {"seller": Seller()}, now=later, data_client=fresh, broker=broker, connect=openers[1],
                     notes=notes), state)

    for number, opener in enumerate(openers[2:], start=2):
        state.failed_writes.add("orders")
        run_cycle(inputs(None, {}, now=NOW + timedelta(seconds=60 * number), connect=opener, notes=notes), state)

    probe_alerts = [kind for kind, message in notes.sent if message == PROBE_OFF_MESSAGE]
    assert ([len(opener.probes) for opener in openers], len(broker.sells()), probe_alerts) == \
        ([0, 0, 1, 0], 1, ["critical", "critical"])

def test_cycle_probe_marks_no_clear_of_its_own_when_an_order_cleared_orders(bot_conn):
    """Clear the probe's mark, and set none, when a signal sell's real order cleared "orders", not the probe"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.add("orders")
    state.failed_writes.probe_cleared_orders = True
    opener = Opener(CycleConnection(bot_conn))

    run_cycle(inputs(None, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)

    assert (len(broker.sells()), state.failed_writes, state.failed_writes.probe_cleared_orders) == (1, set(), False)
