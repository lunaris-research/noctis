"""
startup.py
Start a process, run the bot's startup steps and loop, and record the stop; never stops on a bad setting
"""

#Standard Library
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import re
import subprocess
import time

#Local Imports
from app.clock import utc_now
from app.environment import Environment
from app.environment import entered as environment_entered
from app.jobs import catch_up_fills, record_event, tick, with_connection
from app.loop import Loop, StopFlag, install_stop_handlers
from app.settings_check import AppSettings, check_app_settings, configured
from app.state import BotState, Services
from config.constants import DISCORD_ROUTES
from logger import health_log, redact
from monitoring import EmptyReader, RestartReason, read_restart_reason, restart_reason
from monitoring import start as start_health_reader
from notifications import configure as configure_notifications
from notifications import send
from storage.connections import get_connection, row_versioning_on, set_lock_wait
from storage.events import BOT_CRASHED, BOT_STARTED, BOT_STOPPED, SETTINGS_PROBLEM, insert_bot_event

RESTART_REASON = "restart_reason"
NEEDS_A_LOOK = ("crash", "unknown")
CRASH_DETAILS_CHARS = 500
NOTIFICATIONS_PROBLEM = "notifications_problem"
STARTUP_STEP_FAILED = "startup_step_failed"
ROW_VERSIONING_OFF = ("The database reads without row versioning (READ_COMMITTED_SNAPSHOT is off): reads wait on other "
                      "connections' writes, and a lock held longer than DB_LOCK_WAIT_SECONDS fails them. Run migration "
                      "027 with the bot, the fill stream and the watchdog stopped.")
ROW_VERSIONING_ALERT = ("A database setting is off, so the bot may wait on locks. Run migration 027 with the bot, the "
                        "fill stream and the watchdog stopped.")
REPO_DIR = Path(__file__).resolve().parent.parent.parent
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
UNKNOWN_COMMIT = "unknown"
GIT_TIMEOUT_SECONDS = 10

def read_git_commit(run=subprocess.run, repo_dir: Path = REPO_DIR) -> str:
    """Return the checked-out commit

    Parameters:
        run (callable): Runs a command, like subprocess.run
        repo_dir (Path): The repository folder

    Returns:
        The 40-character hash, or "unknown" (logged) when git can't say
    """
    try:
        output = run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True,
                     timeout=GIT_TIMEOUT_SECONDS).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        health_log.warning(f"Couldn't read the git commit ({type(error).__name__}: {error}); saving {UNKNOWN_COMMIT!r}")
        return UNKNOWN_COMMIT
    if not COMMIT_PATTERN.fullmatch(output):
        health_log.warning(f"git rev-parse answered {output[:80]!r}, not a commit hash; saving {UNKNOWN_COMMIT!r}")
        return UNKNOWN_COMMIT
    return output

@dataclass(frozen=True)
class Reporter:
    """Where a process records bot_events rows and sends messages before its Services exist"""
    connect: object = get_connection
    notify: object = send

def build_strategies(classes: list) -> tuple:
    """Build one instance of each strategy class; a class that raises is skipped and reported, never a crash

    Parameters:
        classes (list): strategies.ALL

    Returns:
        (instances, problems), problems a list of readable strings for start_process
    """
    instances, problems = [], []
    for strategy_class in classes:
        try:
            instances.append(strategy_class())
        except Exception as error:
            problems.append(f"Strategy class {strategy_class.__name__} couldn't be built "
                            f"({type(error).__name__}: {error}); it's skipped")
    return instances, problems

def _title(process: str) -> str:
    """Return a process's name as a message starts with it, e.g. "Fill stream" """
    return process.replace("_", " ").capitalize()

