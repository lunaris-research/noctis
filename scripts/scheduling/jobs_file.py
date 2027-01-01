"""
jobs_file.py
Read the owner's jobs file as data, never running it, and work out when each job runs on one trading day
"""

#Standard Library
import ast
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import re
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import MARKET_TIME_ZONE
from scheduling.errors import NothingRuns

TIME_LIMIT_MINUTES = 60
MISSED_GRACE_MINUTES = 15
KEEP_REPORTS_DAYS = 30
CHECK_EVERY_SECONDS = 30
CALENDAR_WAIT_MINUTES = 60

DAY_MINUTES = 24 * 60
HIGHEST_SETTINGS = {"MISSED_GRACE_MINUTES": DAY_MINUTES, "KEEP_REPORTS_DAYS": 3650, "CHECK_EVERY_SECONDS": 600,
                    "CALENDAR_WAIT_MINUTES": DAY_MINUTES}
"""Each setting the jobs file can change and its highest value; in Settings it has the same name in lowercase"""
NOT_SCHEDULABLE = frozenset({"set_secrets.py", "paper_helpers.py", "discord_clean.py"})
REQUIRED_KEYS = ("name", "script", "at")
OPTIONAL_KEYS = ("args", "time_limit_minutes")
NAME_FORMAT = re.compile(r"[A-Za-z0-9_-]{1,40}")
TIME_FORMAT = re.compile(r"(?P<hour>[01]?[0-9]|2[0-3]):(?P<minute>[0-5][0-9])"
                         r"|(?P<event>open|close)(?:(?P<sign>[+-])(?P<minutes>[0-9]{1,4})m)?")
JOBS_FILE_EXIT_CODE = 2
NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)

class JobsFileError(NothingRuns):
    """The jobs file can't be used"""

    def __init__(self, message: str):
        super().__init__(message, JOBS_FILE_EXIT_CODE)

@dataclass(frozen=True)
class Job:
    """One scheduled run: its name, the script in scripts/tools, the script's arguments, when it runs and how long
    it may take"""
    name: str
    script: str
    args: tuple
    at: str
    time_limit_minutes: int = TIME_LIMIT_MINUTES

    @property
    def command(self) -> str:
        """The script and its arguments as one line"""
        return " ".join((self.script,) + self.args)

@dataclass(frozen=True)
class Settings:
    """The whole-file settings: how late a missed job may still start, how long reports are kept, how often the
    clock is checked, how long to keep asking for the market calendar"""
    missed_grace_minutes: int = MISSED_GRACE_MINUTES
    keep_reports_days: int = KEEP_REPORTS_DAYS
    check_every_seconds: int = CHECK_EVERY_SECONDS
    calendar_wait_minutes: int = CALENDAR_WAIT_MINUTES

@dataclass(frozen=True)
class JobsFile:
    """What the jobs file asks for: the jobs in file order and the settings"""
    jobs: list
    settings: Settings

@dataclass(frozen=True)
class Plan:
    """One trading day: the jobs, the settings and {job name: UTC datetime} from job_times"""
    jobs: list
    settings: Settings
    times: dict

    def in_time_order(self) -> list:
        """Return the jobs by when they run"""
        return sorted(self.jobs, key=lambda job: self.times[job.name])

