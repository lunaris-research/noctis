"""
predeploy_check.py
Pre-deploy check: finds what the bot's startup would skip or replace, before it's deployed. Checks the app settings and
every strategy (its settings, and its row in the strategies table) with the same code startup uses, that every secret is
set and that the database has every table and column of sql/schema.sql, every view of sql/views.sql and every skip
reason, and prints the result. Reads only: it saves nothing, sends nothing and never shows a budget or a secret.

Doesn't check the Alpaca or Discord connection yet, nor whether a view is the newest version of itself.

Run from the repo root with the venv (the owner runs it; Claude never does):
    python scripts/tools/predeploy_check.py --env dev      on your computer, before deploying
    python scripts/tools/predeploy_check.py --env prod     on the server, before the bot starts

Exit code 0 = everything passed, 1 = a problem was found, 3 = no problem found but not everything could be checked (the
database didn't answer, there are no strategies, or the check itself broke: logs/health.log has the details), 78 = the
environment didn't load, nothing checked.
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
import pyodbc

#Local Imports
from app import (IdentityError, build_strategies, check_app_settings, configured, load_environment,
                 missing_secret_problems)
from config.constants import ENVIRONMENT_FILES, REFUSED_EXIT_CODE, SKIP_PRIORITY
from logger import db_log, health_log, redact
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
RESULTS = {PASSED: "settings, secrets and strategies passed (the Alpaca and Discord connections aren't checked)",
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

def read_checks(strategies: list, profile: dict, connect, check, missing) -> DatabaseAnswer:
    """Return what the database says about the strategies and what it lacks

    Without the rows the classes alone are checked. A database that answers but refuses the rows (a missing grant or
    table) is a fault: startup couldn't load any strategy. Failing to compare the tables is neither.
    """
    try:
        conn = connect()
    except CONNECT_ERRORS as error:
        return DatabaseAnswer(check_classes(strategies, profile), not_read=f"{type(error).__name__}: {error}")
    lacks, not_compared = (), None
    try:
        try:
            lacks = tuple(missing(conn))
        except Exception as error:
            health_log.error("Comparing the database with the SQL files failed", exc_info=error)
            not_compared = f"{type(error).__name__}: {error}"
        return DatabaseAnswer(check(conn, strategies, profile), lacks=lacks, not_compared=not_compared)
    except pyodbc.Error as error:
        return DatabaseAnswer(check_classes(strategies, profile), not_read=f"{type(error).__name__}: {error}",
                              refused=not is_connection_error(error), lacks=lacks, not_compared=not_compared)
    finally:
        try:
            conn.close()
        except pyodbc.Error as error:
            db_log.warning(f"Couldn't close the pre-deploy check's connection: {error}")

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
         raw=None, missing=missing_parts) -> int:
    """Check one environment, print what was found and return the exit code; a check that breaks proves nothing"""
    parser = argparse.ArgumentParser(description="Check the settings and strategies before deploying")
    parser.add_argument("--env", choices=tuple(ENVIRONMENT_FILES), required=True)
    args = parser.parse_args(argv)
    try:
        code = run_checks(load(args.env), connect, check, classes, configured() if raw is None else raw, missing)
    except IdentityError as error:
        show("REFUSED", f"the {args.env} environment didn't load: {error}. Nothing was checked")
        return REFUSED_EXIT_CODE
    except Exception as error:
        health_log.error("The pre-deploy check itself failed", exc_info=error)
        show("MISSING", f"the check itself failed ({type(error).__name__}: {error}); logs/health.log has the details")
        code = NOT_FULLY_CHECKED
    print(f"\nResult: {RESULTS[code]}")
    return code

def run_checks(env, connect, check, classes: list, raw: dict, missing) -> int:
    """Check the settings, the secrets and the strategies, print each result and return the exit code"""
    secret_problems = [problem for process in PROCESSES for problem in missing_secret_problems(process, env)]

    print(f"Pre-deploy check: {env.label}\n\nSettings and secrets")
    settings, setting_problems = check_app_settings(raw)
    problems = list(dict.fromkeys([*env.problems, *setting_problems, *secret_problems]))
    for problem in problems:
        show("PROBLEM", problem)
    if not problems:
        show("OK", f"data plan {settings.market_data_plan}")

    print("\nStrategies")
    strategies, unbuildable = build_strategies(classes)
    for problem in unbuildable:
        show("PROBLEM", problem)
    checks, not_read, refused, lacks, not_compared = read_checks(strategies, settings.profile, connect, check, missing)
    passed = "CLASS OK" if not_read else "OK"
    for found in checks:
        show(passed if found.can_run else "PROBLEM", describe(found, rows_read=not_read is None))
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

    if problems or unbuildable or refused or lacks or not all(found.can_run for found in checks):
        return PROBLEM_FOUND
    return NOT_FULLY_CHECKED if not_read or not_compared or not classes else PASSED

if __name__ == "__main__":
    sys.exit(main())
