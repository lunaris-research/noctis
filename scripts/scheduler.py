"""
scheduler.py
Runs the owner's scheduled scripts on trading days, each as its own process, and reports every failure
"""

#Standard Library
import argparse
from datetime import date, timedelta
from functools import partial
from pathlib import Path
import sys

REPO_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_DIR / "src"))

#Third Party Libraries
from alpaca.common.exceptions import APIError
import requests

#Local Imports
from app import IdentityError, enter_environment, ny_date
import credentials
from config.constants import DISCORD_ROUTES, REFUSED_EXIT_CODE
from errors import UNREADABLE_ERRORS
from logger import health_log
from scheduling import (TOOLS_DIR, Day, DayRecord, KnownProblems, NothingRuns, Outside, Plan, Settings,
                        delete_old_reports, job_times, new_york, read_jobs, read_lock_day, take_lock, write_lock_day)

JOBS_PATH = REPO_DIR / "scripts" / "jobs.py"
REPORTS_DIR = REPO_DIR / "scripts" / "reports"
DEV_ENVIRONMENT = "dev"
PROCESS = "scheduler"
CALENDAR_ERRORS = (credentials.MissingSecret, APIError, requests.RequestException) + UNREADABLE_ERRORS

def main(argv=None, *, outside: Outside | None = None, jobs_path: Path = JOBS_PATH, tools_dir: Path = TOOLS_DIR,
         report_dir: Path = REPORTS_DIR) -> int:
    """Run today's jobs, or with --check only print when each would run

    Refuses (exits 78 by itself, with one critical alert) unless the dev environment loads and the database is
    noctis_dev. A jobs file that can't be used exits 2 and runs nothing. A day the market is closed runs nothing.

    Parameters:
        argv (list | None): The command-line arguments after the program name; None reads sys.argv
        outside (Outside | None): What it reaches outside; the real things by default
        jobs_path (Path): The owner's jobs file
        tools_dir (Path): The folder the jobs' scripts must be in
        report_dir (Path): Where the reports and the day's record go

    Returns:
        The exit code: 0 when the day ran (failed jobs are reported, not exit codes), 2 for a bad jobs file, 78 when
        --check would refuse, 1 when the day couldn't run
    """
    parser = argparse.ArgumentParser(description="Run the owner's scheduled scripts on trading days")
    parser.add_argument("--check", action="store_true", help="read the jobs file and print today's times; run nothing")
    args = parser.parse_args(argv)
    outside = outside or Outside()
    if args.check:
        return check_day(outside, jobs_path, tools_dir)
    try:
        env = enter_environment(PROCESS, ["--env", DEV_ENVIRONMENT], load=outside.load,
                                configure=outside.configure_secrets, configure_notifications=outside.configure,
                                notify=outside.notify_critical)
        token = outside.get_secret("DISCORD_BOT_TOKEN")
        problems = list(env.problems) + outside.configure(env.discord, token, DISCORD_ROUTES, process=PROCESS,
                                                          label=env.tag)
        if not token:
            health_log.error("DISCORD_BOT_TOKEN isn't in the secret store, so the scheduler can't send alerts: "
                             "failures are only in GitHub tickets, scripts/reports/ and this log")
        return run_days(outside, problems, jobs_path, tools_dir, report_dir)
    except Exception as error:
        message = (f"Scheduler crashed ({type(error).__name__}: {error}). Nothing more runs until it starts again: the "
                   f"next weekday morning, a restart, or by hand. logs/health.log has the details.")
        health_log.critical(message, exc_info=error)
        outside.notify(message)
        return 1

def check_day(outside: Outside, jobs_path: Path, tools_dir: Path) -> int:
    """Print when each job would run today, or why none would; run, alert and save nothing; return the exit code"""
    today = ny_date(outside.clock())
    try:
        outside.load(DEV_ENVIRONMENT)
        plan = plan_today(today, jobs_path, tools_dir, lambda settings: read_calendar(outside, today))
    except IdentityError as error:
        print(f"Refused: {error}.")
        return REFUSED_EXIT_CODE
    except NothingRuns as error:
        print(error)
        return error.exit_code
    for job in plan.in_time_order():
        print(f"{new_york(plan.times[job.name])}  {job.name}: {job.command} (time limit {job.time_limit_minutes} min)")
    return 0

