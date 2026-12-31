"""
cycle.py
Run one trading cycle on one database connection: settle orders, the risk snapshot, exits, then due strategies
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime

#Third Party Libraries
import pyodbc

#Local Imports
import ml
from audit import ReconciliationWatch, reconcile, reconcile_failed
from config.constants import MARKET_DATA_PLAN, ORDERS_PROBE_SECONDS, TODAY_CANDLES_ONLY
from data import data_now, kind, latest_close, session_times
from engine.due import is_due
from engine.entry import EntryWatch
from engine.errors import DataCheckWatch, ErrorWatch, ShareCountWatch
from engine.features import FeatureWatch
from engine.keys import SignalKey, SnapshotKey, TimeFrameKey
from engine.ordering import BUY_ORDERS
from engine.orders import make_act, probe_orders, saved_in_full, sell_without_snapshot
from engine.review import ReviewRun, build_facts, review_candidates, sells_in_order
from engine.saving import ANSWER_WRITE, ORDER_WRITE, FailedWrites, SignalStamp
from engine.strategies import StrategyRun, report_gaps, run_strategies
from execution import SettleWatch, orders_blocking_buys, settle_stuck_orders
from exits import ExitWatch, ShareBook, run_exits
from logger import ChangeLog, api_log, db_log, health_log, trades_log
from monitoring import CycleReport, start_cycle
from notifications import retry_failed, send
from order_review import OrderFactsUnavailable
from risk import RiskContext, RiskStateUnavailable, build_context, record_risk_events
from storage.connections import get_connection, is_connection_error, rollback_quietly
from storage.exits import get_unfinished_cancels
from storage.risk import get_open_positions
from storage.strategies import get_active_strategies
from watchlist import Watchlist

PROBE_OFF = "orders_probe_off"
PROBE_OFF_ALERT = ("Buying stays stopped: saving an order keeps failing. It starts again when a sell saves, or after a "
                   "restart. Check the log.")
DATABASE_DOWN = ("The bot can't reach the database, so it can't buy or sell. Stops and targets at Alpaca still work. "
                 "It retries every minute.")
OTHER_STEPS_RUN = "Everything else still runs."
STEP_WORDS = {"settle": "checking open orders", "order_answers": "comparing saved orders with Alpaca",
              "strategies_due": "picking the strategies to run", "forget_retired": "clearing old problems",
              "snapshot": "the risk check", "reconcile": "comparing shares with Alpaca",
              "risk_events": "saving risk limits", "exits": "closing positions",
              "exit_results": "checking the closed positions", "strategies": "running the strategies",
              "signals": "handling signals", "remember": "remembering the last candle",
              "features": "checking the signals' features", "entry_model_alerts": "checking the entry model",
              "share_count_alerts": "checking share counts", "order_facts_check": "checking the order facts",
              "orders_probe": "testing whether orders can be saved"}
"""What each cycle step does, as its alerts say it; a step not listed (a sell) already has a plain name"""
PROBE_OFF_MESSAGE = (f"The orders probe cleared `{ORDER_WRITE}`, but it failed again before a real order saved, so the "
                     "failure is likely tied to that order's own data. The probe stops: buys stay blocked until a real "
                     "order saves in full (a sell or an exit) or a restart; with no open positions, only a restart.")

@dataclass(frozen=True)
class CycleInputs:
    """What one tick is given; built new every tick"""
    trading_client: object
    data_client: object
    broker: object
    calendar: dict
    watchlist: Watchlist
    runnable: dict
    now: datetime
    git_commit: str
    profile: dict
    trading_mode: str
    notify: object = send
    connect: object = get_connection
    retry: object = retry_failed
    buy_order: str = BUY_ORDERS[0]
    strategy_priority: tuple = ()
    market_data_plan: str = MARKET_DATA_PLAN
    entry_model: object = field(default_factory=ml.PassAll)
    orders_probe_seconds: int = ORDERS_PROBE_SECONDS

@dataclass
class CycleState:
    """What the cycle remembers between ticks; held by BotState, and all of it rebuilt or safe to lose on a restart"""
    exit_watch: ExitWatch = field(default_factory=ExitWatch)
    reconciliation_watch: ReconciliationWatch = field(default_factory=ReconciliationWatch)
    error_watch: ErrorWatch = field(default_factory=ErrorWatch)
    fetch_watch: ChangeLog = field(default_factory=lambda: ChangeLog(api_log))
    check_watch: DataCheckWatch = field(default_factory=DataCheckWatch)
    feature_watch: FeatureWatch = field(default_factory=FeatureWatch)
    snapshot_watch: ChangeLog = field(default_factory=lambda: ChangeLog(trades_log))
    connection_watch: ChangeLog = field(default_factory=lambda: ChangeLog(db_log))
    step_watch: ChangeLog = field(default_factory=lambda: ChangeLog(health_log))
    entry_watch: EntryWatch = field(default_factory=EntryWatch)
    probe_watch: ChangeLog = field(default_factory=lambda: ChangeLog(db_log))
    share_watch: ShareCountWatch = field(default_factory=ShareCountWatch)
    last_candle: dict = field(default_factory=dict)
    failed_writes: FailedWrites = field(default_factory=FailedWrites)
    settle_watch: SettleWatch = field(default_factory=SettleWatch)

    def __post_init__(self):
        if not isinstance(self.failed_writes, FailedWrites):
            self.failed_writes = FailedWrites(self.failed_writes)

@dataclass
class _Tally:
    """The cycle's counts for its report"""
    tickers_checked: int = 0
    tickers_bad: int = 0
    errors: int = 0

    def add(self, run: StrategyRun):
        """Add the strategy run's counts

        Parameters:
            run (StrategyRun): The cycle's strategy run
        """
        self.tickers_checked += run.tickers_checked
        self.tickers_bad += run.tickers_bad
        self.errors += run.errors