def read_jobs(jobs_path: Path, tools_dir: Path) -> JobsFile:
    """Read the jobs file as data, never running it; return its jobs and settings, or every problem in it at once

    Parameters:
        jobs_path (Path): The owner's jobs file
        tools_dir (Path): The folder the jobs' scripts must be in

    Returns:
        The JobsFile

    Raises:
        JobsFileError: The file can't be read or parsed, or has any problem; the message lists them all
    """
    jobs_path, tools_dir = Path(jobs_path), Path(tools_dir)
    values, problems = read_values(jobs_path)
    jobs = []
    if "JOBS" not in values:
        problems.append(f"{jobs_path.name} has no JOBS. Expected JOBS = [ ... ], one dictionary per job")
    elif not isinstance(values["JOBS"], (list, tuple)):
        problems.append("JOBS isn't a list. Expected JOBS = [ ... ], one dictionary per job")
    else:
        for number, entry in enumerate(values["JOBS"], start=1):
            job, job_problems = read_job(entry, number, tools_dir)
            problems += job_problems
            if job is not None:
                jobs.append(job)
        problems += duplicate_names(values["JOBS"])
    settings = {}
    for name, value in values.items():
        if name == "JOBS":
            continue
        if name not in HIGHEST_SETTINGS:
            problems.append(f"unknown setting {name!r}. Expected JOBS or one of {list(HIGHEST_SETTINGS)}")
        elif not is_whole(value, highest=HIGHEST_SETTINGS[name]):
            problems.append(f"{name} is {value!r}. Expected a whole number from 1 to {HIGHEST_SETTINGS[name]}")
        else:
            settings[name.lower()] = value
    if problems:
        raise JobsFileError(f"{jobs_path.name} can't be used, so nothing runs:\n" + "\n".join(problems))
    return JobsFile(jobs=jobs, settings=Settings(**settings))

def read_values(jobs_path: Path) -> tuple:
    """Return ({name: value} for each NAME = value line, problems); raise JobsFileError if the file can't be parsed"""
    try:
        tree = ast.parse(jobs_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise JobsFileError(f"{jobs_path.name} couldn't be read ({type(error).__name__}: {error}), so nothing "
                            f"runs") from error
    except SyntaxError as error:
        raise JobsFileError(f"{jobs_path.name} isn't valid Python (line {error.lineno}: {error.msg}), so nothing "
                            f"runs") from error
    except (ValueError, MemoryError, RecursionError) as error:
        raise JobsFileError(f"{jobs_path.name} can't be parsed ({type(error).__name__}: {error}), so nothing "
                            f"runs") from error
    values, problems = {}, []
    body = tree.body[1:] if tree.body and is_docstring(tree.body[0]) else tree.body
    for node in body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
            problems.append(f"line {node.lineno}: only NAME = value lines are allowed (the file is read as data, "
                            f"never run)")
            continue
        name = node.targets[0].id
        try:
            values[name] = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            problems.append(f"{name} isn't plain data (line {node.lineno}). Expected only text, numbers, lists and "
                            f"dictionaries, nothing that runs")
    return values, problems

def is_docstring(node) -> bool:
    """Return whether a statement is a bare string, like a module docstring"""
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)

def is_whole(value, highest: int) -> bool:
    """Return whether a value is a whole number from 1 to highest (True and False don't count)"""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= highest

def is_time(text) -> bool:
    """Return whether a job's time is a clock time, or the open or close with at most a day of minutes"""
    parts = TIME_FORMAT.fullmatch(text) if isinstance(text, str) else None
    return parts is not None and int(parts["minutes"] or 0) <= DAY_MINUTES

