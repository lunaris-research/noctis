"""
predeploy_check.py
Pre-deploy check: finds what the bot's startup would skip or replace, before it's deployed. Checks the app settings and
every strategy (its settings, and its row in the strategies table) with the same code startup uses, and that every secret
is set, and prints the result. Reads only: it saves nothing, sends nothing and never shows a budget or a secret.

Doesn't check the Alpaca or Discord connection yet.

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
import sys

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Third Party Libraries
import pyodbc

#Local Imports
from app import (IdentityError, build_strategies, check_app_settings, configured, load_environment,
                 missing_secret_problems)
from config.constants import ENVIRONMENT_FILES, REFUSED_EXIT_CODE
from logger import db_log, health_log, redact
from storage.connections import CONNECT_ERRORS, get_connection, is_connection_error
from strategies import ALL, check_classes, check_strategies

PASSED = 0
PROBLEM_FOUND = 1
NOT_FULLY_CHECKED = 3
PROCESSES = ("bot", "fill_stream")
RESULTS = {PASSED: "settings, secrets and strategies passed (the Alpaca and Discord connections aren't checked)",
           PROBLEM_FOUND: "fix the problems above before deploying",
           NOT_FULLY_CHECKED: "not fully checked, see above"}

def show(status: str, text: str):
    """Print one line of the result, with every secret hidden"""
    print(redact(f"{status:<8} {text}"))

def read_checks(strategies: list, profile: dict, connect, check) -> tuple:
    """Return (the strategy checks, why the rows weren't read, whether that's a fault waiting won't fix)

    Without the rows the classes alone are checked. A database that answers but refuses a read (a missing grant or
    table) is a fault: startup couldn't load any strategy.
    """
    try:
        conn = connect()
    except CONNECT_ERRORS as error:
        return check_classes(strategies, profile), f"{type(error).__name__}: {error}", False
    try:
        return check(conn, strategies, profile), None, False
    except pyodbc.Error as error:
        return check_classes(strategies, profile), f"{type(error).__name__}: {error}", not is_connection_error(error)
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
         raw=None) -> int:
    """Check one environment, print what was found and return the exit code; a check that breaks proves nothing"""
    parser = argparse.ArgumentParser(description="Check the settings and strategies before deploying")
    parser.add_argument("--env", choices=tuple(ENVIRONMENT_FILES), required=True)
    args = parser.parse_args(argv)
    try:
        code = run_checks(load(args.env), connect, check, classes, configured() if raw is None else raw)
    except IdentityError as error:
        show("REFUSED", f"the {args.env} environment didn't load: {error}. Nothing was checked")
        return REFUSED_EXIT_CODE
    except Exception as error:
        health_log.error("The pre-deploy check itself failed", exc_info=error)
        show("MISSING", f"the check itself failed ({type(error).__name__}: {error}); logs/health.log has the details")
        code = NOT_FULLY_CHECKED
    print(f"\nResult: {RESULTS[code]}")
    return code

def run_checks(env, connect, check, classes: list, raw: dict) -> int:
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
    checks, not_read, refused = read_checks(strategies, settings.profile, connect, check)
    passed = "CLASS OK" if not_read else "OK"
    for found in checks:
        show(passed if found.can_run else "PROBLEM", describe(found, rows_read=not_read is None))
    if not classes:
        show("MISSING", "strategies.ALL is empty: there's no strategy to check or run")
    if refused:
        show("PROBLEM", f"the database refused a read, so no strategy would load ({not_read})")
    elif not_read:
        show("MISSING", "the database didn't answer, so no row was compared and rows with no class weren't looked for "
                        f"({not_read})")

    if problems or unbuildable or refused or not all(found.can_run for found in checks):
        return PROBLEM_FOUND
    return NOT_FULLY_CHECKED if not_read or not classes else PASSED

if __name__ == "__main__":
    sys.exit(main())