@dataclass
class _Due:
    """Which strategies run this tick, and what the rest of the cycle needs to know about the active ones"""
    due: list = field(default_factory=list)
    candles: dict = field(default_factory=dict)
    modes: dict = field(default_factory=dict)
    active: dict | None = None

def run_cycle(inputs: CycleInputs, state: CycleState) -> CycleReport:
    """Run one trading cycle and return its report

    Parameters:
        inputs (CycleInputs): This tick's clients, calendar, watchlist, strategies and time
        state (CycleState): What earlier ticks remembered; updated in place

    Returns:
        The CycleReport
    """
    timer, tally = start_cycle([inputs.trading_client, inputs.data_client]), _Tally()
    alert = lambda message: inputs.notify("critical", message)
    warn = lambda message: inputs.notify("health", message)
    try:
        conn = inputs.connect()
    except pyodbc.Error as error:
        tally.errors += 1
        state.connection_watch.failed("connection", DATABASE_DOWN, alert,
                                      detail=f"Couldn't reach the database: {error}. Nothing runs this cycle, exits "
                                             "included; the next tick retries.")
        return _finish(inputs, timer, tally)
    except Exception as error:
        tally.errors += 1
        if state.connection_watch.failed("connection", DATABASE_DOWN, alert,
                                         detail=f"Couldn't open the database connection: {type(error).__name__}: "
                                                f"{error}. Nothing runs this cycle, exits included; the next tick "
                                                "retries."):
            health_log.error("Opening the cycle's connection failed", exc_info=error)
        return _finish(inputs, timer, tally)

    try:
        _Cycle(conn, inputs, state, tally, alert, warn).run()
    except pyodbc.Error as error:
        if not is_connection_error(error):
            raise
        tally.errors += 1
        state.connection_watch.failed("connection", DATABASE_DOWN, alert,
                                      detail=f"Lost the database connection mid-cycle: {error}. The cycle ended; the "
                                             "next tick retries.")
        return _finish(inputs, timer, tally)
    finally:
        _close(conn)
    state.connection_watch.recovered("connection", "The bot reaches the database again.", alert)
    return _finish(inputs, timer, tally)

def _close(conn):
    """Close the cycle's connection, logging one that's already gone"""
    try:
        conn.close()
    except pyodbc.Error as error:
        db_log.warning(f"Couldn't close the cycle's connection: {error}")

