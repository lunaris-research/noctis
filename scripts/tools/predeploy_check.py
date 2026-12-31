"""
predeploy_check.py
Pre-deploy check: finds what the bot's startup would skip or replace, before it's deployed. Checks the app settings and
every strategy (its settings, and its row in the strategies table) with the same code startup uses, that every secret is
set, that the database has every table and column of sql/schema.sql, every view of sql/views.sql and every skip
reason, that Alpaca accepts the keys and serves the data plan, and that Discord accepts the bot token and shows the bot
every channel set for the environment, and prints the result. Reads only: it saves nothing, sends nothing, places no
order and never shows a budget, money, the account number or a secret.

Doesn't check the FMP key, whether the bot may post in its Discord channels (discord_check.py and the startup message
prove that), nor whether a view is the newest version of itself.

Run from the repo root with the venv (the owner runs it; Claude never does):
    python scripts/tools/predeploy_check.py --env dev      on your computer, before deploying
    python scripts/tools/predeploy_check.py --env prod     on the server, before the bot starts

Exit code 0 = everything passed, 1 = a problem was found, 3 = no problem found but not everything could be checked (the
database didn't answer, there are no strategies, Alpaca or Discord didn't answer or sent an unreadable answer, or the
check itself broke: logs/predeploy_check/health.log has the details), 78 = the environment didn't load, nothing
checked.
"""

#Standard Library
import argparse
from pathlib import Path
import re
import sys
from typing import NamedTuple

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Third Party Libraries
from alpaca.common.exceptions import APIError
import pyodbc
import requests

#Local Imports
from alpaca_client import create_alpaca_shd_client, create_alpaca_trading_client
from app import (IdentityError, build_strategies, calendar_range, check_app_settings, configured, load_environment,
                 missing_secret_problems, ny_date, utc_now)
from config.constants import (CALENDAR_DAYS_AHEAD, DISCORD_ROUTES, ENVIRONMENT_FILES, REFUSED_EXIT_CODE,
                              SKIP_PRIORITY)
import credentials
from data import (TIME_FRAMES, PriceUnavailable, get_calendar, get_candles, get_latest_trades, is_allowed, to_minutes,
                  trading_days_needed)
from errors import UNREADABLE_ERRORS
from logger import db_log, health_log, redact
from ml import MARKET_TICKER
from notifications import check_connection
from storage.connections import CONNECT_ERRORS, get_connection, is_connection_error
from strategies import ALL, check_classes, check_strategies

PASSED = 0
PROBLEM_FOUND = 1
NOT_FULLY_CHECKED = 3
PROCESSES = ("bot", "fill_stream")
SCHEMA_FILE = REPO_DIR / "sql" / "schema.sql"
VIEWS_FILE = REPO_DIR / "sql" / "views.sql"
TABLE = re.compile(r"CREATE TABLE (\w+)\s*\((.*?)\n\);", re.S)
COLUMN = re.compile(r"^\s+\[?([a-z]\w*)\]?\s+[A-Z]", re.M)
VIEW = re.compile(r"CREATE OR ALTER VIEW dbo\.(\w+)")
ALPACA_ERRORS = (APIError, requests.RequestException, PriceUnavailable)
READ_ERRORS = (*ALPACA_ERRORS, *UNREADABLE_ERRORS)
BLOCKS = (("trading_blocked", "trading is blocked"), ("account_blocked", "the account is blocked"))
RESULTS = {PASSED: "settings, secrets, strategies and connections passed (not checked: the FMP key, and whether "
                   "the bot may post in its Discord channels)",
           PROBLEM_FOUND: "fix the problems above before deploying",
           NOT_FULLY_CHECKED: "not fully checked, see above"}

def show(status: str, text: str):
    """Print one line of the result, with every secret hidden"""
    print(redact(f"{status:<8} {text}"))

class DatabaseAnswer(NamedTuple):
    """What the database said: the strategy checks, and what couldn't be read

    not_read is why the strategies' rows weren't read (None: they were), refused whether waiting won't fix that, lacks
    what the database is missing and not_compared why that couldn't be told (None: it was).
    """
    checks: list
    not_read: str | None = None
    refused: bool = False
    lacks: tuple = ()
    not_compared: str | None = None

