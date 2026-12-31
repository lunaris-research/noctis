"""
test_fill_stream.py
Integration tests for fills.stream.FillStream: one message in, rows and alerts out, never a crash
"""

#Standard Library
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import threading

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from app_samples import lifecycle
from credentials import MissingSecret
from execution.broker import AnswerUnreadable, BrokerOrder, BrokerUnavailable
from fill_samples import CommitCounter, FailingConnection, add_bracket, add_strategy, message, positions
from fills.catch_up import CatchUpResult
from fills.handler import Alert
from fills.stream import FillStream
from storage.connections import DatabaseNotConfigured
from storage.fills import get_catch_up_time

class KeepOpen(CommitCounter):
    """The test connection, which the stream may 'close' without ending the test's transaction"""

    def close(self):
        pass

class FailingKeepOpen(FailingConnection):
    """A FailingConnection that stays open when the stream closes it"""

    def close(self):
        pass

class BrokenConnection:
    """A connection whose every query fails, like a database that went away"""

    def cursor(self):
        raise pyodbc.OperationalError("08S01", "communication link failure")

    def close(self):
        pass

class UnclosableConnection(BrokenConnection):
    """A broken connection that also fails to close"""

    def close(self):
        raise pyodbc.OperationalError("08S01", "communication link failure")

class SilentBroker:
    """A broker with nothing to report"""

    def get_fill_activities(self, since):
        return []

    def get_order(self, alpaca_order_id):
        return None

class LegsCanceled(SilentBroker):
    """A broker reporting every looked-up order as canceled"""

    def get_order(self, alpaca_order_id):
        return BrokerOrder(alpaca_order_id, "leg", "sell", "limit", "day", "canceled", 10, 0, None, None,
                           Decimal("5.20"))

class DownBroker(SilentBroker):
    """A broker Alpaca isn't answering for"""

    def get_fill_activities(self, since):
        raise BrokerUnavailable("No answer from Alpaca: read timed out")

def no_password():
    """Stands in for get_connection when DB_PASSWORD isn't in the secret store"""
    raise MissingSecret("DB_PASSWORD isn't in the keyring (service 'noctis-dev')")

def no_database_name():
    """Stands in for get_connection when DB_NAME is missing from the settings file"""
    raise DatabaseNotConfigured("DB_NAME is missing or blank in the settings file")

NOT_CONFIGURED = [(no_password, "DB_PASSWORD isn't in"), (no_database_name, "DB_NAME is missing")]

@pytest.fixture
def sent():
    """Return a list for the stream's notifications"""
    return []

def make_stream(conn, sent, broker=None, connect=None):
    """Return a FillStream on conn whose notifications go to sent"""
    def notify(kind, text, asset=None, detail=None):
        sent.append((kind, text))

    return FillStream(broker or SilentBroker(), connect=connect or (lambda: conn), notify=notify, process="fill_stream")

def test_message_is_saved_and_handled(bot_conn, sent):
    """Turn a stream fill into its raw row, trade and position with no alerts"""
    add_bracket(bot_conn, add_strategy(bot_conn))
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, average="5.01",
                                  execution_id="exec-buy-1", fill_quantity=10, price="5.01"))

    assert (len(positions(bot_conn)), sent) == (1, [])

def test_unreadable_message_is_kept_raw_and_alerted(bot_conn, sent):
    """Save a message the parser can't read, raw, and send one critical alert"""
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.handle_message({"event": "something_new", "execution_id": "x-1"})

    saved = bot_conn.execute("SELECT event_type, raw_json FROM broker_events WHERE execution_id = 'x-1'").fetchone()
    assert (saved.event_type, "something_new" in saved.raw_json) == ("something_new", True)
    assert [channel for channel, _ in sent] == ["critical"]

@pytest.mark.parametrize("field", ["qty", "price"])
def test_garbled_number_is_kept_raw_and_alerted(bot_conn, sent, field):
    """Save a fill whose quantity or price isn't a number, raw, and alert it instead of raising"""
    data = message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="x-1", fill_quantity=10,
                   price="5.01")
    data[field] = "1O.x"

    make_stream(KeepOpen(bot_conn), sent).handle_message(data)

    saved = bot_conn.execute("SELECT event_type, raw_json FROM broker_events WHERE execution_id = 'x-1'").fetchall()
    assert [(row.event_type, "1O.x" in row.raw_json) for row in saved] == [("fill", True)]
    assert sent == [("critical", "Alpaca sent a message the bot couldn't read. Check the log.")]