def read_job(entry, number: int, tools_dir: Path) -> tuple:
    """Check one entry of JOBS; return (the Job, or None when it has a problem, and its problems)

    Parameters:
        entry: The entry as written in the jobs file
        number (int): Its place in JOBS, from 1, to name a job without a usable name
        tools_dir (Path): The folder the job's script must be in

    Returns:
        (Job | None, list of problems)
    """
    if not isinstance(entry, dict):
        return None, [f"job {number} isn't a dictionary ({entry!r}). Expected {{'name': ..., 'script': ..., "
                      f"'at': ...}}"]
    missing = [key for key in REQUIRED_KEYS if key not in entry]
    if missing:
        label = f"job {entry['name']!r}" if "name" in entry else f"job {number}"
        return None, [f"{label} is missing {key!r}. Every job needs {list(REQUIRED_KEYS)}" for key in missing]
    if not isinstance(entry["name"], str) or NAME_FORMAT.fullmatch(entry["name"]) is None:
        return None, [f"job {number} has a bad name {entry['name']!r}. Expected 1 to 40 letters, digits, "
                      f"underscores and dashes, since the name goes into file names"]
    label = f"job {entry['name']!r}"
    problems = [f"{label} has an unknown key {key!r}. Expected only {list(REQUIRED_KEYS + OPTIONAL_KEYS)}"
                for key in entry if key not in REQUIRED_KEYS + OPTIONAL_KEYS]
    if not is_time(entry["at"]):
        problems.append(f"{label} has a bad time {entry['at']!r}. Expected a New York time like '9:30' or '16:00', "
                        f"or 'open' or 'close' with at most {DAY_MINUTES} minutes like 'close-60m'")
    if not is_allowed(entry["script"], tools_dir):
        problems.append(f"{label}: script {entry['script']!r} isn't allowed. Expected the name of a .py file "
                        f"directly in {tools_dir.name}/, never one of {sorted(NOT_SCHEDULABLE)}")
    args = entry.get("args", ())
    if not isinstance(args, (list, tuple)) or not all(isinstance(arg, str) for arg in args):
        problems.append(f"{label} has bad args {args!r}. Expected a list of text, like ['--part', 'all']")
    time_limit = entry.get("time_limit_minutes", TIME_LIMIT_MINUTES)
    if not is_whole(time_limit, highest=DAY_MINUTES):
        problems.append(f"{label} has a bad time_limit_minutes {time_limit!r}. Expected a whole number of minutes "
                        f"from 1 to {DAY_MINUTES}")
    if problems:
        return None, problems
    return Job(name=entry["name"], script=entry["script"], args=tuple(args), at=entry["at"],
               time_limit_minutes=time_limit), []

def duplicate_names(entries) -> list:
    """Return a problem for each job whose name, ignoring capitals, an earlier job already uses"""
    problems, first_with_name = [], {}
    for number, entry in enumerate(entries, start=1):
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str):
            continue
        if name.casefold() in first_with_name:
            problems.append(f"job {name!r} has the same name as job {first_with_name[name.casefold()]}. Every job "
                            f"needs its own name (capitals don't count), since it names the job's reports and "
                            f"tickets")
        else:
            first_with_name[name.casefold()] = number
    return problems

def is_allowed(script, tools_dir: Path) -> bool:
    """Return whether a script is a .py file directly in the tools folder and not one that can't be scheduled"""
    return (isinstance(script, str) and Path(script).name == script and script.endswith(".py")
            and script.casefold() not in NOT_SCHEDULABLE and (tools_dir / script).is_file())

def job_times(jobs: list, open_at: datetime, close_at: datetime) -> dict:
    """Return when each job runs on one trading day, in UTC

    Parameters:
        jobs (list): The Jobs, with times read_jobs accepted
        open_at (datetime): The day's open, timezone-aware
        close_at (datetime): The day's close, timezone-aware (an early close included)

    Returns:
        {job name: UTC datetime}
    """
    day = open_at.astimezone(NEW_YORK).date()
    events = {"open": open_at, "close": close_at}
    times = {}
    for job in jobs:
        parts = TIME_FORMAT.fullmatch(job.at)
        if parts["event"]:
            minutes = int(parts["minutes"] or 0) * (-1 if parts["sign"] == "-" else 1)
            moment = events[parts["event"]] + timedelta(minutes=minutes)
        else:
            moment = datetime.combine(day, time(int(parts["hour"]), int(parts["minute"])), tzinfo=NEW_YORK)
        times[job.name] = moment.astimezone(timezone.utc)
    return times

def new_york(moment: datetime, day: bool = False) -> str:
    """Return a moment as New York time, like "10:30 New York", or with day "2026-12-15 10:30 New York\""""
    return f"{moment.astimezone(NEW_YORK):{'%Y-%m-%d %H:%M' if day else '%H:%M'}} New York"
