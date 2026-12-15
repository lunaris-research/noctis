"""
test_scheduler_day.py
Unit tests for running one trading day's jobs: order and waiting, the daily record, restarts, alerts and tickets, with
a fake clock, runner, alert sender and tickets
"""

#Standard Library
from datetime import datetime, timedelta, timezone
import json

#Third Party Libraries
import pytest

#Local Imports
import logger
from scheduling import state
from scheduling.day import Day
from scheduling.jobs_file import Job, Plan, Settings
from scheduling.outside import Outside
from scheduling.processes import RunResult
from scheduling.state import DayRecord, KnownProblems, write_safely
from scheduling.tickets import Ticket

DAY = datetime(2026, 12, 15, tzinfo=timezone.utc)
NINE = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)

def at(hour: int, minute: int = 0) -> datetime:
    """Return a New York clock time on the test day (winter, UTC-5) as UTC"""
    return datetime(2026, 12, 15, hour + 5, minute, tzinfo=timezone.utc)

class FakeClock:
    """A clock that only moves when sleep is called or a fake job runs"""

    def __init__(self, now: datetime):
        self.now = now
        self.sleeps = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)

class FakeRun:
    """Runs no process: keeps each call, takes each job's minutes off the clock and gives its queued result"""

    def __init__(self, clock: FakeClock, record_path, results=None, minutes=None):
        self.clock = clock
        self.record_path = record_path
        self.results = results or {}
        self.minutes = minutes or {}
        self.calls = []

    def __call__(self, job, report_path, header):
        if isinstance(self.results.get(job.name), Exception):
            raise self.results[job.name]
        state = json.loads(self.record_path.read_text(encoding="utf-8"))[job.name]["state"]
        self.calls.append({"name": job.name, "at": self.clock.now, "header": header, "report": report_path,
                           "state": state})
        self.clock.now += timedelta(minutes=self.minutes.get(job.name, 1))
        return self.results.get(job.name, RunResult("passed", exit_code=0))

class FakeTickets:
    """Keeps each ticket asked for and answers from a queue, ok by default"""

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.reported = []

    def report(self, job_name, body):
        self.reported.append((job_name, body))
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return Ticket("opened", len(self.reported))

def make_jobs(*entries) -> list:
    """Return (name, at) jobs, every one running paper_audit_check.py"""
    return [Job(name=name, script="paper_audit_check.py", args=(), at=when) for name, when in entries]

def run_day(tmp_path, jobs, times, *, now=NINE, results=None, minutes=None, tickets="ok", record=None, sleep=None,
            retry=lambda: 0, settings=Settings()):
    """Run one fake day; return (fake run, alerts, fake tickets, record path, summary)"""
    record_path = tmp_path / "scheduler_2026-12-15.json"
    if record is not None:
        record_path.write_text(json.dumps(record), encoding="utf-8")
    clock = FakeClock(now)
    run = FakeRun(clock, record_path, results, minutes)
    alerts = []
    fake_tickets = FakeTickets() if tickets == "ok" else tickets
    outside = Outside(clock=clock, sleep=sleep(clock) if sleep else clock.sleep, run=run, notify=alerts.append,
                      retry=retry)
    known = KnownProblems(tmp_path / "scheduler.state.json", alerts.append)
    summary = Day(Plan(jobs, settings, times), DayRecord(record_path), outside, known, fake_tickets, tmp_path).run()
    return run, alerts, fake_tickets, record_path, summary

def test_run_day_runs_jobs_in_time_order(tmp_path):
    """Run the jobs by their time, not their order in the file"""
    jobs = make_jobs(("late", "11:00"), ("early", "10:00"))

    run, *_ = run_day(tmp_path, jobs, {"late": at(11), "early": at(10)})

    assert [call["name"] for call in run.calls] == ["early", "late"]

def test_run_day_starts_each_job_at_its_time_never_before(tmp_path):
    """Wait until each job's time before starting it"""
    jobs = make_jobs(("audit", "10:30"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)})

    assert run.calls[0]["at"] == at(10, 30)

