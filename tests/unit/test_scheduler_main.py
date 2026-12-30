"""
test_scheduler_main.py
Unit tests for the scheduler's start: the dev-only check, the jobs file, the market calendar, the tickets, the day's
record and old reports, with everything outside faked
"""

#Standard Library
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
import json
import os

#Third Party Libraries
from alpaca.common.exceptions import APIError
import pytest
import requests

#Local Imports
from app import Environment, IdentityError, check_app_settings, configured, environment, load_dev
from config.constants import DISCORD_ROUTES
import credentials
from data import get_calendar as real_get_calendar
import notifications
import scheduler
import scheduling.outside
from scheduling.jobs_file import CALENDAR_WAIT_MINUTES, KEEP_REPORTS_DAYS
from scheduling.outside import Outside
from scheduling.processes import RunResult
from scheduling.state import take_lock, write_lock_day
from scheduling.tickets import Ticket

NOW = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 15)
CALENDAR = {TODAY: {"open": datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc),
                    "close": datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)}}
JOBS = 'JOBS = [{"name": "audit", "script": "paper_audit_check.py", "at": "close+20m"}]\n'
DEV = Environment(name="dev", trading_mode="paper", settings_file=".env.dev")

@pytest.fixture(autouse=True)
def fresh_environment(monkeypatch):
    """Put back this process's entered environment after each test"""
    monkeypatch.setattr(environment, "_current", None)

class FakeTickets:
    """Keeps the jobs tickets were asked for"""

    def __init__(self):
        self.reported = []

    def report(self, job_name, body):
        self.reported.append(job_name)
        return Ticket("opened", 1)

