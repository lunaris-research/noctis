"""
stream.py
The fill stream process: listens to Alpaca's trade updates and catches up on what it missed every minute
"""

#Standard Library
import json
import threading
import time
from datetime import datetime, timezone

#Third Party Libraries
import pyodbc
from alpaca.trading.stream import TradingStream

#Local Imports
from config.constants import CATCH_UP_SECONDS, SHUTDOWN_POLL_SECONDS
from errors import UNREADABLE_ERRORS
from execution.broker import AnswerUnreadable, BrokerUnavailable
from fills.catch_up import catch_up
from fills.events import from_stream
from fills.handler import Alert, event_name, process_update
from logger import ChangeLog, trades_log
from notifications import send
from storage.connections import CONNECT_ERRORS, get_connection, rollback_quietly
from storage.events import BOT_CRASHED, FILL_CATCH_UP, insert_bot_event
from storage.fills import save_broker_event, save_catch_up_time

def _utc_now() -> datetime:
    """Return the current UTC time without a time zone, as the database stores it"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

LISTENER_STOPPED = "the trade-updates listener stopped"
CATCH_UP_DATABASE = "database"
CATCH_UP_RUN = "catch_up"
CATCH_UP_TIME = "catch_up_time"

def _aware_now() -> datetime:
    """Return the current time in UTC, timezone-aware"""
    return datetime.now(timezone.utc)

class FillStream:
    """Records every trade update from Alpaca, and every minute catches up on what it missed

    The stream runs in a background thread with its own database connection; the main thread runs the catch-up loop
    and stops the process if the stream thread dies.
    """

    def __init__(self, broker, api_key: str = None, secret_key: str = None, paper: bool = True,
                 connect=get_connection, notify=send, *, process: str):
        """Set up the stream and the catch-up

        Parameters:
            broker (AlpacaBroker): For the catch-up's lookups
            api_key (str): Alpaca key for the stream; None skips building the stream (tests)
            secret_key (str): Alpaca secret for the stream
            paper (bool): True for the paper account's stream
            connect (callable): Opens a database connection
            notify (callable): Sends (kind, message, asset) like notifications.send; Discord by default
            process (str): The process's name, saved on its crash row ("fill_stream")
        """
        self.broker = broker
        self.process = process
        self.connect = connect
        self.notify = notify
        self.alerted = set()
        self.catch_up_problems = ChangeLog(trades_log)
        self.unreadable = ChangeLog(trades_log)
        """The fills and orders the catch-up can't read"""
        self.stream_conn = None
        self.stream = None
        if api_key is not None:
            self.stream = TradingStream(api_key, secret_key, paper=paper, raw_data=True)
            self.stream.subscribe_trade_updates(self._on_message)

    def send_alerts(self, alerts: list):
        """Send each alert once per run, so a fill retried every minute doesn't repeat its alert

        Parameters:
            alerts (list): Alerts; two with the same message but another detail are both sent
        """
        for alert in alerts:
            key = alert.detail or alert.message
            if key not in self.alerted:
                self.alerted.add(key)
                alert.post(self.notify)

    def _stream_connection(self):
        """Return the stream thread's connection, opening it if needed"""
        if self.stream_conn is None:
            self.stream_conn = self.connect()
        return self.stream_conn

    def _drop_stream_connection(self):
        """Forget a broken connection so the next message opens a new one"""
        if self.stream_conn is not None:
            try:
                self.stream_conn.close()
            except pyodbc.Error as error:
                trades_log.warning(f"Couldn't close the broken stream connection ({type(error).__name__}: {error}); "
                                   "dropping it")
        self.stream_conn = None

    def handle_message(self, data: dict):
        """Save and handle one stream message; never raises, so the stream keeps listening

        Parameters:
            data (dict): The message's "data" part
        """
        try:
            update = from_stream(data)
        except UNREADABLE_ERRORS as error:
            trades_log.error(f"Couldn't read a trade update ({error}); saving it raw: {data}")
            self._save_unreadable(data)
            return
        try:
            result = process_update(self._stream_connection(), update, _utc_now())
        except CONNECT_ERRORS as error:
            self._drop_stream_connection()
            trades_log.error(f"Couldn't save {update.event_type} for {update.alpaca_order_id}: {error}")
            self.send_alerts([Alert("critical", f"Couldn't save {event_name(update)}. The bot looks for it again every "
                                                "minute.",
                                    detail=f"The fill stream couldn't save a {update.event_type} for {update.ticker} "
                                           f"({update.alpaca_order_id}): {error}")])
            return
        self.send_alerts(result.alerts)

    def _save_unreadable(self, data: dict):
        """Keep a message the parser couldn't read, raw, so nothing Alpaca sent is lost"""
        fields = data if isinstance(data, dict) else {}
        try:
            conn = self._stream_connection()
            save_broker_event(conn, event_type=str(fields.get("event", "unreadable"))[:30], alpaca_order_id=None,
                              client_order_id=None, execution_id=fields.get("execution_id"), ticker=None,
                              event_at=None, raw_json=json.dumps(data, default=str))
            conn.commit()
        except CONNECT_ERRORS as error:
            self._drop_stream_connection()
            trades_log.error(f"Couldn't save an unreadable trade update: {error}")
            where = f"it couldn't be saved ({type(error).__name__}), so it's only in trades.log"
        else:
            where = "saved raw in broker_events"
        self.send_alerts([Alert("critical", "Alpaca sent a message the bot couldn't read. Check the log.",
                                detail="The fill stream got a message it couldn't read (event "
                                       f"{fields.get('event')!r}); {where}.")])

    async def _on_message(self, message: dict):
        """Pass one stream message's data part to handle_message"""
        self.handle_message(message["data"])

    def _alert_critical(self, message: str):
        """Send one critical alert (the catch-up's outage and recovery lines)"""
        self.notify("critical", message)

    def _close_catch_up(self, conn):
        """Close the catch-up's connection; one that won't close is logged, never raised out of the loop"""
        try:
            conn.close()
        except pyodbc.Error as error:
            trades_log.warning(f"Couldn't close the catch-up's connection ({type(error).__name__}: {error})")

    def _save_catch_up_time(self, conn, complete_to: datetime, now: datetime):
        """Save where the catch-up got to; a failure is alerted once, since the next one only asks again"""
        try:
            save_catch_up_time(conn, complete_to, now)
            conn.commit()
        except Exception as error:
            rollback_quietly(conn, "the catch-up's time")
            trades_log.error("Couldn't save where the catch-up got to", exc_info=error)
            self.catch_up_problems.failed(CATCH_UP_TIME, "The fill stream couldn't save how far it got. No fill is "
                                          "lost.", self._alert_critical,
                                          detail="Where the fill stream's catch-up got to couldn't be saved "
                                                 f"({type(error).__name__}: {error}); the next one asks Alpaca for the "
                                                 "same fills again")
            return
        self.catch_up_problems.recovered(CATCH_UP_TIME, "The fill stream saves how far it got again.",
                                         self._alert_critical)

    def catch_up_once(self):
        """Run one catch-up with a fresh connection; log instead of raising

        One that ran to the end saves up to when it found every fill, where the next one starts. Alerts once when the
        database, the catch-up or that save stops working, and once when it works again.
        """
        try:
            conn = self.connect()
        except CONNECT_ERRORS as error:
            self.catch_up_problems.failed(CATCH_UP_DATABASE, "The fill stream can't reach the database. It retries "
                                          "every minute.", self._alert_critical,
                                          detail="The fill stream can't reach the database for its catch-up "
                                                 f"({type(error).__name__}: {error})")
            return
        try:
            started = _utc_now()
            result = catch_up(conn, self.broker, started, watch=self.unreadable, alert=self._alert_critical,
                              send=lambda found: self.send_alerts([found]))
            if result.found_anything:
                insert_bot_event(conn, FILL_CATCH_UP, result.summary, process=self.process)
                conn.commit()
            self._save_catch_up_time(conn, result.complete_to, started)
            self.catch_up_problems.recovered(CATCH_UP_DATABASE, "The fill stream reaches the database again.",
                                             self._alert_critical)
            self.catch_up_problems.recovered(CATCH_UP_RUN, "The fill stream checks for missed fills again.",
                                             self._alert_critical)
        except Exception as error:
            if isinstance(error, BrokerUnavailable) and not isinstance(error, AnswerUnreadable):
                trades_log.warning(f"Catch-up skipped, Alpaca didn't answer: {error}")
                return
            rollback_quietly(conn, "the fill stream's catch-up")
            trades_log.error(f"Catch-up failed: {type(error).__name__}: {error}", exc_info=error)
            self.catch_up_problems.failed(CATCH_UP_RUN, "The fill stream couldn't check for missed fills. It retries "
                                          "every minute.", self._alert_critical,
                                          detail=f"The fill stream's catch-up failed ({type(error).__name__}: {error})")
        finally:
            self._close_catch_up(conn)

    def run(self, *, upkeep, stop, catch_up_seconds: int = CATCH_UP_SECONDS, now=_aware_now,
            clock=time.monotonic, sleep=time.sleep) -> str:
        """Start listening, then catch up every catch_up_seconds until asked to stop or the stream thread stops

        The stream starts first and the catch-up right after, so nothing slips between them. After each catch-up the
        upkeep runs (the heartbeat and Discord resends, built in app); if it raises anyway, the failure is alerted
        once and the catch-up goes on.

        Parameters:
            upkeep (callable): upkeep(now) after each catch-up
            stop (StopFlag): Checked every SHUTDOWN_POLL_SECONDS
            catch_up_seconds (int): Seconds from one catch-up's start to the next; a longer catch-up starts the next at once
            now (callable): The time now, timezone-aware, passed to the upkeep
            clock (callable): Seconds that only go forward, timing the minute; a wall clock set back can't stretch it
            sleep (callable): How to wait

        Returns:
            The stop's reason (e.g. "SIGINT") when asked to stop

        Raises:
            SystemExit(1) if the stream thread stops (after saving a bot_crashed row), so systemd restarts the process
        """
        listener = threading.Thread(target=self.stream.run, name="trade-updates", daemon=True)
        listener.start()
        trades_log.info("Fill stream started")
        while listener.is_alive() and not stop.requested:
            started = clock()
            self.catch_up_once()
            self._upkeep(upkeep, now)
            wait = catch_up_seconds - (clock() - started)
            waited = 0
            while waited < wait and not stop.requested:
                pause = min(SHUTDOWN_POLL_SECONDS, wait - waited)
                sleep(pause)
                waited += pause
        if stop.requested:
            return stop.reason
        trades_log.critical("The trade-updates stream stopped; exiting so the process restarts")
        self.send_alerts([Alert("critical", "The fill stream stopped listening and shut down to restart. Check that "
                                            "it's running.")])
        self._save_listener_stop()
        raise SystemExit(1)

    def _upkeep(self, upkeep, now):
        """Run the upkeep; a failure is logged and alerted once per message, never raised"""
        try:
            upkeep(now())
        except Exception as error:
            trades_log.error(f"Fill stream upkeep failed: {type(error).__name__}: {error}", exc_info=error)
            self.send_alerts([Alert("critical", "The fill stream couldn't save its heartbeat or resend messages. Fills "
                                                "are still recorded.",
                                    detail=f"The fill stream's upkeep failed ({type(error).__name__}: {error})")])

    def _save_listener_stop(self):
        """Save a bot_crashed row for the stopped listener (best effort: a failure is only logged)"""
        try:
            conn = self.connect()
            try:
                insert_bot_event(conn, BOT_CRASHED, LISTENER_STOPPED, process=self.process)
                conn.commit()
            finally:
                conn.close()
        except Exception as error:
            trades_log.error(f"Couldn't save the listener stop in bot_events: {type(error).__name__}: {error}",
                             exc_info=error)