def test_run_day_sleeps_no_longer_than_check_every(tmp_path):
    """Sleep in steps of at most CHECK_EVERY_SECONDS, so a computer that slept still notices the time"""
    jobs = make_jobs(("audit", "10:30"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)}, settings=Settings(check_every_seconds=45))

    assert max(run.clock.sleeps) == 45

def test_run_day_runs_a_job_due_during_another_as_soon_as_it_ends(tmp_path):
    """Start a job whose time came during a longer job right after it, saying how late in its report header"""
    jobs = make_jobs(("long", "10:00"), ("short", "10:10"))

    run, *_ = run_day(tmp_path, jobs, {"long": at(10), "short": at(10, 10)}, minutes={"long": 30})

    assert run.calls[1]["at"] == at(10, 30)
    assert "20 min late" in run.calls[1]["header"]

def test_run_day_marks_a_job_running_in_the_record_while_it_runs(tmp_path):
    """Save the job as running before it starts, so a power cut leaves a trace"""
    jobs = make_jobs(("audit", "10:30"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)})

    assert run.calls[0]["state"] == "running"

def test_run_day_saves_each_jobs_result_in_the_record(tmp_path):
    """Save each finished job's outcome and exit code in the day's record"""
    jobs = make_jobs(("good", "10:00"), ("bad", "11:00"))

    *_, record_path, _ = run_day(tmp_path, jobs, {"good": at(10), "bad": at(11)},
                                 results={"bad": RunResult("failed", exit_code=2)})

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert [(record[name]["state"], record[name]["exit_code"]) for name in ("good", "bad")] == [("passed", 0),
                                                                                                ("failed", 2)]

def test_run_day_names_each_report_by_job_and_time(tmp_path):
    """Save each run's report as scheduler_<job>_<New York date and time>.txt in the reports folder"""
    jobs = make_jobs(("audit", "10:30"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)})

    assert run.calls[0]["report"] == tmp_path / "scheduler_audit_20261215_1030.txt"

def test_run_day_sends_a_start_alert_and_a_summary(tmp_path):
    """Say how many jobs run today when it starts, and how they went after the last one"""
    jobs = make_jobs(("good", "10:00"), ("bad", "11:00"))

    _, alerts, *_ = run_day(tmp_path, jobs, {"good": at(10), "bad": at(11)},
                            results={"bad": RunResult("failed", exit_code=1)})

    assert alerts[0].startswith("Scheduler started: 2 jobs today")
    assert alerts[-1].startswith("Scheduler done for 2026-12-15: 1 passed, 1 failed")

def test_run_day_sends_no_failure_alert_for_a_passing_job(tmp_path):
    """Send only the start alert and the summary when every job passes, and open no ticket"""
    jobs = make_jobs(("audit", "10:30"))

    _, alerts, tickets, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)})

    assert len(alerts) == 2
    assert tickets.reported == []

@pytest.mark.parametrize("result, words", [
    (("failed", 3, ""), "exited with code 3"),
    (("killed", None, "at the 3600 s time limit"), "was stopped at its 60 min time limit"),
    (("not_started", None, "(FileNotFoundError: gone)"), "couldn't start (FileNotFoundError: gone)"),
])
def test_run_day_alerts_once_for_each_failed_run(tmp_path, result, words):
    """Send one alert for a failed, killed or unstartable run, naming the job, what happened and its report"""
    outcome, code, detail = result
    jobs = make_jobs(("audit", "10:30"))

    _, alerts, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)},
                            results={"audit": RunResult(outcome, exit_code=code, detail=detail)})

    failures = [alert for alert in alerts if alert.startswith("Scheduler: job audit")]
    assert len(failures) == 1
    assert words in failures[0]
    assert "scheduler_audit_20261215_1030.txt" in failures[0]

def test_run_day_opens_a_ticket_with_only_safe_facts(tmp_path):
    """Give a ticket the job, script, times, result and report file, never the arguments or output"""
    jobs = [Job(name="audit", script="paper_audit_check.py", args=("--account", "PRIVATE"), at="10:30")]

    _, _, tickets, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)},
                                results={"audit": RunResult("failed", exit_code=1)})

    name, body = tickets.reported[0]
    assert name == "audit"
    for fact in ("paper_audit_check.py", "2026-12-15 10:30 New York", "failed, exit code 1",
                 "scheduler_audit_20261215_1030.txt"):
        assert fact in body
    assert "PRIVATE" not in body