def _listed(pattern, path: Path) -> list:
    """Return everything a SQL file lists; a file that lists nothing is an error, never "nothing is missing\""""
    found = pattern.findall(path.read_text(encoding="utf-8"))
    if not found:
        raise ValueError(f"nothing found in {path.name}. Expected the statements that create the tables or views")
    return found

def missing_parts(conn) -> list:
    """Return what the code needs and the database doesn't show: a table, table.column, a view or a skip reason"""
    rows = conn.cursor().execute("SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                                 "WHERE TABLE_SCHEMA = 'dbo'").fetchall()
    built = {(table, column) for table, column in rows}
    tables = {table for table, _ in built}
    missing = set()
    for table, body in _listed(TABLE, SCHEMA_FILE):
        if table not in tables:
            missing.add(table)
            continue
        missing |= {f"{table}.{column}" for column in COLUMN.findall(body) if (table, column) not in built}
    missing |= {view for view in _listed(VIEW, VIEWS_FILE) if view not in tables}
    codes = {row[0] for row in conn.cursor().execute("SELECT code FROM skip_reasons").fetchall()}
    return sorted(missing | {f"skip reason {code}" for code in SKIP_PRIORITY if code not in codes})

def read_checks(strategies: list, profile: dict, connect, check, missing, environment: str) -> DatabaseAnswer:
    """Return what the database says about the strategies and what it lacks

    Without the rows the classes alone are checked. A database that answers but refuses the rows (a missing grant or
    table) is a fault: startup couldn't load any strategy. Failing to compare the tables is neither.
    """
    try:
        conn = connect()
    except CONNECT_ERRORS as error:
        return DatabaseAnswer(check_classes(strategies, profile, environment), not_read=f"{type(error).__name__}: {error}")
    lacks, not_compared = (), None
    try:
        try:
            lacks = tuple(missing(conn))
        except Exception as error:
            health_log.error("Comparing the database with the SQL files failed", exc_info=error)
            not_compared = f"{type(error).__name__}: {error}"
        return DatabaseAnswer(check(conn, strategies, profile, environment), lacks=lacks, not_compared=not_compared)
    except pyodbc.Error as error:
        return DatabaseAnswer(check_classes(strategies, profile, environment), not_read=f"{type(error).__name__}: {error}",
                              refused=not is_connection_error(error), lacks=lacks, not_compared=not_compared)
    finally:
        try:
            conn.close()
        except pyodbc.Error as error:
            db_log.warning(f"Couldn't close the pre-deploy check's connection: {error}")

def _failure(error) -> tuple:
    """Return (status, why) for a failed Alpaca call: PROBLEM when Alpaca refused it, else MISSING"""
    cause = (error.__cause__ or error) if isinstance(error, PriceUnavailable) else error
    code = getattr(cause, "status_code", None)
    if code is None and isinstance(cause, UNREADABLE_ERRORS):
        return "MISSING", f"answer couldn't be read ({type(cause).__name__}: {cause})"
    if code is None or code == 429 or code >= 500:
        return "MISSING", f"didn't answer ({type(cause).__name__}: {cause})"
    return "PROBLEM", f"refused ({code}: {cause})"

def _account_state(account) -> tuple:
    """Return (status, why) for the account Alpaca sent: OK only when it's active and nothing is blocked"""
    try:
        status = getattr(account.status, "value", account.status)
        wrong = [said for field, said in BLOCKS if getattr(account, field)]
    except UNREADABLE_ERRORS as error:
        return "MISSING", f"the account's answer couldn't be read ({type(error).__name__})"
    if status != "ACTIVE":
        wrong.insert(0, f"account status {status}")
    if wrong:
        return "PROBLEM", f"accepted, but {', '.join(wrong)}"
    return "OK", "account active, trading allowed"

def _check_data(trading, data, settings, now, calendar, candles, latest) -> list:
    """Ask for the market ticker's newest candle at the plan's smallest time frame and its latest trade"""
    profile = settings.profile
    plan = f"Alpaca data ({settings.market_data_plan} plan): {MARKET_TICKER}"
    time_frame = min((name for name in TIME_FRAMES if is_allowed(name, profile)), key=to_minutes)
    wanted = f"{plan} {time_frame} candles on {profile['feed']}"
    traded = f"{plan} latest trade on {profile['price_feed']}"
    start, end = calendar_range(ny_date(now), [], settings.calendar_margin_days, CALENDAR_DAYS_AHEAD,
                                trading_days=trading_days_needed(time_frame, 1))
    results, days = [], None
    try:
        days = calendar(trading, start, end)
    except READ_ERRORS as error:
        status, why = _failure(error)
        results.append((status, f"Alpaca calendar: {why}"))
    else:
        if not days:
            results.append(("MISSING", "Alpaca calendar: no trading days came back"))
    if days:
        try:
            count = len(candles(data, [MARKET_TICKER], time_frame, 1, profile, now, days).get(MARKET_TICKER, ()))
            results.append(("OK", f"{wanted}, {count} candle" if count else f"{wanted}, none yet"))
        except READ_ERRORS as error:
            status, why = _failure(error)
            results.append((status, f"{wanted}: {why}"))
    else:
        results.append(("MISSING", f"{wanted}: not checked, no calendar"))
    try:
        found = MARKET_TICKER in latest(data, [MARKET_TICKER], profile["price_feed"])
        results.append(("OK", f"{traded}, {'found' if found else 'none yet'}"))
    except READ_ERRORS as error:
        status, why = _failure(error)
        results.append((status, f"{traded}: {why}"))
    return results

def _check_alpaca(env, settings, now, build_trading, build_data, calendar, candles, latest) -> list:
    """Check Alpaca accepts the environment's keys, then that it serves the data plan"""
    mode = env.trading_mode
    api_key, secret_key = (credentials.get(name) for name in credentials.alpaca_key_names(mode))
    if not (api_key and secret_key):
        return [("MISSING", f"Alpaca {mode}: not checked, its keys aren't set")]
    trading = build_trading(api_key=api_key, secret_key=secret_key, paper=mode == "paper",
                            max_calls=settings.trading_max_calls("bot", mode))
    try:
        status, why = _account_state(trading.get_account())
    except READ_ERRORS as error:
        status, why = _failure(error)
        if status == "PROBLEM":
            return [(status, f"Alpaca {mode} keys: {why}"),
                    ("MISSING", "Alpaca data: not checked, the keys were refused")]
    data = build_data(api_key=api_key, secret_key=secret_key, max_calls=settings.data_max_calls)
    return [(status, f"Alpaca {mode} keys: {why}"), *_check_data(trading, data, settings, now, calendar, candles,
                                                                 latest)]

def check_connections(env, settings, *, now=None, build_trading=create_alpaca_trading_client,
                      build_data=create_alpaca_shd_client, calendar=get_calendar, candles=get_candles,
                      latest=get_latest_trades, http_get=requests.get) -> list:
    """Check Alpaca accepts the keys and serves the data plan, then Discord's token and channels; reads only

    An Alpaca check that breaks is one MISSING line, so Discord's lines and an earlier problem still count.

    Returns:
        [(status, text)], status OK, PROBLEM, MISSING (not checked) or SKIP
    """
    discord = check_connection(env.discord, credentials.get("DISCORD_BOT_TOKEN"), DISCORD_ROUTES, http_get=http_get)
    try:
        alpaca = _check_alpaca(env, settings, utc_now() if now is None else now, build_trading, build_data, calendar,
                               candles, latest)
    except Exception as error:
        health_log.error("The pre-deploy Alpaca check itself failed", exc_info=error)
        alpaca = [("MISSING", f"Alpaca: the check itself failed ({type(error).__name__}: {error})")]
    return [*alpaca, *discord]

def is_blocked(check) -> bool:
    """Return True for a strategy its ENVIRONMENTS keeps out of this environment that holds nothing here"""
    return check.blocked and not check.holds

def describe(check, rows_read: bool) -> str:
    """Return one strategy's line: its name, time frame, mode and what's wrong"""
    if not rows_read:
        state = "row not checked"
    elif check.is_new:
        state = "new: will be registered in shadow mode"
    else:
        state = check.mode or "no row"
    line = f"{check.name}  {check.time_frame}  {state}"
    if check.can_run:
        return line
    line += f": {check.reason}"
    if check.open_positions or check.working_buys:
        line += (f" ({check.open_positions} open position(s), {check.working_buys} working buy(s): its sells won't "
                 "run)")
    return line

def main(argv=None, *, load=load_environment, connect=get_connection, check=check_strategies, classes=ALL,
         raw=None, missing=missing_parts, connections=check_connections) -> int:
    """Check one environment, print what was found and return the exit code; a check that breaks proves nothing"""
    parser = argparse.ArgumentParser(description="Check the settings and strategies before deploying")
    parser.add_argument("--env", choices=tuple(ENVIRONMENT_FILES), required=True)
    args = parser.parse_args(argv)
    try:
        code = run_checks(load(args.env), connect, check, classes, configured() if raw is None else raw, missing,
                          connections)
    except IdentityError as error:
        show("REFUSED", f"the {args.env} environment didn't load: {error}. Nothing was checked")
        return REFUSED_EXIT_CODE
    except Exception as error:
        health_log.error("The pre-deploy check itself failed", exc_info=error)
        show("MISSING", f"the check itself failed ({type(error).__name__}: {error}); logs/predeploy_check/health.log "
                        "has the details")
        code = NOT_FULLY_CHECKED
    print(f"\nResult: {RESULTS[code]}")
    return code

def run_checks(env, connect, check, classes: list, raw: dict, missing, connections) -> int:
    """Check the settings, secrets, strategies and connections, print each result and return the exit code"""
    secret_problems = [problem for process in PROCESSES for problem in missing_secret_problems(process, env)]

    print(f"Pre-deploy check: {env.label}\n\nSettings and secrets")
    settings, setting_problems = check_app_settings(raw, environment=env.name)
    problems = list(dict.fromkeys([*env.problems, *setting_problems, *secret_problems]))
    for problem in problems:
        show("PROBLEM", problem)
    if not problems:
        show("OK", f"data plan {settings.market_data_plan}")

    print("\nStrategies")
    strategies, unbuildable = build_strategies(classes)
    for problem in unbuildable:
        show("PROBLEM", problem)
    checks, not_read, refused, lacks, not_compared = read_checks(strategies, settings.profile, connect, check, missing,
                                                                 settings.environment)
    passed = "CLASS OK" if not_read else "OK"
    for found in checks:
        status = passed if found.can_run else "BLOCKED" if is_blocked(found) else "PROBLEM"
        show(status, describe(found, rows_read=not_read is None))
    if not classes:
        show("MISSING", "strategies.ALL is empty: there's no strategy to check or run")
    if lacks:
        show("PROBLEM", f"the database is missing (or the bot isn't allowed to see) {', '.join(lacks)}: run the new "
                        "files in sql/migrations, then sql/views.sql")
    if not_compared:
        show("MISSING", f"the tables and views weren't compared with the SQL files ({not_compared})")
    if refused:
        show("PROBLEM", f"the database refused a read, so no strategy would load ({not_read})")
    elif not_read:
        show("MISSING", "the database didn't answer, so no row was compared and rows with no class weren't looked for "
                        f"({not_read})")

    print("\nConnections")
    reached = connections(env, settings)
    for status, text in reached:
        show(status, text)
    statuses = {status for status, _ in reached}

    if (problems or unbuildable or refused or lacks
            or not all(found.can_run or is_blocked(found) for found in checks)
            or "PROBLEM" in statuses):
        return PROBLEM_FOUND
    return NOT_FULLY_CHECKED if not_read or not_compared or not classes or "MISSING" in statuses else PASSED

if __name__ == "__main__":
    sys.exit(main())