def _finish(inputs: CycleInputs, timer, tally: _Tally) -> CycleReport:
    """Resend saved alerts (never raises) and return the cycle's report"""
    inputs.retry()
    return timer.finish(tally.tickers_checked, tally.tickers_bad, tally.errors)

def _earliest_close(strategy, session_open: datetime | None) -> datetime | None:
    """Return today's open for a strategy that only runs on today's candles; None if older ones count"""
    today_only = strategy.DEFAULT_HOLDING_TYPE in TODAY_CANDLES_ONLY and kind(strategy.TIME_FRAME) != "session"
    return session_open if today_only else None

def _forget_retired(state: CycleState, active: dict):
    """Close silently the failures of strategies and time frames no longer running"""
    state.error_watch.forget_others(set(active))
    for key in list(state.step_watch.failing):
        if isinstance(key, SignalKey) and key.strategy not in active:
            state.step_watch.forget(key)
    time_frames = set(active.values())
    for key in list(state.fetch_watch.failing):
        if isinstance(key, TimeFrameKey) and key.time_frame not in time_frames:
            state.fetch_watch.forget(key)
    state.check_watch.keep_time_frames(time_frames)
    for key in list(state.snapshot_watch.failing):
        if isinstance(key, SnapshotKey) and key.strategy not in active:
            state.snapshot_watch.forget(key)
    state.feature_watch.forget_others(set(active))