def test_run_day_names_the_ticket_in_the_failure_alert(tmp_path):
    """Say in the failure alert which ticket was opened or commented on"""
    jobs = make_jobs(("audit", "10:30"))

    _, alerts, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)},
                            results={"audit": RunResult("failed", exit_code=1)})

    assert "ticket #1 opened" in alerts[1]

def test_run_day_skips_a_job_missed_by_more_than_the_grace(tmp_path):
    """Skip a job whose time passed more than MISSED_GRACE_MINUTES before the start, with an alert and a ticket"""
    jobs = make_jobs(("missed", "10:00"), ("later", "12:00"))

    run, alerts, tickets, record_path, _ = run_day(tmp_path, jobs, {"missed": at(10), "later": at(12)},
                                                   now=at(10, 16))

    assert [call["name"] for call in run.calls] == ["later"]
    assert any("job missed" in alert and "was skipped" in alert for alert in alerts)
    assert [name for name, _ in tickets.reported] == ["missed"]
    assert json.loads(record_path.read_text(encoding="utf-8"))["missed"]["state"] == "skipped"

def test_run_day_runs_a_job_missed_by_less_than_the_grace(tmp_path):
    """Still run a job whose time passed less than MISSED_GRACE_MINUTES before the start"""
    jobs = make_jobs(("audit", "10:00"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10)}, now=at(10, 14))

    assert [call["name"] for call in run.calls] == ["audit"]

def test_run_day_after_a_restart_never_reruns_a_finished_job(tmp_path):
    """Leave a job the record shows finished, passed or failed, alone after a restart"""
    jobs = make_jobs(("good", "10:00"), ("bad", "10:30"), ("later", "12:00"))
    record = {"good": {"state": "passed", "exit_code": 0}, "bad": {"state": "failed", "exit_code": 1}}

    run, *_ = run_day(tmp_path, jobs, {"good": at(10), "bad": at(10, 30), "later": at(12)},
                      now=at(11), record=record)

    assert [call["name"] for call in run.calls] == ["later"]

def test_run_day_marks_a_job_cut_off_by_a_restart_interrupted(tmp_path):
    """Mark a job the record shows running as interrupted, alert and ticket it, and never rerun it"""
    jobs = make_jobs(("cut", "10:00"), ("later", "12:00"))

    run, alerts, tickets, record_path, _ = run_day(tmp_path, jobs, {"cut": at(10), "later": at(12)},
                                                   now=at(10, 5), record={"cut": {"state": "running"}})

    assert [call["name"] for call in run.calls] == ["later"]
    assert json.loads(record_path.read_text(encoding="utf-8"))["cut"]["state"] == "interrupted"
    assert any("job cut" in alert and "cut off by a restart" in alert for alert in alerts)
    assert [name for name, _ in tickets.reported] == ["cut"]

def test_run_day_says_it_restarted(tmp_path):
    """Send a restart alert instead of the start alert when the day's record already exists"""
    jobs = make_jobs(("good", "10:00"), ("later", "12:00"))

    _, alerts, *_ = run_day(tmp_path, jobs, {"good": at(10), "later": at(12)}, now=at(11),
                            record={"good": {"state": "passed", "exit_code": 0}})

    assert alerts[0].startswith("Scheduler restarted: 1 job left today, 1 already finished")

def test_run_day_after_a_restart_with_nothing_left_sends_nothing(tmp_path):
    """Stay quiet after a restart once every job of the day has finished, so an evening reboot isn't news"""
    jobs = make_jobs(("good", "10:00"))

    run, alerts, *_ = run_day(tmp_path, jobs, {"good": at(10)}, now=at(18),
                              record={"good": {"state": "passed", "exit_code": 0}, "#day": {"done": True}})

    assert (run.calls, alerts) == ([], [])