class Started:
    """Everything main reached outside, faked, and what it was asked"""

    def __init__(self, tmp_path, *, jobs=JOBS, calendar=CALENDAR, secrets=None, load=lambda name: DEV, run=None,
                 make_tickets=None, configure_problems=()):
        self.alerts = []
        self.critical = []
        self.now = NOW
        self.calendar_reads = 0
        self.configured = []
        self.ran = []
        self.tokens = []
        self.tickets = FakeTickets()
        self.tools = tmp_path / "tools"
        self.tools.mkdir()
        (self.tools / "paper_audit_check.py").write_text("", encoding="utf-8")
        self.jobs_path = tmp_path / "jobs.py"
        if jobs is not None:
            self.jobs_path.write_text(jobs, encoding="utf-8")
        self.reports = tmp_path / "reports"
        secrets = {"DISCORD_BOT_TOKEN": "fake-discord", "GITHUB_TOKEN": "fake-github"} if secrets is None else secrets

        def get_calendar(client, start, end):
            self.calendar_reads += 1
            answer = calendar
            if isinstance(calendar, list):
                answer = calendar[min(self.calendar_reads, len(calendar)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        def record_run(job, report_path, header):
            self.ran.append((job.name, header))
            return run(self) if run else RunResult("passed", exit_code=0)

        def sleep(seconds):
            self.now += timedelta(seconds=seconds)

        def keep_token(token):
            self.tokens.append(token)
            return self.tickets

        self.outside = Outside(
            load=load,
            configure=lambda *args, **kwargs: self.configured.append((args, kwargs)) or list(configure_problems),
            configure_secrets=lambda name, source: None, notify=self.alerts.append,
            notify_critical=lambda message: self.critical.append(message) or True, retry=lambda: 0,
            get_secret=secrets.get, trading_client=lambda: "paper client",
            calendar=get_calendar, clock=lambda: self.now, sleep=sleep, run=record_run,
            make_tickets=make_tickets or keep_token)

    def main(self, argv=()):
        """Run main against the fakes and return its exit code"""
        return scheduler.main(list(argv), outside=self.outside, jobs_path=self.jobs_path, tools_dir=self.tools,
                              report_dir=self.reports)

    def refused(self) -> int:
        """Run main, expecting it to exit by itself; return the exit code"""
        with pytest.raises(SystemExit) as stopped:
            self.main()
        return stopped.value.code

def dev_with_database(name: str):
    """Return the real dev check, over a dev environment whose DB_NAME is this"""
    return partial(load_dev, load=lambda _: DEV, environ={"DB_NAME": name})

def test_main_refuses_when_the_dev_environment_doesnt_load(tmp_path):
    """Exit 78 and run nothing when the dev environment doesn't load"""
    def refuse(name):
        raise IdentityError("dev runs only on paper")
    started = Started(tmp_path, load=refuse)

    code = started.refused()

    assert (code, started.ran) == (78, [])
    assert len(started.critical) == 1
    assert "dev runs only on paper" in started.critical[0]

def test_main_refuses_any_database_but_noctis_dev(tmp_path):
    """Exit 78 and run nothing when DB_NAME isn't noctis_dev, so a job never reaches another database"""
    started = Started(tmp_path, load=dev_with_database("noctis_prod"))

    code = started.refused()

    assert (code, started.ran) == (78, [])
    assert "noctis_prod" in started.critical[0]

def test_main_sets_up_discord_for_dev_saving_what_fails(tmp_path):
    """Point Discord at the dev channels with the bot token, under the name that keeps failed messages for resending"""
    started = Started(tmp_path)

    started.main()

    args, kwargs = started.configured[0]
    assert args[:2] == ("dev", "fake-discord")
    assert kwargs == {"process": "scheduler", "label": "dev"}

def test_main_exits_2_and_alerts_on_a_bad_jobs_file(tmp_path):
    """Exit 2 with one alert listing the problems, and run nothing, when the jobs file can't be used"""
    started = Started(tmp_path, jobs='JOBS = [{"name": "audit"}]\n')

    code = started.main()

    assert (code, started.ran) == (2, [])
    assert started.alerts[0].startswith("Scheduler: jobs.py can't be used, so nothing runs")
    assert "is missing 'script'" in started.alerts[0]

def test_main_exits_2_when_the_jobs_file_is_missing(tmp_path):
    """Exit 2 and run nothing when there's no jobs file"""
    started = Started(tmp_path, jobs=None)

    code = started.main()

    assert (code, started.ran) == (2, [])

def test_main_runs_nothing_on_a_day_the_market_is_closed(tmp_path):
    """Say the market is closed and exit 0 without running a job on a weekend or holiday"""
    started = Started(tmp_path, calendar={})

    code = started.main()

    assert (code, started.ran) == (0, [])
    assert started.alerts == ["Scheduler: the market is closed today (2026-12-15), so nothing runs."]

@pytest.mark.parametrize("error", [requests.ConnectionError("no route"), ValueError("bad answer"),
                                   credentials.MissingSecret("no paper key"), APIError("{}")])
def test_main_alerts_and_runs_nothing_when_the_calendar_cant_be_read(tmp_path, error):
    """Alert and exit 1, running nothing, when Alpaca's calendar can't be read"""
    started = Started(tmp_path, calendar=error)

    code = started.main()

    assert (code, started.ran) == (1, [])
    assert started.alerts[0].startswith("Scheduler can't read Alpaca's market calendar")
    assert "nothing runs today" in started.alerts[-1]
    assert started.now - NOW >= timedelta(minutes=CALENDAR_WAIT_MINUTES)

def test_main_runs_the_day_with_each_jobs_time(tmp_path):
    """Run each job at its time from today's calendar and save the day's record in the reports folder"""
    started = Started(tmp_path)

    code = started.main()

    name, header = started.ran[0]
    record = json.loads((started.reports / "scheduler_2026-12-15.json").read_text(encoding="utf-8"))
    assert (code, name, record["audit"]["state"]) == (0, "audit", "passed")
    assert "Started: 2026-12-15 16:20 New York" in header

def test_main_makes_tickets_with_the_github_token(tmp_path):
    """Open a failed job's ticket with the token from the secret store"""
    started = Started(tmp_path, run=lambda started: RunResult("failed", exit_code=1))

    started.main()

    assert (started.tokens, started.tickets.reported) == (["fake-github"], ["audit"])

def test_main_runs_without_tickets_when_there_is_no_github_token(tmp_path):
    """Run the day with tickets off when the secret store has no GitHub token"""
    started = Started(tmp_path, secrets={"DISCORD_BOT_TOKEN": "fake-discord"})

    started.main()

    assert (len(started.ran), started.tokens) == (1, [])
    assert any("GitHub tickets are off" in alert for alert in started.alerts)

def test_main_check_prints_the_day_and_runs_nothing(tmp_path, capsys):
    """With --check, print each job's time today and run nothing, sending no alert"""
    started = Started(tmp_path)

    code = started.main(["--check"])

    assert (code, started.ran, started.alerts) == (0, [], [])
    assert "audit" in capsys.readouterr().out

def test_main_check_exits_2_on_a_bad_jobs_file_without_an_alert(tmp_path):
    """With --check, print the jobs file's problems and exit 2 without an alert"""
    started = Started(tmp_path, jobs="JOBS = 5\n")

    code = started.main(["--check"])

    assert (code, started.alerts) == (2, [])

def test_main_alerts_and_stops_on_a_record_it_cant_read(tmp_path):
    """Alert and exit 1 without running anything when the day's record can't be read"""
    started = Started(tmp_path)
    started.reports.mkdir()
    (started.reports / "scheduler_2026-12-15.json").write_text("{broken", encoding="utf-8")

    code = started.main()

    assert (code, started.ran) == (1, [])
    assert "couldn't be read" in started.alerts[-1]

def test_main_alerts_when_the_day_crashes(tmp_path):
    """Alert with the error and exit 1 when running the day raises something unexpected"""
    def crash(token):
        raise RuntimeError("boom")
    started = Started(tmp_path, make_tickets=crash)

    code = started.main()

    assert code == 1
    assert started.alerts[-1].startswith("Scheduler crashed (RuntimeError: boom)")

def test_main_runs_nothing_while_another_scheduler_runs(tmp_path):
    """Exit 0 without running the day when another scheduler holds the lock, so no job runs twice at once"""
    started = Started(tmp_path)
    started.reports.mkdir()
    held = take_lock(started.reports / "scheduler.lock")
    write_lock_day(held, TODAY)

    try:
        code = started.main()
    finally:
        held.close()

    assert (code, started.ran, started.alerts) == (0, [], [])

def test_main_deletes_old_scheduler_reports_before_the_day(tmp_path):
    """Delete scheduler reports older than KEEP_REPORTS_DAYS before running the day"""
    started = Started(tmp_path)
    started.reports.mkdir()
    old = started.reports / "scheduler_audit_20261001_1620.txt"
    old.write_text("old", encoding="utf-8")
    stamp = (NOW - timedelta(days=KEEP_REPORTS_DAYS + 1)).timestamp()
    os.utime(old, (stamp, stamp))

    started.main()

    assert not old.exists()

def test_main_waits_for_the_network_after_a_restart(tmp_path):
    """Ask for the calendar again until it answers, so a computer that starts before its Wi-Fi still runs the day"""
    down = requests.ConnectionError("no network yet")
    started = Started(tmp_path, calendar=[down, down, down, CALENDAR])

    code = started.main()

    assert (code, len(started.ran), started.calendar_reads) == (0, 1, 4)
    about_calendar = [alert for alert in started.alerts if "calendar" in alert]
    assert len(about_calendar) == 2
    assert "reads Alpaca's market calendar again" in about_calendar[1]

def test_main_stays_quiet_about_one_failed_calendar_read(tmp_path):
    """Send no alert about the calendar when it answers at the second try"""
    started = Started(tmp_path, calendar=[requests.ConnectionError("blip"), CALENDAR])

    started.main()

    assert len(started.ran) == 1
    assert not any("calendar" in alert for alert in started.alerts)

def test_main_check_asks_for_the_calendar_once(tmp_path, capsys):
    """With --check, print that the calendar can't be read and exit 1 without waiting or alerting"""
    started = Started(tmp_path, calendar=requests.ConnectionError("no route"))

    code = started.main(["--check"])

    assert (code, started.calendar_reads, started.alerts) == (1, 1, [])
    assert "couldn't be read" in capsys.readouterr().out

def test_main_check_prints_a_refusal_without_an_alert(tmp_path, capsys):
    """With --check, print why the scheduler would refuse, exit 78 and alert nobody"""
    started = Started(tmp_path, load=dev_with_database("noctis_prod"))

    code = started.main(["--check"])

    assert (code, started.critical, started.alerts) == (78, [], [])
    assert "noctis_prod" in capsys.readouterr().out

def test_main_alerts_when_starting_fails_unexpectedly(tmp_path):
    """Alert and exit 1 when something other than the identity check fails before the day"""
    def crash(name):
        raise RuntimeError("surprise")
    started = Started(tmp_path, load=crash)

    code = started.main()

    assert code == 1
    assert started.alerts[-1].startswith("Scheduler crashed (RuntimeError: surprise)")

def test_main_alerts_once_on_settings_problems(tmp_path):
    """Alert bad Discord routes and settings problems once, not again at the next start"""
    started = Started(tmp_path, configure_problems=["No routes for environment 'dev'"])

    started.main()
    started.main()

    assert sum("No routes for environment 'dev'" in alert for alert in started.alerts) == 1

def test_main_logs_that_alerts_cant_go_out_without_a_discord_token(tmp_path, caplog):
    """Log an error and still run the day when there's no Discord token"""
    started = Started(tmp_path, secrets={})

    started.main()

    assert len(started.ran) == 1
    assert any("DISCORD_BOT_TOKEN" in record.getMessage() for record in caplog.records)

def test_main_starts_the_next_day_when_the_old_one_ran_past_midnight(tmp_path):
    """Run the new day when the computer slept past midnight, since Windows won't start a second scheduler"""
    tomorrow = TODAY + timedelta(days=1)
    both = {day: {name: at + (day - TODAY) for name, at in CALENDAR[TODAY].items()} for day in (TODAY, tomorrow)}
    def sleep_to_the_next_morning(started):
        if len(started.ran) == 1:
            started.now = NOW + timedelta(days=1)
        return RunResult("passed", exit_code=0)
    started = Started(tmp_path, calendar=both, run=sleep_to_the_next_morning)

    code = started.main()

    assert (code, len(started.ran)) == (0, 2)
    assert sorted(path.name for path in started.reports.glob("scheduler_2026*.json")) == [
        "scheduler_2026-12-15.json", "scheduler_2026-12-16.json"]

def test_main_alerts_when_an_older_scheduler_still_holds_the_lock(tmp_path):
    """Alert and exit 1 when a scheduler from an earlier day is still running, since today's jobs won't run"""
    started = Started(tmp_path)
    started.reports.mkdir()
    held = take_lock(started.reports / "scheduler.lock")
    write_lock_day(held, TODAY - timedelta(days=1))

    try:
        code = started.main()
    finally:
        held.close()

    assert (code, started.ran) == (1, [])
    assert "2026-12-14" in started.alerts[0]

def test_main_reads_todays_hours_from_alpacas_calendar(tmp_path):
    """Time the jobs from the real calendar reader's answer, an early close included"""
    class Day:
        date, open, close = TODAY, datetime(2026, 12, 15, 9, 30), datetime(2026, 12, 15, 13, 0)
    class Client:
        def get_calendar(self, request):
            return [Day()]
    started = Started(tmp_path)
    started.outside = replace(started.outside, calendar=real_get_calendar, trading_client=Client)

    code = started.main()

    assert code == 0
    assert "Started: 2026-12-15 13:20 New York" in started.ran[0][1]

def test_the_real_alert_goes_to_devs_health_channel(tmp_path, monkeypatch):
    """Post through the real alert sender to the dev health channel, with the arguments main sets Discord up with"""
    posts = []
    class Answer:
        status_code, ok = 200, True
    def post(url, **kwargs):
        posts.append(url)
        return Answer()
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    outside = Outside()

    problems = outside.configure("dev", "fake-discord-token", DISCORD_ROUTES, process=scheduler.PROCESS,
                                 log_dir=tmp_path, http_post=post)
    sent = outside.notify("Scheduler started: 1 job today.")

    assert (problems, sent, len(posts)) == ([], True, 1)
    assert DISCORD_ROUTES["dev"]["*"] in posts[0]

def test_an_alert_discord_doesnt_take_is_resent(tmp_path, monkeypatch):
    """Save an alert Discord didn't take and post it at the next retry"""
    answers, posts = [requests.ConnectionError("no network")], []
    class Answer:
        status_code, ok = 200, True
    def post(url, **kwargs):
        if answers:
            raise answers.pop()
        posts.append(url)
        return Answer()
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    outside = Outside()
    outside.configure("dev", "fake-discord-token", DISCORD_ROUTES, process=scheduler.PROCESS, log_dir=tmp_path,
                      http_post=post)

    sent = outside.notify("Scheduler: job audit exited with code 1.")
    resent = outside.retry()

    assert (sent, resent, len(posts)) == (False, 1, 1)

def test_check_and_the_real_run_give_the_same_reason(tmp_path, capsys):
    """Print with --check exactly what the day's alert would say when nothing can run"""
    started = Started(tmp_path, calendar={})

    started.main(["--check"])
    started.main()

    assert started.alerts == [f"Scheduler: {capsys.readouterr().out.strip()}"]

def test_outside_loads_only_the_dev_database():
    """Load the environment through the dev check by default, so no job reaches another database"""
    assert Outside().load is load_dev

def test_the_schedulers_paper_client_takes_the_bots_trading_share(monkeypatch):
    """Build the scheduler's paper client with the bot's share, since the scheduler never runs beside the bot"""
    settings, _ = check_app_settings(configured(), environment="dev")
    built = []
    monkeypatch.setattr(scheduling.outside.credentials, "require", lambda name: f"fake-{name}")
    monkeypatch.setattr(scheduling.outside, "create_alpaca_trading_client", lambda **options: built.append(options))

    scheduling.outside.paper_trading_client()

    assert built == [{"api_key": "fake-ALPACA_API_KEY_PAPER", "secret_key": "fake-ALPACA_SECRET_KEY_PAPER",
                      "paper": True, "max_calls": settings.trading_max_calls("bot", "paper")}]
