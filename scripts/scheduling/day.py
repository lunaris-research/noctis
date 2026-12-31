"""
day.py
Run one trading day's jobs in time order, one at a time, and report every failure
"""

#Standard Library
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

#Local Imports
from logger import health_log, redact
from notifications import et_day
from scheduling.jobs_file import NEW_YORK, Job, Plan, new_york
from scheduling.outside import Outside
from scheduling.processes import STILL_RUNNING, RunResult
from scheduling.state import FAILURES, FINISHED, RUNNING, DayRecord, JobEntry, KnownProblems
from scheduling.tickets import GitHubTickets

CUT_OFF = ("killed", "interrupted")
CLEANUP_NOTE = ("It was stopped before its own cleanup. A paper check can leave orders or shares on the paper account: "
                "run one with --cleanup.")

class Day:
    """One trading day's run

    A job the record shows finished is never run again; one it shows running was cut off by a restart and is marked
    interrupted, never rerun. A job that can't start within missed_grace_minutes of its time is skipped, unless an
    earlier job made it wait. Every failed, killed, unstartable, interrupted or skipped job gets one alert and a
    GitHub ticket, after a restart too. One job's trouble never stops the next.
    """

    def __init__(self, plan: Plan, record: DayRecord, outside: Outside, known: KnownProblems,
                 tickets: GitHubTickets | None, report_dir: Path):
        """Set up the day

        Parameters:
            plan (Plan): The day's jobs, their times and the settings
            record (DayRecord): What already ran today
            outside (Outside): The clock, the sleep, the scripts and the alerts
            known (KnownProblems): The lasting problems already alerted
            tickets (GitHubTickets | None): Where failures are ticketed; None when tickets are off
            report_dir (Path): Where the reports go
        """
        self.plan = plan
        self.record = record
        self.outside = outside
        self.known = known
        self.tickets = tickets
        self.report_dir = Path(report_dir)

    def run(self) -> dict:
        """Run what's left of the day and return the day's counts, like {"passed": 2}"""
        started = self.outside.clock()
        jobs = self.plan.in_time_order()
        restarted = bool(self.record.entries)
        finished = [job for job in jobs if self.record.state(job.name) in FINISHED]
        unreported = [job for job in finished if self.record.state(job.name) in FAILURES
                      and not self.record.entries[job.name].reported]
        interrupted = [job for job in jobs if self.record.state(job.name) == RUNNING]
        waiting = [job for job in jobs if self.record.state(job.name) is None]
        if self.record.done and not (unreported or interrupted or waiting):
            return self.counts()
        skipped = [job for job in waiting if self.is_missed(job, started, free_at=self.plan.times[job.name])]
        to_run = [job for job in waiting if job not in skipped]
        if restarted:
            self.outside.notify(f"Scheduler restarted: {plural(len(to_run), 'job')} left today, {len(finished)} "
                                f"already finished. A job cut off by the restart isn't run again.")
        else:
            first = f", the first at {new_york(self.plan.times[to_run[0].name])}" if to_run else ""
            self.outside.notify(f"Scheduler started: {plural(len(to_run), 'job')} today{first}.")
        self.check_tickets_on()
        for job in unreported:
            self.report_failure(job)
        for job in interrupted:
            self.finish(job, "interrupted")
        for job in skipped:
            self.finish(job, "skipped")
        self.run_jobs(to_run, started)
        return self.finish_day(started)

    def run_jobs(self, jobs: list, free_at: datetime):
        """Run each job at its time, skipping one it's too late for; free_at is when the first could have started"""
        for job in jobs:
            self.wait_until(self.plan.times[job.name])
            began = self.outside.clock()
            if self.is_missed(job, began, free_at):
                self.finish(job, "skipped")
                continue
            self.run_one(job)
            free_at = min(self.outside.clock(), began + timedelta(minutes=job.time_limit_minutes))

    def finish_day(self, started: datetime) -> dict:
        """Send the day's summary, save that it went out, and return the counts"""
        counts = self.counts()
        failed = sum(counts.get(state, 0) for state in FAILURES)
        details = ", ".join(f"{counts[state]} {state.replace('_', ' ')}" for state in FAILURES if counts.get(state))
        self.outside.notify(f"Scheduler done for {et_day(started)}: {counts.get('passed', 0)} "
                            f"passed, {failed} failed" + (f" ({details})." if failed else "."))
        self.save(self.record.finish_day)
        self.outside.retry()
        return counts

    def counts(self) -> dict:
        """Return {state: how many of the day's jobs ended in it}, leaving out states no job is in"""
        states = [self.record.state(job.name) for job in self.plan.jobs]
        return {state: states.count(state) for state in FINISHED if state in states}

    def is_missed(self, job: Job, now: datetime, free_at: datetime) -> bool:
        """Return whether it's too late to start a job: more than the grace past its time, and past free_at, when the
        job before it ended (or should have: a computer asleep during that job is no excuse)"""
        grace = timedelta(minutes=self.plan.settings.missed_grace_minutes)
        return now - max(self.plan.times[job.name], free_at) > grace

    def wait_until(self, moment: datetime):
        """Sleep until the moment, in steps of at most check_every_seconds, resending waiting alerts after each"""
        while (remaining := (moment - self.outside.clock()).total_seconds()) > 0:
            self.outside.sleep(min(self.plan.settings.check_every_seconds, remaining))
            self.outside.retry()

    def run_one(self, job: Job):
        """Run one job, saving it as running first and its result after; report it if it failed

        A job whose start can't be saved isn't run: after a restart it could run a second time.
        """
        scheduled, started = self.plan.times[job.name], self.outside.clock()
        report_path = self.report_dir / f"scheduler_{job.name}_{scheduled.astimezone(NEW_YORK):%Y%m%d_%H%M}.txt"
        if not self.save(partial(self.record.update, job.name, state=RUNNING, scheduled=scheduled, started=started,
                                 report=report_path.name)):
            self.finish(job, "not_started", detail="(the day's record couldn't be saved)", started=None, report=None)
            return
        late = int((started - scheduled).total_seconds() // 60)
        header = (f"Scheduler run of job {job.name!r}\nScript: {job.command}\n"
                  f"Scheduled: {new_york(scheduled, day=True)}\nStarted: {new_york(started, day=True)}"
                  + (f" ({late} min late)" if late > 0 else "") + f"\nTime limit: {job.time_limit_minutes} min")
        try:
            result = self.outside.run(job, report_path, header)
        except Exception as error:
            health_log.error(f"Running job {job.name} failed ({type(error).__name__}: {error})", exc_info=error)
            result = RunResult("failed", detail=f"({type(error).__name__}: {error})")
        self.finish(job, result.outcome, exit_code=result.exit_code, detail=result.detail,
                    still_running=result.still_running)

    def finish(self, job: Job, state: str, **fields):
        """Save how a job ended, and report it unless it passed"""
        self.save(partial(self.record.update, job.name, state=state, scheduled=self.plan.times[job.name],
                          ended=self.outside.clock(), **fields))
        if state != "passed":
            self.report_failure(job)

    def save(self, write) -> bool:
        """Call one of the record's writes; a failure is logged and alerted once, never raised; return whether it
        reached the disk"""
        try:
            write()
        except OSError as error:
            self.known.broken("record", f"Scheduler: the day's record {self.record.path.name} can't be saved "
                                        f"({type(error).__name__}: {error}). No job starts until it can.")
            return False
        self.known.fixed("record", "Scheduler: the day's record can be saved again.")
        return True

    def report_failure(self, job: Job):
        """Open or comment on a failed job's ticket with only safe facts, send one alert, then save that it's reported

        An error's text goes only in the alert: it can name private folders, and tickets are public.
        """
        entry, scheduled = self.record.entries[job.name], self.plan.times[job.name]
        what, result = describe_failure(job, entry, scheduled, self.plan.settings.missed_grace_minutes)
        report = f"{entry.report} in scripts/reports/ on the owner's computer" if entry.report else "none (it never ran)"
        facts = (f"Job: {job.name}\nScript: {job.script}\nScheduled: {new_york(scheduled, day=True)}\n"
                 f"Started: {new_york(entry.started, day=True) if entry.started else 'never'}\nResult: {result}\n"
                 f"Report: {report}")
        self.outside.notify(f"Scheduler: job {job.name} ({job.script}) {what}. Report: {entry.report or 'none'}. "
                            f"{self.ticket(job, facts)}" + (f" {CLEANUP_NOTE}" if entry.state in CUT_OFF else ""))
        self.save(partial(self.record.update, job.name, reported=True))

    def check_tickets_on(self):
        """Alert once when GitHub tickets are off, and once when they're on again"""
        if self.tickets is None:
            self.known.broken("tickets_off", "Scheduler: GitHub tickets are off (no GITHUB_TOKEN in the secret store, "
                                             "or no GitHub remote named origin: logs/scheduler/health.log says which). "
                                             "Failures are only reported here and in scripts/reports/.")
        else:
            self.known.fixed("tickets_off", "Scheduler: GitHub tickets are on again.")

    def ticket(self, job: Job, facts: str) -> str:
        """Open or comment on the job's ticket, alerting when tickets stop or start working; return what happened"""
        if self.tickets is None:
            return "Tickets are off, so no ticket."
        try:
            ticket = self.tickets.report(job.name, facts)
        except Exception as error:
            health_log.error(f"Opening a GitHub ticket for job {job.name} failed ({type(error).__name__}: {error})",
                             exc_info=error)
            reason = redact(f"{type(error).__name__}: {error}")
            self.known.broken("tickets", f"Scheduler: GitHub tickets stopped working ({reason}). Failures are still "
                                         f"reported here and in scripts/reports/.")
            return f"GitHub ticket not created ({reason})."
        self.known.fixed("tickets", "Scheduler: GitHub tickets work again.")
        return f"GitHub ticket #{ticket.number} {ticket.action}."

def describe_failure(job: Job, entry: JobEntry, scheduled: datetime, grace_minutes: int) -> tuple:
    """Return (what happened for the alert, the result for the public ticket) of a job that didn't pass"""
    if entry.state == "failed" and entry.exit_code is not None:
        return f"exited with code {entry.exit_code}", f"failed, exit code {entry.exit_code}"
    if entry.state == "killed":
        limit = f"at its {job.time_limit_minutes} min time limit" + (STILL_RUNNING if entry.still_running else "")
        return f"was stopped {limit}", f"killed {limit}"
    if entry.state == "interrupted":
        return "was cut off by a restart (a power cut?) and isn't run again", "interrupted by a restart"
    if entry.state == "skipped":
        return (f"was skipped: its time, {new_york(scheduled)}, passed more than {grace_minutes} min before it could "
                f"start (was the computer off or asleep?)", f"skipped, missed by more than {grace_minutes} min")
    if entry.state == "not_started":
        return f"couldn't start {entry.detail}".strip(), "couldn't start"
    return f"failed {entry.detail}".strip(), "failed"

def plural(count: int, word: str) -> str:
    """Return "1 job" or "2 jobs\""""
    return f"{count} {word}" + ("" if count == 1 else "s")