def test_run_day_counts_the_whole_day_in_the_summary(tmp_path):
    """Count jobs finished before a restart in the day's summary too"""
    jobs = make_jobs(("good", "10:00"), ("later", "12:00"))

    *_, summary = run_day(tmp_path, jobs, {"good": at(10), "later": at(12)}, now=at(11),
                          record={"good": {"state": "passed", "exit_code": 0}})

    assert summary == {"passed": 2}

def test_run_day_says_once_that_tickets_are_off_without_a_token(tmp_path):
    """Alert once that tickets are off when there's no GitHub token, and still run and alert every failure"""
    jobs = make_jobs(("one", "10:00"), ("two", "11:00"))
    failed = RunResult("failed", exit_code=1)

    run, alerts, *_ = run_day(tmp_path, jobs, {"one": at(10), "two": at(11)},
                              results={"one": failed, "two": failed}, tickets=None)

    assert len(run.calls) == 2
    assert sum("GitHub tickets are off" in alert for alert in alerts) == 1
    assert sum(alert.startswith("Scheduler: job") and "no ticket" in alert for alert in alerts) == 2

def test_run_day_alerts_on_change_when_tickets_fail_then_work(tmp_path):
    """Alert once when tickets stop working and once when they work again, and name the reason in each failure"""
    jobs = make_jobs(("one", "10:00"), ("two", "11:00"), ("three", "12:00"))
    failed = RunResult("failed", exit_code=1)
    refused = ConnectionError("GitHub answered 503")
    tickets = FakeTickets(answers=[refused, refused, Ticket("commented", 4)])

    _, alerts, *_ = run_day(tmp_path, jobs, {"one": at(10), "two": at(11), "three": at(12)},
                            results={"one": failed, "two": failed, "three": failed}, tickets=tickets)

    assert sum("GitHub tickets stopped working" in alert for alert in alerts) == 1
    assert sum("GitHub tickets work again" in alert for alert in alerts) == 1
    assert sum("ticket not created (ConnectionError: GitHub answered 503)" in alert for alert in alerts) == 2

def saved(record_path) -> dict:
    """Return the day's record as saved on disk"""
    return json.loads(record_path.read_text(encoding="utf-8"))

def test_run_day_skips_a_job_the_computer_slept_through(tmp_path):
    """Skip a job when the clock jumps hours past its time while waiting, instead of running it late"""
    def sleep_until_three(clock):
        def sleep(seconds):
            clock.now = max(clock.now + timedelta(seconds=seconds), at(15))
        return sleep
    jobs = make_jobs(("slept", "10:00"), ("later", "15:30"))

    run, alerts, tickets, record_path, _ = run_day(tmp_path, jobs, {"slept": at(10), "later": at(15, 30)},
                                                   sleep=sleep_until_three)

    assert [call["name"] for call in run.calls] == ["later"]
    assert saved(record_path)["slept"]["state"] == "skipped"
    assert any("job slept" in alert and "was skipped" in alert for alert in alerts)
    assert [name for name, _ in tickets.reported] == ["slept"]

def test_run_day_skips_a_job_when_the_computer_slept_during_the_one_before(tmp_path):
    """Count only the earlier job's time limit as a reason to be late, so a sleep during it still skips the next"""
    jobs = make_jobs(("first", "10:00"), ("second", "10:10"))

    run, *_, record_path, _ = run_day(tmp_path, jobs, {"first": at(10), "second": at(10, 10)},
                                      minutes={"first": 300})

    assert [call["name"] for call in run.calls] == ["first"]
    assert saved(record_path)["second"]["state"] == "skipped"

@pytest.mark.parametrize("minutes, ran", [(15, ["audit"]), (16, [])])
def test_run_day_grace_includes_its_last_minute(tmp_path, minutes, ran):
    """Still run a job exactly MISSED_GRACE_MINUTES late, and skip it a minute later"""
    jobs = make_jobs(("audit", "10:00"))

    run, *_ = run_day(tmp_path, jobs, {"audit": at(10)}, now=at(10, minutes))

    assert [call["name"] for call in run.calls] == ran