@dataclass
class _Cycle:
    """One tick on one open connection, each step of the cycle a method; alert sends critical, warn sends health"""
    conn: object
    inputs: CycleInputs
    state: CycleState
    tally: _Tally
    alert: object
    warn: object
    plan: _Due = field(default_factory=_Due)
    context: RiskContext | None = None
    book: ShareBook | None = None
    reviewed: ReviewRun | None = None
    answers_known: bool = False

    def step(self, name: str, action, default=None, key=None, effect=OTHER_STEPS_RUN):
        """Run one cycle step so its bug can't stop the steps after it

        A failure rolls back, is counted and alerted once until the step works again, and default is returned; a lost
        connection is raised.

        Parameters:
            name (str): The step's name, for messages
            action (callable): The step
            default (object): What a failed step returns
            key (object): The step watch's key; name when None
            effect (str): What its failure means for the cycle, for the alert

        Returns:
            What action returned, or default
        """
        key = name if key is None else key
        words = STEP_WORDS.get(name, name)
        try:
            result = action()
        except pyodbc.Error as error:
            if is_connection_error(error):
                raise
            problem = error
        except Exception as error:
            problem = error
        else:
            self.state.step_watch.recovered(key, f"This works again: {words}.", self.alert,
                                            detail=f"Cycle step {name} works again.")
            return result
        rollback_quietly(self.conn, f"the {name} step")
        self.tally.errors += 1
        if self.state.step_watch.failed(key, f"Part of the bot's cycle failed: {words}. {effect}", self.alert,
                                        detail=f"Cycle step {name} failed: {type(problem).__name__}: {problem}. "
                                               f"{effect}"):
            health_log.error(f"Cycle step {name} failed", exc_info=problem)
        return default

    def run(self):
        """Run the cycle's steps in order, each behind step, and the orders probe last so no exit or sell waits on it"""
        inputs, state = self.inputs, self.state
        state.failed_writes.new_cycle()
        failing_at_start = ORDER_WRITE in state.failed_writes
        self._trade()
        self.step("share_count_alerts", self._report_share_count)
        self.step("order_facts_check", self._check_order_facts)
        if failing_at_start and not state.failed_writes.added_this_cycle(ORDER_WRITE):
            self.step("orders_probe", self._probe)

    def _probe(self):
        """Run the orders probe, unless "orders" failed again after its last clear and before a real order saved"""
        inputs, state, writes = self.inputs, self.state, self.state.failed_writes
        if ORDER_WRITE in writes and writes.probe_cleared_orders:
            state.step_watch.failed(PROBE_OFF, PROBE_OFF_ALERT, self.alert, detail=PROBE_OFF_MESSAGE)
            return
        state.step_watch.forget(PROBE_OFF)
        if probe_orders(inputs.connect, writes, inputs.now, state.probe_watch, cycle_conn=self.conn,
                        seconds=inputs.orders_probe_seconds):
            writes.probe_cleared_orders = True

    def _trade(self):
        """Run the trading steps in order: settle, the snapshot, exits, strategies, signals and their alerts"""
        conn, inputs, state = self.conn, self.inputs, self.state
        self.step("settle", self._settle)
        self.answers_known = self.step("order_answers", self._check_order_answers, default=False,
                                       effect="Buying stopped; sells still work.")
        self.plan = self.step("strategies_due", self._due, default=_Due())
        if self.plan.active is not None:
            self.step("forget_retired", lambda: _forget_retired(state, self.plan.active))
        unavailable = RiskStateUnavailable("the risk snapshot step failed; see health.log")
        self.context, snapshot_error = self.step("snapshot", self._snapshot, default=(None, unavailable))
        if self.context is None:
            self.step("reconcile", lambda: reconcile_failed(state.reconciliation_watch, snapshot_error, self.alert))
        else:
            self.step("risk_events", lambda: record_risk_events(conn, self.context, notify=inputs.notify))
            self.step("reconcile", lambda: reconcile(conn, self.context, state.reconciliation_watch, self.alert))
        self.book = ShareBook(inputs.broker, None if self.context is None else self.context.broker_counts())
        exits = self.step("exits", lambda: run_exits(conn, inputs.broker, inputs.calendar, inputs.now,
                                                     state.exit_watch, self.book))
        self.context = self.step("exit_results", lambda: self._after_exits(exits), default=self._buys_blocked())
        run = self.step("strategies", self._strategies)
        if run is None:
            return
        self.tally.add(run)
        if self.step("signals", lambda: self._signals(run)) is not None:
            self.step("remember", lambda: self._remember_candles(run))
        self.step("features", lambda: self._report_features(run))
        self.step("entry_model_alerts", self._report_entry_model)

    def _settle(self):
        """Settle stuck orders and missing legs, counting each order that keeps failing as an error"""
        watch = self.state.settle_watch
        settle_stuck_orders(self.conn, self.inputs.broker, self.inputs.now, watch=watch)
        self.tally.errors += len(watch.failing.failing)

    def _check_order_answers(self) -> bool:
        """Fail "order_answers" while an order's record or a close's cancels may not match Alpaca, else clear it"""
        writes = self.state.failed_writes
        cancels = set(get_unfinished_cancels(self.conn))
        blocking = orders_blocking_buys(self.conn)
        if blocking or self.state.exit_watch.unsaved_cancels:
            writes.add(ANSWER_WRITE)
            writes.cancels_only = cancels.issuperset(blocking)
        else:
            writes.discard(ANSWER_WRITE)
        return True

    def _due(self) -> _Due:
        """Return the due strategies with their candles, every active strategy's mode and the runnable time frames"""
        as_of = data_now(self.inputs.now, self.inputs.profile)
        session_open, _ = session_times(self.inputs.calendar, self.inputs.now)
        plan = _Due(active={})
        for row in get_active_strategies(self.conn):
            plan.modes[row["strategy_id"]] = row["mode"]
            strategy = self.inputs.runnable.get(row["strategy"])
            if strategy is None:
                continue
            plan.active[strategy.NAME] = strategy.TIME_FRAME
            newest = latest_close(strategy.TIME_FRAME, as_of, self.inputs.calendar)
            last = self.state.last_candle.get(strategy.NAME)
            if is_due(newest, last, _earliest_close(strategy, session_open)):
                plan.due.append((strategy, row["strategy_id"]))
                plan.candles[strategy.NAME] = newest
            elif last is None and newest is not None:
                self.state.last_candle[strategy.NAME] = newest
        return plan

    def _snapshot(self) -> tuple:
        """Return (the risk snapshot, None) or (None, the error); without one no buy goes out, sells still run"""
        unknown = set() if self.answers_known else {ANSWER_WRITE}
        try:
            context = build_context(self.conn, self.inputs.broker, self.inputs.now, self.inputs.trading_mode,
                                    failed_writes=self.state.failed_writes | unknown)
        except RiskStateUnavailable as error:
            self.tally.errors += 1
            self.state.snapshot_watch.failed("snapshot", "The risk check can't run. Buying stopped; sells still work.",
                                             self.alert, detail=f"Risk snapshot unavailable: {error}. Buys are "
                                                                "blocked; exits and sells still run.")
            return None, error
        self.state.snapshot_watch.recovered("snapshot", "The risk check works again. That no longer stops buys.",
                                            self.alert)
        return context, None

    def _buys_blocked(self) -> RiskContext | None:
        """Return the snapshot with "orders" failing, so the rest of the cycle's buys are skipped"""
        return None if self.context is None else self.context.with_failed_write(ORDER_WRITE)

    def _after_exits(self, exits) -> RiskContext | None:
        """Return the snapshot for the cycle's buys after the exit sweep, blocking them if an exit wasn't saved"""
        if exits is None:
            return self._buys_blocked() if self.state.exit_watch.unsaved_cancels else self.context
        if exits.status == "database_down" and not exits.lost_connection:
            self.tally.errors += 1
            self.state.step_watch.failed("exits_read", "The bot couldn't read which positions to close. It retries "
                                         "every minute.", self.alert)
        elif exits.status == "done":
            self.state.step_watch.recovered("exits_read", "The bot can read which positions to close again.",
                                            self.alert)
        if any(result.order is not None and result.order.order_id is not None for result in exits.results):
            saved_in_full(self.state.failed_writes)
        counted = exits.results[:-1] if exits.lost_connection else exits.results
        self.tally.errors += sum(result.status in ("error", "database_down") for result in counted)
        if (any(result.status == "database_down" for result in exits.results)
                or self.state.exit_watch.unsaved_cancels):
            return self._buys_blocked()
        return self.context

    def _strategies(self) -> StrategyRun:
        """Run the due strategies, each told every share it holds per ticker (all its positions added up)"""
        positions = {}
        for row in get_open_positions(self.conn):
            key = (row["strategy_id"], row["ticker"])
            positions[key] = positions.get(key, 0) + row["shares_held"]
        inputs = self.inputs
        return run_strategies(self.conn, inputs.data_client, self.plan.due, watchlist=inputs.watchlist,
                              positions=positions, context=self.context, now=inputs.now,
                              calendar=inputs.calendar, profile=inputs.profile,
                              error_watch=self.state.error_watch, fetch_watch=self.state.fetch_watch,
                              check_watch=self.state.check_watch, alert=self.warn, urgent=self.alert,
                              market_data_plan=self.inputs.market_data_plan,
                              held_only=frozenset(sid for sid, mode in self.plan.modes.items() if mode == "off"))

    def _check_order_facts(self):
        """While the order facts are failing and no review tried them this cycle, try them without tickers"""
        if (self.reviewed is not None and self.reviewed.facts_tried) or "order_facts" not in self.state.step_watch:
            return
        inputs = self.inputs
        try:
            build_facts(self.conn, inputs.data_client, inputs.now, inputs.calendar, [], inputs.profile)
        except OrderFactsUnavailable:
            self.tally.errors += 1
            rollback_quietly(self.conn, "the order facts check")
            return
        self.state.step_watch.recovered("order_facts", "The checks before a buy work again.", self.warn)

    def _report_share_count(self):
        """Alert a change in where the share count came from, after the sells; ask Alpaca once while a count fails"""
        if self.book is None:
            return
        if self.state.share_watch.failing() and self.book.source is None:
            self.book.check()
        for urgent, message in self.state.share_watch.update(self.book.source, self.book.problem):
            (self.alert if urgent else self.warn)(message)

    def _report_entry_model(self):
        """Alert the entry model starting or stopping failing, last so a slow alert never delays a sell"""
        for message in self.state.entry_watch.update(self.reviewed, self.inputs.entry_model.NAME):
            self.warn(message)

    def _report_features(self, run: StrategyRun):
        """Alert the features (and market candles) that started or stopped failing, after the sells"""
        for message in self.state.feature_watch.update(run.candidates, run.fetched):
            self.warn(message)
        report_gaps(run, self.state.fetch_watch, self.state.snapshot_watch, self.warn)

    def _signals(self, run: StrategyRun) -> bool:
        """Handle this cycle's signals, through the no-snapshot sell path when there's no snapshot; True once handled"""
        self._forget_quiet_signals(run)
        if not run.candidates:
            return True
        stamp = SignalStamp(generated_at=self.inputs.now, git_commit=self.inputs.git_commit,
                            market_data_plan=self.inputs.market_data_plan, data_feed=self.inputs.profile["feed"])
        if self.context is None:
            self._without_snapshot(run.candidates, stamp)
            return True
        return self._review(run.candidates, stamp)

    def _forget_quiet_signals(self, run: StrategyRun):
        """Close silently each failing signal whose strategy ran and didn't make it again, so a new failure alerts"""
        made = {(candidate.strategy, candidate.signal.ticker) for candidate in run.candidates}
        for key in list(self.state.step_watch.failing):
            if isinstance(key, SignalKey) and key.strategy in run.fetched and (key.strategy, key.ticker) not in made:
                self.state.step_watch.forget(key)

    def _remember(self, name: str):
        """Record the candle a strategy was due on as handled"""
        if name in self.plan.candles:
            self.state.last_candle[name] = self.plan.candles[name]

    def _remember_candles(self, run: StrategyRun):
        """Record each due candle after the signals step; a failed step reruns it, except for a buy already sent"""
        for strategy, _ in self.plan.due:
            if strategy.NAME in run.fetched:
                self._remember(strategy.NAME)

    def _review(self, candidates: list, stamp: SignalStamp) -> bool:
        """Review, save and act on the signals; without order facts, drop the buys and send the sells unreviewed"""
        inputs, state = self.inputs, self.state
        send_order = make_act(broker=inputs.broker, book=self.book, now=inputs.now, exit_watch=state.exit_watch,
                              failed_writes=state.failed_writes)

        def act(conn, approved, context):
            if approved.candidate.signal.side == "buy":
                # Remembered before the send, so a rerun of this candle can never send the buy twice
                self._remember(approved.candidate.strategy)
            return send_order(conn, approved, context)

        def fallback(candidate, context):
            failed = self._without_snapshot([candidate], stamp)
            unsaved = failed or state.exit_watch.unsaved_cancels
            return context.with_failed_write(ORDER_WRITE) if unsaved else context

        reviewed = self.reviewed = ReviewRun()
        try:
            review_candidates(
                self.conn, inputs.data_client, candidates, self.context, now=inputs.now, calendar=inputs.calendar,
                profile=inputs.profile, stamp=stamp, failed_writes=state.failed_writes, watch=state.step_watch,
                alert=self.alert, act=act, result=reviewed, fallback=fallback, buy_order=inputs.buy_order,
                priority=inputs.strategy_priority, entry_model=inputs.entry_model, warn=self.warn)
        except OrderFactsUnavailable as error:
            self.tally.errors += 1
            rollback_quietly(self.conn, "the order facts")
            state.step_watch.failed("order_facts", "The checks before a buy can't run, so buys are skipped. Sells "
                                    "still work.", self.warn,
                                    detail=f"Order facts unavailable: {error}. Buys are skipped this cycle; sells go "
                                           "out without the pre-order review.")
            self._without_snapshot(candidates, stamp)
            return True
        finally:
            self.tally.errors += reviewed.errors
        state.step_watch.recovered("order_facts", "The checks before a buy work again.", self.warn)
        return True

    def _without_snapshot(self, candidates: list, stamp: SignalStamp) -> bool:
        """Send each sell through the no-snapshot sell path and drop the buys; return True if an order save failed"""
        buys = [c for c in candidates if c.signal.side == "buy"]
        if buys:
            trades_log.warning(f"{len(buys)} buy signals dropped: they can't be reviewed this cycle")
        failed = False
        for candidate in sells_in_order(candidates):
            key = SignalKey("sell", candidate.strategy, candidate.signal.ticker)
            words = f"selling {candidate.signal.ticker} ({candidate.strategy})"
            failed = self.step(words, lambda: sell_without_snapshot(
                self.conn, candidate, mode=self.plan.modes.get(candidate.strategy_id), broker=self.inputs.broker,
                book=self.book, now=self.inputs.now, calendar=self.inputs.calendar, stamp=stamp,
                exit_watch=self.state.exit_watch, failed_writes=self.state.failed_writes, alert=self.alert),
                default=False, key=key) or failed
        return failed