def run_days(outside: Outside, problems: list, jobs_path: Path, tools_dir: Path, report_dir: Path) -> int:
    """Take the lock and run today; run the next day too when this one ended after midnight (Windows doesn't start a
    second scheduler while one runs, so nothing else would); return the last day's exit code"""
    report_dir.mkdir(parents=True, exist_ok=True)
    lock_path = report_dir / "scheduler.lock"
    today = ny_date(outside.clock())
    lock = take_lock(lock_path)
    if lock is None:
        return refuse_second(outside, read_lock_day(lock_path), today)
    try:
        known = KnownProblems(report_dir / "scheduler.state.json", outside.notify)
        if problems:
            listed = "; ".join(problems)
            known.broken("settings", f"Scheduler: settings problems, though the jobs still run: {listed}", listed)
        else:
            known.fixed("settings", "Scheduler: the settings problems are fixed.")
        while True:
            write_lock_day(lock, today)
            code = run_today(outside, known, today, jobs_path, tools_dir, report_dir)
            now = ny_date(outside.clock())
            if now == today:
                return code
            today = now
    finally:
        lock.close()

def refuse_second(outside: Outside, holder_day: date | None, today: date) -> int:
    """Stop a second scheduler: quietly while the first runs today, with an alert when it's stuck on another day"""
    if holder_day == today:
        health_log.info("Another scheduler is already running today's jobs, so this one stops")
        return 0
    return tell(outside, NothingRuns(f"one from {holder_day or 'an unknown day'} is still running and holds the lock, "
                                     f"so today's jobs don't run. End it in Task Scheduler, then start the task again."))

def run_today(outside: Outside, known: KnownProblems, today: date, jobs_path: Path, tools_dir: Path,
              report_dir: Path) -> int:
    """Plan and run one day, or alert why nothing runs; return the exit code"""
    try:
        plan = plan_today(today, jobs_path, tools_dir, partial(wait_for_calendar, outside, known, today))
        delete_old_reports(report_dir, plan.settings.keep_reports_days, outside.clock())
        record = DayRecord(report_dir / f"scheduler_{today}.json")
    except NothingRuns as error:
        return tell(outside, error)
    token = outside.get_secret("GITHUB_TOKEN")
    tickets = outside.make_tickets(token) if token else None
    Day(plan, record, outside, known, tickets, report_dir).run()
    return 0

def tell(outside: Outside, error: NothingRuns) -> int:
    """Log and alert why nothing runs; return its exit code"""
    message = f"Scheduler: {error}"
    (health_log.error if error.exit_code else health_log.info)(message)
    outside.notify(message)
    return error.exit_code

def plan_today(today: date, jobs_path: Path, tools_dir: Path, get_calendar) -> Plan:
    """Return the day's Plan from the jobs file and the market's hours

    Parameters:
        today (date): The New York date
        jobs_path (Path): The owner's jobs file
        tools_dir (Path): The folder the jobs' scripts must be in
        get_calendar (callable): get_calendar(settings) -> Alpaca's calendar for today, or raises NothingRuns

    Returns:
        The Plan

    Raises:
        NothingRuns when the jobs file or the calendar can't be used, or the market is closed
    """
    jobs_file = read_jobs(jobs_path, tools_dir)
    calendar = get_calendar(jobs_file.settings)
    if today not in calendar:
        raise NothingRuns(f"the market is closed today ({today}), so nothing runs.", exit_code=0)
    times = job_times(jobs_file.jobs, calendar[today]["open"], calendar[today]["close"])
    return Plan(jobs_file.jobs, jobs_file.settings, times)

def read_calendar(outside: Outside, today: date) -> dict:
    """Return Alpaca's calendar for today; raise NothingRuns when it can't be read"""
    try:
        return outside.calendar(outside.trading_client(), today, today)
    except CALENDAR_ERRORS as error:
        raise NothingRuns(f"Alpaca's market calendar couldn't be read ({type(error).__name__}: {error}), so nothing "
                          f"runs today.") from error

def wait_for_calendar(outside: Outside, known: KnownProblems, today: date, settings: Settings) -> dict:
    """Return Alpaca's calendar for today, asking again for calendar_wait_minutes (a computer can start before its
    Wi-Fi) and alerting from the second failure; raise NothingRuns when it still can't be read"""
    give_up = outside.clock() + timedelta(minutes=settings.calendar_wait_minutes)
    tries = 0
    while True:
        tries += 1
        try:
            calendar = read_calendar(outside, today)
        except NothingRuns as error:
            health_log.warning(f"Calendar try {tries}: {error.__cause__!r}")
            if tries > 1:
                known.broken("calendar", f"Scheduler can't read Alpaca's market calendar ({error.__cause__!r}). It "
                                         f"keeps trying for {settings.calendar_wait_minutes} min; no job runs until "
                                         f"it can.")
            if outside.clock() >= give_up:
                raise
        else:
            known.fixed("calendar", "Scheduler reads Alpaca's market calendar again.")
            return calendar
        outside.sleep(settings.check_every_seconds)
        outside.retry()

if __name__ == "__main__":
    sys.exit(main())