def test_run_day_goes_on_after_a_job_that_raises(tmp_path):
    """Call a job failed and run the next one when running it raises, instead of ending the day"""
    jobs = make_jobs(("broken", "10:00"), ("next", "11:00"))

    run, alerts, _, record_path, _ = run_day(tmp_path, jobs, {"broken": at(10), "next": at(11)},
                                             results={"broken": OSError("disk full")})

    assert [call["name"] for call in run.calls] == ["next"]
    assert saved(record_path)["broken"]["state"] == "failed"
    assert sum("job broken" in alert and "disk full" in alert for alert in alerts) == 1

def test_run_day_goes_on_when_a_ticket_raises(tmp_path):
    """Still alert the failure and run the next job when opening a ticket raises"""
    jobs = make_jobs(("bad", "10:00"), ("next", "11:00"))
    tickets = FakeTickets(answers=[RuntimeError("surprise")])

    run, alerts, *_ = run_day(tmp_path, jobs, {"bad": at(10), "next": at(11)}, tickets=tickets,
                              results={"bad": RunResult("failed", exit_code=1)})

    assert len(run.calls) == 2
    assert any("job bad" in alert and "ticket not created" in alert for alert in alerts)

def test_run_day_doesnt_start_a_job_it_cant_record(tmp_path, monkeypatch):
    """Leave a job unstarted, with an alert, when its start can't be saved, since a restart could run it twice"""
    real, failing = write_safely, {"on": True}
    def write(path, text):
        if failing["on"] and path.name == "scheduler_2026-12-15.json":
            raise PermissionError("locked")
        real(path, text)
    monkeypatch.setattr(state, "write_safely", write)
    jobs = make_jobs(("one", "10:00"), ("two", "11:00"))
    def unlock_later(clock):
        def sleep(seconds):
            clock.sleep(seconds)
            failing["on"] = clock.now < at(10, 30)
        return sleep

    run, alerts, *_, summary = run_day(tmp_path, jobs, {"one": at(10), "two": at(11)}, sleep=unlock_later)

    assert [call["name"] for call in run.calls] == ["two"]
    assert summary == {"not_started": 1, "passed": 1}
    assert any("job one" in alert and "record" in alert for alert in alerts)

def test_run_day_keeps_a_result_it_couldnt_save(tmp_path, monkeypatch):
    """Count a job by its real result, and save it with the next write, when the record was locked as it ended"""
    real, writes = write_safely, []
    def write(path, text):
        if path.name == "scheduler_2026-12-15.json":
            writes.append(text)
            if len(writes) == 2:
                raise PermissionError("locked")
        real(path, text)
    monkeypatch.setattr(state, "write_safely", write)
    jobs = make_jobs(("one", "10:00"), ("two", "11:00"))

    *_, record_path, summary = run_day(tmp_path, jobs, {"one": at(10), "two": at(11)})

    assert summary == {"passed": 2}
    assert saved(record_path)["one"]["state"] == "passed"

def test_run_day_reports_a_failure_a_restart_cut_off(tmp_path):
    """Alert and ticket a failed job after a restart when its alert never went out, and not again after that"""
    jobs = make_jobs(("bad", "10:00"))
    record = {"bad": {"state": "failed", "exit_code": 4, "report": "r.txt", "started": at(10).isoformat()}}

    _, first, tickets, record_path, _ = run_day(tmp_path, jobs, {"bad": at(10)}, now=at(11), record=record)
    _, second, *_ = run_day(tmp_path, jobs, {"bad": at(10)}, now=at(12))

    assert sum("job bad" in alert and "exited with code 4" in alert for alert in first) == 1
    assert "Started: 2026-12-15 10:00 New York" in tickets.reported[0][1]
    assert first[-1].startswith("Scheduler done for 2026-12-15")
    assert second == []
    assert saved(record_path)["bad"]["reported"] is True

def test_run_day_sends_the_summary_a_restart_cut_off(tmp_path):
    """Send the day's summary after a restart that came between the last job and the summary"""
    jobs = make_jobs(("good", "10:00"))

    _, alerts, *_ = run_day(tmp_path, jobs, {"good": at(10)}, now=at(11),
                            record={"good": {"state": "passed", "exit_code": 0}})

    assert alerts[-1].startswith("Scheduler done for 2026-12-15: 1 passed")