def start_process(process: str, env: Environment, *, token: str | None, git_commit: str, connect=get_connection,
                  notify=send, raw: dict | None = None, extra_problems=(), configure=configure_notifications,
                  start_monitor=start_health_reader, routes: dict = DISCORD_ROUTES, lock_wait=set_lock_wait) -> tuple:
    """Start one process the same way for the bot and the fill stream

    A failure here is logged and alerted; it never stops the process.

    Parameters:
        process (str): One of PROCESSES ("bot", "fill_stream")
        env (Environment): From enter_environment; picks the Discord environment and names the start
        token (str | None): The Discord bot token
        git_commit (str): The checked-out commit
        connect (callable): Opens a database connection
        notify (callable): Sends (kind, message) like notifications.send
        raw (dict | None): The settings to check; None reads constants.py
        extra_problems (iterable): Problems found before this (a strategy class that couldn't be built, a missing
            secret, a secret left in the settings file)
        configure (callable): Sets up notifications, like notifications.configure
        start_monitor (callable): Starts the health reader, like monitoring.start
        routes (dict): DISCORD_ROUTES
        lock_wait (callable): Gives every new database connection the checked lock wait, like set_lock_wait

    Returns:
        (AppSettings, the health reader; an EmptyReader when it couldn't start)
    """
    settings, problems = check_app_settings(configured() if raw is None else raw, environment=env.name)
    lock_wait(settings.db_lock_wait_seconds)
    problems = list(extra_problems) + problems
    try:
        routing = configure(env.discord, token, routes, process=process, label=env.tag)
    except Exception as error:
        health_log.error("Configuring notifications failed", exc_info=error)
        routing = [f"notifications.configure failed: {type(error).__name__}: {error}"]
    for problem in problems:
        health_log.warning(f"Startup setting problem: {problem}")
    listed = problems + [f"Discord routing: {problem}" for problem in routing]
    if listed:
        notify("critical", "Some settings need fixing. Until then, each is skipped or uses a safe value:\n- "
               + "\n- ".join(listed))
    reason = _record_start(process, env.label, git_commit, problems, routing, connect, notify)
    _check_row_versioning(connect, notify)
    health_log.info(f"{process} started on {env.label}: {settings.market_data_plan} data, commit {git_commit[:12]}, "
                    f"restart: {reason.text}")
    notify("routine", f"{_title(process)} started: {env.trading_mode} account, {settings.market_data_plan} data")
    if reason.kind in NEEDS_A_LOOK:
        notify("health", f"{_title(process)} restarted {reason.alert}.")
    try:
        reader = start_monitor(process)
    except Exception as error:
        health_log.error(f"The {process} health reader couldn't start: {type(error).__name__}: {error}",
                         exc_info=error)
        notify("health", f"The {process.replace('_', ' ')}'s health readings couldn't start. Its heartbeats are saved "
                         "without them until a restart.")
        reader = EmptyReader(process)
    return settings, reader

def report_crash(process: str, error: Exception, notify=partial(send, "critical"), connect=get_connection,
                 entered=environment_entered):
    """Alert an error that escaped a process's main(), then save a bot_crashed row (best effort); the caller re-raises

    Nothing is saved before the environment was entered: the identity checks hadn't approved its database yet.

    Parameters:
        process (str): One of PROCESSES
        error (Exception): What was raised
        notify (callable): Sends one critical message
        connect (callable): Opens a database connection
        entered (callable): Returns True once enter_environment approved this process's environment
    """
    health_log.critical(f"{process} stopped on an error outside the loop", exc_info=error)
    notify(f"The {process.replace('_', ' ')} crashed and isn't running. Check the log and start it again.")
    if not entered():
        health_log.warning(f"The {process} crash not saved in bot_events: the environment wasn't entered yet")
        return
    details = redact(f"{type(error).__name__}: {error}")[:CRASH_DETAILS_CHARS]
    record_event(Reporter(connect=connect), BOT_CRASHED, details, process=process)