@pytest.mark.parametrize("data", [None, "fill", ["fill"]])
def test_message_that_isnt_a_dict_is_kept_raw_and_alerted(bot_conn, sent, data):
    """Save a message that isn't a dict, raw, and alert it instead of raising"""
    make_stream(KeepOpen(bot_conn), sent).handle_message(data)

    saved = bot_conn.execute("SELECT event_type, raw_json FROM broker_events").fetchall()
    assert [(row.event_type, row.raw_json) for row in saved] == [("unreadable", json.dumps(data))]
    assert [channel for channel, _ in sent] == ["critical"]

def test_unreadable_message_that_cant_be_saved_says_so(sent, caplog):
    """Say an unreadable message is only in the log when its raw row couldn't be saved, never that it was saved"""
    stream = make_stream(BrokenConnection(), sent)

    stream.handle_message({"event": "something_new", "execution_id": "x-1"})

    assert [channel for channel, _ in sent] == ["critical"]
    assert "couldn't be saved" in caplog.text and "saved raw in broker_events" not in caplog.text

def test_database_outage_alerts_and_keeps_listening(sent):
    """Alert and drop the connection instead of raising when the database is unreachable"""
    stream = make_stream(BrokenConnection(), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert sent[0] == ("critical", "Couldn't save a fill of AAPL. The bot looks for it again every minute.")

def test_broken_connection_that_wont_close_is_logged_and_dropped(sent, caplog):
    """Log a broken stream connection that fails to close, and still drop it so the next message opens a new one"""
    stream = make_stream(UnclosableConnection(), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert "Couldn't close the broken stream connection" in caplog.text

def test_each_alert_is_sent_once_per_run(sent):
    """Send a repeated alert (a fill retried every minute) only the first time"""
    stream = make_stream(BrokenConnection(), sent)

    stream.send_alerts([Alert("critical", "same problem")])
    stream.send_alerts([Alert("critical", "same problem")])

    assert sent == [("critical", "same problem")]

def test_alerts_with_one_text_but_another_detail_are_both_sent(sent):
    """Send two fills' alerts that share their short text, and neither again when it repeats"""
    stream = make_stream(BrokenConnection(), sent)
    alerts = [Alert("critical", "Couldn't record a fill.", detail=f"fill exec-{number}") for number in (1, 2)]

    stream.send_alerts(alerts)
    stream.send_alerts(alerts)

    assert sent == [("critical", "Couldn't record a fill.")] * 2

def test_catch_up_that_finds_something_is_logged_as_a_bot_event(bot_conn, sent):
    """Write a fill_catch_up bot_events row with the stream's process when the catch-up recorded anything"""
    add_bracket(bot_conn, add_strategy(bot_conn))
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    make_stream(KeepOpen(bot_conn), sent, LegsCanceled()).catch_up_once()

    event = bot_conn.execute("SELECT process, details FROM bot_events WHERE event_type = 'fill_catch_up'").fetchone()
    assert (event.process, event.details) == ("fill_stream", "0 missed fills, 2 status changes, 0 fills retried, "
                                                             "0 fills kept raw only")

def test_catch_up_that_fails_unexpectedly_rolls_back_and_alerts(bot_conn, sent, monkeypatch, caplog):
    """Roll back a catch-up that raised something unexpected, log its type and alert once"""
    conn = KeepOpen(bot_conn)

    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr("fills.stream.catch_up", broken)

    make_stream(conn, sent).catch_up_once()

    assert conn.rollbacks == 1
    assert sent == [("critical", "The fill stream couldn't check for missed fills. It retries every minute.")]
    assert "Catch-up failed: RuntimeError: bug" in caplog.text

def test_catch_up_without_the_database_says_it_tries_again(sent):
    """Say the catch-up tries again every minute when it can't reach the database"""
    def down():
        raise pyodbc.OperationalError("08001", "server not found")

    make_stream(None, sent, connect=down).catch_up_once()

    assert sent == [("critical", "The fill stream can't reach the database. It retries every minute.")]

def test_catch_up_without_the_database_is_alerted_once_and_its_recovery_once(bot_conn, sent):
    """Alert a catch-up's database outage once, its return once, and again if it goes down again"""
    answers = [pyodbc.OperationalError("08001", "server not found"), pyodbc.OperationalError("08S01", "link failure"),
               KeepOpen(bot_conn), pyodbc.OperationalError("08001", "server not found")]

    def connect():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    stream = make_stream(None, sent, connect=connect)

    for _ in range(4):
        stream.catch_up_once()

    down = ("critical", "The fill stream can't reach the database. It retries every minute.")
    assert sent == [down, ("critical", "The fill stream reaches the database again."), down]

def test_failing_catch_up_is_alerted_once_and_its_recovery_once(bot_conn, sent, monkeypatch):
    """Alert a failing catch-up once, its recovery once, and again if it fails again"""
    answers = [RuntimeError("bug"), ValueError("other bug"), None, RuntimeError("bug")]

    def flaky(*args, **kwargs):
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return CatchUpResult(complete_to=datetime(2026, 11, 2, 15, 0))

    monkeypatch.setattr("fills.stream.catch_up", flaky)
    stream = make_stream(KeepOpen(bot_conn), sent)

    for _ in range(4):
        stream.catch_up_once()

    failed = ("critical", "The fill stream couldn't check for missed fills. It retries every minute.")
    assert sent == [failed, ("critical", "The fill stream checks for missed fills again."), failed]

def scripted(monkeypatch, *answers):
    """Make each catch-up raise or return the next answer (None for a run that finds nothing)"""
    answers = list(answers)

    def catch_up(*args, **kwargs):
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return CatchUpResult(complete_to=datetime(2026, 11, 2, 15, 0))

    monkeypatch.setattr("fills.stream.catch_up", catch_up)

def connections(*answers):
    """Return a connect that raises or returns the next answer"""
    answers = list(answers)

    def connect():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return connect

DATABASE_DOWN = ("critical", "The fill stream can't reach the database. It retries every minute.")
RUN_FAILED = ("critical", "The fill stream couldn't check for missed fills. It retries every minute.")

def test_catch_up_that_connects_but_fails_doesnt_say_the_database_is_back(bot_conn, sent, monkeypatch):
    """Say the database is back only after a catch-up runs to the end, not as soon as a connection opens"""
    scripted(monkeypatch, RuntimeError("bug"))
    stream = make_stream(None, sent, connect=connections(pyodbc.OperationalError("08001", "server not found"),
                                                          KeepOpen(bot_conn)))

    for _ in range(2):
        stream.catch_up_once()

    assert sent == [DATABASE_DOWN, RUN_FAILED]

def test_alpaca_down_neither_alerts_nor_ends_a_catch_up_failure(bot_conn, sent, monkeypatch):
    """Keep a catch-up failure open through a run Alpaca didn't answer, recovering only on a full run"""
    scripted(monkeypatch, RuntimeError("bug"), BrokerUnavailable("No answer from Alpaca"), None)
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.catch_up_once()
    stream.catch_up_once()
    after_alpaca_down = list(sent)
    stream.catch_up_once()

    assert after_alpaca_down == [RUN_FAILED]
    assert sent == [RUN_FAILED, ("critical", "The fill stream checks for missed fills again.")]

def test_failing_again_after_the_database_returns_is_not_alerted_twice(bot_conn, sent, monkeypatch):
    """Stay quiet when a failing catch-up fails again once the database is back, and say once when both work"""
    scripted(monkeypatch, RuntimeError("bug"), RuntimeError("bug"), None)
    stream = make_stream(None, sent, connect=connections(KeepOpen(bot_conn), pyodbc.OperationalError(
        "08001", "server not found"), KeepOpen(bot_conn), KeepOpen(bot_conn)))

    for _ in range(4):
        stream.catch_up_once()

    assert sent == [RUN_FAILED, DATABASE_DOWN, ("critical", "The fill stream reaches the database again."),
                    ("critical", "The fill stream checks for missed fills again.")]

def test_catch_up_whose_connection_wont_close_logs_and_goes_on(bot_conn, sent, caplog):
    """Log a catch-up connection that fails to close instead of raising out of the catch-up loop"""
    class WontClose(KeepOpen):
        def close(self):
            raise pyodbc.OperationalError("08S01", "communication link failure")

    make_stream(WontClose(bot_conn), sent).catch_up_once()

    assert sent == []
    assert "Couldn't close the catch-up's connection" in caplog.text

def test_only_a_finished_catch_up_moves_the_next_ones_start(bot_conn, sent):
    """Save the time of a catch-up that ran to the end, never of one Alpaca didn't answer"""
    make_stream(KeepOpen(bot_conn), sent, DownBroker()).catch_up_once()
    after_failure = get_catch_up_time(bot_conn)

    make_stream(KeepOpen(bot_conn), sent).catch_up_once()

    assert after_failure is None and get_catch_up_time(bot_conn) is not None

def test_catch_up_time_that_cannot_be_saved_has_its_own_alert_and_recovery(bot_conn, sent, monkeypatch, caplog):
    """Send what the catch-up found, then say once that only its time couldn't be saved, and once when it can"""
    def found(*args, send, **kwargs):
        send(Alert("critical", "found a fill"))
        return CatchUpResult(complete_to=datetime(2026, 11, 2, 15, 0))

    monkeypatch.setattr("fills.stream.catch_up", found)
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'fill_catch_up'")
    conns = [FailingKeepOpen(bot_conn, "UPDATE fill_catch_up", denied)] * 2 + [KeepOpen(bot_conn)]
    stream = make_stream(None, sent, connect=connections(*conns))

    for _ in range(3):
        stream.catch_up_once()

    assert [text for _, text in sent] == [
        "found a fill",
        "The fill stream couldn't save how far it got. No fill is lost.",
        "The fill stream saves how far it got again."]
    assert "Traceback" in caplog.text

def test_fills_found_before_alpaca_stops_answering_are_still_alerted(bot_conn, sent, monkeypatch):
    """Send the alerts of what a catch-up recorded before it stopped partway"""
    def partway(*args, send, **kwargs):
        send(Alert("trades", "Manual trade recorded"))
        raise BrokerUnavailable("timeout")

    monkeypatch.setattr("fills.stream.catch_up", partway)

    make_stream(KeepOpen(bot_conn), sent).catch_up_once()

    assert (sent, get_catch_up_time(bot_conn)) == ([("trades", "Manual trade recorded")], None)

def test_unreadable_order_is_alerted_again_after_it_recovered(bot_conn, sent):
    """Alert an order the catch-up can't read once each time it breaks, and once each time it can be read again"""
    add_bracket(bot_conn, add_strategy(bot_conn), legs=False)
    broker = SilentBroker()
    answers = [TypeError("no quantity"), TypeError("no quantity"), None, TypeError("no quantity")]

    def get_order(alpaca_order_id):
        answer = answers.pop(0)
        if answer is not None:
            raise answer

    broker.get_order = get_order
    stream = make_stream(KeepOpen(bot_conn), sent, broker)

    for _ in range(4):
        stream.catch_up_once()

    assert ["Couldn't read an order" in text for _, text in sent] == [True, False, True]

def test_order_with_an_unreadable_answer_never_stops_the_catch_up(bot_conn, sent):
    """Skip and alert the one order whose answer can't be read, check the next one and save the catch-up's time"""
    strategy_id = add_strategy(bot_conn)
    for number in (1, 2):
        add_bracket(bot_conn, strategy_id, number=number, legs=False)
    broker, asked = SilentBroker(), []

    def get_order(alpaca_order_id):
        asked.append(alpaca_order_id)
        if alpaca_order_id == "alpaca-buy-1":
            raise AnswerUnreadable("Alpaca's answer can't be read: Expecting value")

    broker.get_order = get_order
    stream = make_stream(KeepOpen(bot_conn), sent, broker)

    for _ in range(2):
        stream.catch_up_once()

    assert asked == ["alpaca-buy-1", "alpaca-buy-2"] * 2
    assert sent == [("critical", "Couldn't read an order for AAPL from Alpaca. Check it by hand.")]
    assert get_catch_up_time(bot_conn) is not None

def test_fills_with_an_unreadable_answer_are_alerted_once_and_once_when_it_ends(bot_conn, sent):
    """Alert when Alpaca answers the question for fills with something unreadable, unlike no answer at all"""
    broker = SilentBroker()
    answers = [AnswerUnreadable("Alpaca's answer can't be read: Expecting value")] * 2 + [None]

    def get_fill_activities(since):
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return []

    broker.get_fill_activities = get_fill_activities
    stream = make_stream(KeepOpen(bot_conn), sent, broker)

    for _ in range(3):
        stream.catch_up_once()

    assert sent == [("critical", "The fill stream couldn't check for missed fills. It retries every minute."),
                    ("critical", "The fill stream checks for missed fills again.")]

def test_catch_up_with_alpaca_down_only_logs(bot_conn, sent):
    """Skip the catch-up quietly when Alpaca doesn't answer; the next one tries again"""
    stream = make_stream(KeepOpen(bot_conn), sent, DownBroker())

    stream.catch_up_once()

    assert sent == []

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_database_not_configured_alerts_and_keeps_listening(sent, caplog, connect, text):
    """Alert instead of raising when a message arrives and DB_PASSWORD or a database setting is missing"""
    stream = make_stream(None, sent, connect=connect)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert sent[0][0] == "critical" and text in caplog.text

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_unreadable_message_without_a_configured_database_is_still_alerted(sent, connect, text):
    """Alert an unreadable message instead of raising when it can't be saved for lack of DB_PASSWORD or a setting"""
    stream = make_stream(None, sent, connect=connect)

    stream.handle_message({"event": "something_new", "execution_id": "x-1"})

    assert [channel for channel, _ in sent] == ["critical"]

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_catch_up_without_a_configured_database_alerts(sent, caplog, connect, text):
    """Alert instead of raising when the catch-up can't connect for lack of DB_PASSWORD or a database setting"""
    stream = make_stream(None, sent, connect=connect)

    stream.catch_up_once()

    assert sent[0][0] == "critical" and text in caplog.text

class FakeTradeStream:
    """Stands in for Alpaca's TradingStream: run blocks until stop is set"""

    def __init__(self):
        self.stop = threading.Event()

    def run(self):
        self.stop.wait(5)

def listener_stops_after(stream, seconds):
    """Return a fake sleep that keeps each pause and stops the fake listener once seconds have been slept"""
    sleeps = []

    def sleep(pause):
        sleeps.append(pause)
        if sum(sleeps) >= seconds:
            stream.stream.stop.set()
            for thread in threading.enumerate():
                if thread.name == "trade-updates":
                    thread.join()

    return sleep, sleeps

def test_run_calls_the_upkeep_after_each_catch_up(bot_conn, sent):
    """Run the minute's upkeep with the time now right after each catch-up, until the listener stops"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    order, now = [], datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    stream.catch_up_once = lambda: order.append("catch_up")
    sleep, sleeps = listener_stops_after(stream, 120)

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda moment: order.append(("upkeep", moment)), stop=StopAsked(), catch_up_seconds=60,
                   now=lambda: now, clock=lambda: 0.0, sleep=sleep)

    assert order == ["catch_up", ("upkeep", now), "catch_up", ("upkeep", now)]
    assert sum(sleeps) == 120

class Clock:
    """Stands in for the time now and a monotonic clock: both move only when told; set_back moves only the time now"""

    def __init__(self):
        self.moment = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
        self.elapsed = 0.0

    def __call__(self):
        return self.moment

    def seconds(self):
        return self.elapsed

    def advance(self, seconds):
        self.moment += timedelta(seconds=seconds)
        self.elapsed += seconds

    def set_back(self, seconds):
        self.moment -= timedelta(seconds=seconds)

def test_catch_ups_start_a_minute_apart_however_long_each_takes(bot_conn, sent):
    """Count the catch-up and upkeep time inside the minute, so the heartbeat doesn't drift a beat an hour"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    clock, starts = Clock(), []

    def slow_catch_up():
        starts.append(clock())
        clock.advance(2)

    stream.catch_up_once = slow_catch_up
    sleep, _ = listener_stops_after(stream, 116)

    def timed_sleep(pause):
        clock.advance(pause)
        sleep(pause)

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda now: clock.advance(0.5), stop=StopAsked(), catch_up_seconds=60, now=clock,
                   clock=clock.seconds, sleep=timed_sleep)

    assert [(start - starts[0]).total_seconds() for start in starts] == [0, 60, 120]

def test_wall_clock_set_back_during_a_catch_up_doesnt_stretch_the_minute(bot_conn, sent):
    """Wait out the minute on the monotonic clock, so a time sync setting the wall clock back an hour changes nothing"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    clock = Clock()

    def catch_up_during_a_time_sync():
        clock.advance(2)
        clock.set_back(3600)

    stream.catch_up_once = catch_up_during_a_time_sync
    sleep, sleeps = listener_stops_after(stream, 58)

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda now: None, stop=StopAsked(), catch_up_seconds=60, now=clock, clock=clock.seconds,
                   sleep=sleep)

    assert sum(sleeps) == 58

def test_catch_up_longer_than_the_minute_starts_the_next_at_once(bot_conn, sent):
    """Start the next catch-up without a pause when one catch-up took longer than the whole minute"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    clock, stop, sleeps, runs = Clock(), StopAsked(), [], []

    def very_slow_catch_up():
        runs.append(clock())
        clock.advance(70)
        if len(runs) == 2:
            stop.requested, stop.reason = True, "SIGINT"

    stream.catch_up_once = very_slow_catch_up

    reason = stream.run(upkeep=lambda now: None, stop=stop, catch_up_seconds=60, now=clock, clock=clock.seconds,
                        sleep=sleeps.append)
    stream.stream.stop.set()

    assert (reason, len(runs), sleeps) == ("SIGINT", 2, [])

def broken_upkeep(now):
    """Stands in for an upkeep with a bug: raises every time"""
    raise RuntimeError("upkeep bug")

def test_upkeep_that_raises_never_stops_the_catch_up(bot_conn, sent):
    """Keep catching up every minute when the upkeep raises, and alert its failure once"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    catch_ups = []
    stream.catch_up_once = lambda: catch_ups.append("catch_up")
    sleep, _ = listener_stops_after(stream, 180)

    with pytest.raises(SystemExit):
        clock = Clock()
        stream.run(upkeep=broken_upkeep, stop=StopAsked(), catch_up_seconds=60, now=clock, clock=clock.seconds,
                   sleep=sleep)

    assert len(catch_ups) == 3
    assert [text for kind, text in sent if "heartbeat" in text] == [
        "The fill stream couldn't save its heartbeat or resend messages. Fills are still recorded."]

def test_listener_that_stops_saves_a_crash_row(bot_conn, sent):
    """Save the fill stream's bot_crashed row before exiting, so its next start says why it restarted"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    stream.catch_up_once = lambda: None
    sleep, _ = listener_stops_after(stream, 60)
    clock = Clock()

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda now: None, stop=StopAsked(), catch_up_seconds=60, now=clock, clock=clock.seconds,
                   sleep=sleep)

    assert lifecycle(bot_conn, "bot_crashed") == [("fill_stream", None, "the trade-updates listener stopped")]

class StopAsked:
    """Stands in for app.StopFlag: asked to stop with a reason"""

    def __init__(self):
        self.requested, self.reason = False, None

def test_stop_request_ends_the_run_within_a_second_with_its_reason(bot_conn, sent):
    """Return the stop's reason at the next one-second pause instead of waiting out the minute"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    stream.catch_up_once = lambda: None
    stop, sleeps = StopAsked(), []

    def sleep(pause):
        sleeps.append(pause)
        stop.requested, stop.reason = True, "SIGINT"

    clock = Clock()
    reason = stream.run(upkeep=lambda now: None, stop=stop, catch_up_seconds=60, now=clock, clock=clock.seconds,
                        sleep=sleep)
    stream.stream.stop.set()

    assert (reason, sleeps) == ("SIGINT", [1])