def test_a_ticket_never_holds_an_errors_text(tmp_path):
    """Leave an error's text, which can name a private folder, out of the public ticket and in the alert"""
    jobs = make_jobs(("audit", "10:30"))
    result = RunResult("not_started", detail="(FileNotFoundError: C:/Users/someone/private)")

    _, alerts, tickets, *_ = run_day(tmp_path, jobs, {"audit": at(10, 30)}, results={"audit": result})

    assert "someone" not in tickets.reported[0][1]
    assert any("someone" in alert for alert in alerts)

def test_a_skipped_jobs_ticket_says_it_never_started(tmp_path):
    """Say in a skipped job's ticket that it never started and has no report"""
    jobs = make_jobs(("missed", "10:00"))

    _, _, tickets, *_ = run_day(tmp_path, jobs, {"missed": at(10)}, now=at(12))

    assert "Started: never" in tickets.reported[0][1]
    assert "Report: none (it never ran)" in tickets.reported[0][1]

@pytest.mark.parametrize("outcome", ["killed", "interrupted"])
@pytest.mark.parametrize("script", ["paper_audit_check.py", "other_check.py"])
def test_a_cut_off_jobs_alert_says_to_clean_up(tmp_path, outcome, script):
    """Say how to clean up after any job stopped halfway, since its own cleanup never ran"""
    jobs = [Job(name="cut", script=script, args=(), at="10:00")]
    killed = outcome == "killed"

    _, alerts, *_ = run_day(tmp_path, jobs, {"cut": at(10)}, results={"cut": RunResult("killed")},
                            record=None if killed else {"cut": {"state": "running"}}, now=NINE if killed else at(10, 5))

    assert any("job cut" in alert and "--cleanup" in alert for alert in alerts)

def test_a_killed_job_still_running_is_in_the_record_the_alert_and_the_ticket(tmp_path):
    """Save and report that a killed job left a process running, as its own fact and not as words in the detail"""
    jobs = make_jobs(("stuck", "10:00"))

    _, alerts, tickets, record_path, _ = run_day(tmp_path, jobs, {"stuck": at(10)},
                                                 results={"stuck": RunResult("killed", still_running=True)})

    assert saved(record_path)["stuck"]["still_running"] is True
    assert any("job stuck" in alert and "still running" in alert for alert in alerts)
    assert "still running" in tickets.reported[0][1]

def test_a_failed_tickets_reason_has_its_secrets_masked(tmp_path):
    """Mask secrets in the reason a ticket wasn't made, which goes into an alert"""
    logger.mask("secret-value-1234567890")
    tickets = FakeTickets(answers=[ValueError("bad token secret-value-1234567890")])

    _, alerts, *_ = run_day(tmp_path, make_jobs(("bad", "10:00")), {"bad": at(10)}, tickets=tickets,
                            results={"bad": RunResult("failed", exit_code=1)})

    assert any("ticket not created" in alert for alert in alerts)
    assert not any("secret-value-1234567890" in alert for alert in alerts)

def test_run_day_says_tickets_are_off_once_across_days_and_when_theyre_back(tmp_path):
    """Alert once that tickets are off, not again at the next start, and once when they're on again"""
    jobs = make_jobs(("audit", "10:30"))
    times = {"audit": at(10, 30)}

    alerts = []
    for tickets in (None, None, "ok"):
        (tmp_path / "scheduler_2026-12-15.json").unlink(missing_ok=True)
        alerts.append(run_day(tmp_path, jobs, times, tickets=tickets)[1])

    assert [sum("GitHub tickets are" in alert for alert in day) for day in alerts] == [1, 0, 1]

def test_run_day_resends_waiting_alerts_while_it_waits(tmp_path):
    """Retry the alerts Discord didn't take each time the clock is checked, and once after the summary"""
    tries = []
    jobs = make_jobs(("audit", "9:01"))

    run_day(tmp_path, jobs, {"audit": at(9, 1)}, retry=lambda: tries.append(1))

    assert len(tries) == 3