def _record_start(process, label, git_commit, problems, routing, connect, notify) -> RestartReason:
    """Save the startup's problems, restart reason and bot_started row in one commit; alert, never raise, on failure"""
    reason = restart_reason(None, git_commit, None)
    try:
        conn = connect()
        try:
            reason = read_restart_reason(conn, process, git_commit)
            for problem in problems:
                insert_bot_event(conn, SETTINGS_PROBLEM, problem, process=process)
            for problem in routing:
                insert_bot_event(conn, NOTIFICATIONS_PROBLEM, problem, process=process)
            insert_bot_event(conn, RESTART_REASON, reason.text, process=process)
            insert_bot_event(conn, BOT_STARTED, f"started on {label}", process=process,
                             git_commit=git_commit if COMMIT_PATTERN.fullmatch(git_commit) else None)
            conn.commit()
        finally:
            conn.close()
    except Exception as error:
        health_log.error(f"Couldn't record the {process} startup in bot_events", exc_info=error)
        notify("critical", f"Couldn't save that the {process.replace('_', ' ')} started. It keeps running.")
    return reason

def _check_row_versioning(connect, notify):
    """Alert health when the database reads without row versioning; a check that can't tell is only logged"""
    try:
        conn = connect()
        try:
            on = row_versioning_on(conn)
        finally:
            conn.close()
    except Exception as error:
        on, problem = None, f"{type(error).__name__}: {error}"
    else:
        problem = "its row in sys.databases can't be seen"
    if on is None:
        health_log.warning(f"Couldn't tell whether the database reads with row versioning: {problem}")
    elif not on:
        health_log.warning(ROW_VERSIONING_OFF)
        notify("health", ROW_VERSIONING_ALERT)

def _startup_step(services: Services, key: str, broken: str, next_step: str, action):
    """Run one startup step once; a failure is logged, alerted and saved in bot_events, and startup goes on"""
    try:
        return action()
    except Exception as error:
        message = f"{broken}: {type(error).__name__}: {error}. {next_step}"
        health_log.error(f"Startup step {key} failed", exc_info=error)
        services.notify("critical", f"{broken}. {next_step}")
        record_event(services, STARTUP_STEP_FAILED, f"{key}: {message}")
        return None

def run_startup(state: BotState, services: Services, now):
    """Run the one-time startup steps: settle stuck orders, then catch up missed fills

    Parameters:
        state (BotState): What the bot remembers
        services (Services): Clients and functions
        now (datetime): The time now, timezone-aware
    """
    _startup_step(services, "settle", "Couldn't check open orders at startup", "The bot tries again in a minute.",
                  lambda: with_connection(services, lambda conn: services.settle(
                      conn, services.broker, now, watch=state.cycle_state.settle_watch)))
    _startup_step(services, "catch_up", "Couldn't check for missed fills at startup",
                  "The fill stream checks again every minute.", lambda: catch_up_fills(state, services, now))

def stop_process(services: Services | Reporter, process: str, reason: str | None):
    """Record a clean stop in bot_events and say so in the routine channel

    Parameters:
        services (Services | Reporter): Where the connection and notify come from
        process (str): One of PROCESSES
        reason (str | None): What asked for the stop, e.g. "SIGINT"
    """
    record_event(services, BOT_STOPPED, reason, process=process)
    services.notify("routine", f"{_title(process)} stopped.")
    health_log.info(f"{process} stopped ({reason})")

def run_bot(services: Services, settings: AppSettings, *, health_reader=None, stop: StopFlag | None = None,
            now=utc_now, sleep=time.sleep, install=install_stop_handlers) -> BotState:
    """Run the bot: stop handlers, startup steps, then one tick per CYCLE_SECONDS until asked to stop

    Parameters:
        services (Services): Clients and functions built in main.py
        settings (AppSettings): From start_process
        health_reader (HealthReader | None): From start_process, kept in BotState for the heartbeat
        stop (StopFlag | None): The stop flag; a new one if None
        now (callable): The clock
        sleep (callable): How to wait
        install (callable): Installs the stop handlers on the flag

    Returns:
        The BotState as it was when the bot stopped
    """
    stop = stop or StopFlag()
    install(stop)
    state = BotState(settings=settings, health_reader=health_reader)
    run_startup(state, services, now())
    Loop(lambda moment: tick(state, services, moment), cycle_seconds=settings.cycle_seconds,
         overrun_alert_count=settings.overrun_alert_count, stop=stop, now=now, sleep=sleep,
         alert=lambda message: services.notify("critical", message)).run()
    stop_process(services, "bot", stop.reason)
    return state
