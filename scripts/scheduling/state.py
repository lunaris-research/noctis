"""
state.py
What the scheduler keeps on disk, so a restart knows where the day was: the day's record, the problems already alerted,
the lock and the reports
"""

#Standard Library
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
import errno
import json
import os
from pathlib import Path
import time

#Local Imports
from errors import UNREADABLE_ERRORS
from logger import health_log
from scheduling.errors import NothingRuns

RUNNING = "running"
FAILURES = ("failed", "killed", "not_started", "interrupted", "skipped")
FINISHED = ("passed",) + FAILURES
DAY_KEY = "#day"
"""The record's entry for the day itself; a job can't have this name"""
WRITE_TRIES = 10
WRITE_RETRY_SECONDS = 0.2
LOCK_POSITION = 1_000_000
"""Locked past the text: Windows stops others from reading a locked byte, and they read the day at the start"""

def write_safely(path: Path, text: str):
    """Replace a file so a power cut leaves the old or the new one, never half; wait a moment for a locked one

    Raises:
        OSError when it can't be written, or another program holds it past WRITE_TRIES tries
    """
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    for attempt in range(1, WRITE_TRIES + 1):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == WRITE_TRIES:
                raise
            time.sleep(WRITE_RETRY_SECONDS)

def read_saved(path: Path) -> dict:
    """Return a saved JSON dictionary, empty when there's no file yet; raise OSError, ValueError or RecursionError when
    it can't be read"""
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(saved, dict):
        raise ValueError(f"it holds a {type(saved).__name__}, not a dictionary")
    return saved

class KnownProblems:
    """The lasting problems already alerted, kept on disk: one alert when each starts and one when it ends, however
    many restarts and days it lasts"""

    def __init__(self, path: Path, notify):
        self.path = Path(path)
        self.notify = notify
        try:
            self.details = read_saved(self.path)
        except (OSError, ValueError, RecursionError) as error:
            health_log.warning(f"{self.path.name} couldn't be read ({type(error).__name__}: {error}), so lasting "
                               f"problems are alerted again")
            self.details = {}

    def broken(self, key: str, message: str, detail: str = ""):
        """Alert a problem unless it's already known with the same detail"""
        if self.details.get(key) == detail:
            return
        self.details[key] = detail
        health_log.warning(message)
        self.notify(message)
        self.save()

    def fixed(self, key: str, message: str):
        """Alert that a known problem ended; do nothing for one that isn't known"""
        if key not in self.details:
            return
        del self.details[key]
        health_log.info(message)
        self.notify(message)
        self.save()

    def save(self):
        """Write the known problems to disk; a failure is logged and only risks a repeated alert"""
        try:
            write_safely(self.path, json.dumps(self.details, indent=2))
        except OSError as error:
            health_log.warning(f"Couldn't save {self.path.name} ({type(error).__name__}: {error}); a restart may "
                               f"repeat an alert")

@dataclass(frozen=True)
class JobEntry:
    """Where one job got to today: RUNNING or one of FINISHED, when, how it ended and whether a failure was reported"""
    state: str
    scheduled: datetime | None = None
    started: datetime | None = None
    ended: datetime | None = None
    exit_code: int | None = None
    detail: str = ""
    still_running: bool = False
    report: str | None = None
    reported: bool = False

    @classmethod
    def from_saved(cls, saved: dict):
        """Return the entry saved by to_saved; raise one of UNREADABLE_ERRORS for anything else"""
        moments = {name: datetime.fromisoformat(saved[name]) for name in ("scheduled", "started", "ended")
                   if saved.get(name) is not None}
        entry = cls(**{**saved, **moments})
        if entry.state not in (RUNNING,) + FINISHED:
            raise ValueError(f"unknown state {entry.state!r}")
        return entry

    def to_saved(self) -> dict:
        """Return the entry as plain data for JSON, its times as text"""
        return {name: value.isoformat() if isinstance(value, datetime) else value
                for name, value in asdict(self).items()}

class DayRecord:
    """Each job's JobEntry for one day, saved to disk before and after every job so a restart knows what already ran"""

    def __init__(self, path: Path):
        """Read the day's record, empty when the day hasn't started

        Raises:
            NothingRuns when it can't be read or holds something the scheduler never writes
        """
        self.path = Path(path)
        try:
            saved = read_saved(self.path)
            self.done = saved.pop(DAY_KEY, {}).get("done", False)
            self.entries = {name: JobEntry.from_saved(entry) for name, entry in saved.items()}
        except (OSError, RecursionError) + UNREADABLE_ERRORS as error:
            raise NothingRuns(f"the day's record {self.path.name} couldn't be read ({type(error).__name__}: {error}), "
                              f"so nothing more runs today (a job could otherwise run twice). Check the file.") from error

    def state(self, name: str) -> str | None:
        """Return a job's state, None if it hasn't started today"""
        return self.entries[name].state if name in self.entries else None

    def update(self, name: str, **fields):
        """Change a job's entry, or make its first one (which needs a state), and write the record to disk at once

        Raises:
            OSError when it can't be written; the change is kept in memory and goes out with the next write
        """
        self.entries[name] = replace(self.entries[name], **fields) if name in self.entries else JobEntry(**fields)
        self.write()

    def finish_day(self):
        """Save that the day's summary went out; raises like update"""
        self.done = True
        self.write()

    def write(self):
        """Write the whole record to disk"""
        saved = {name: entry.to_saved() for name, entry in self.entries.items()}
        if self.done:
            saved[DAY_KEY] = {"done": True}
        write_safely(self.path, json.dumps(saved, indent=2))

def take_lock(path: Path):
    """Take the scheduler's lock file; return its open handle (the lock lasts until it's closed or the process ends),
    or None when another scheduler holds it

    Raises:
        OSError for any other trouble with the file
    """
    Path(path).touch()
    handle = open(path, "r+b")
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(handle.fileno(), LOCK_POSITION, os.SEEK_SET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    return handle

def write_lock_day(handle, day: date):
    """Write the day the lock's holder is running into the lock file, for another scheduler to read"""
    handle.seek(0)
    handle.write(day.isoformat().encode("ascii"))
    handle.flush()

def read_lock_day(path: Path) -> date | None:
    """Return the day the lock's holder is running, None when it can't be read"""
    try:
        return date.fromisoformat(Path(path).read_bytes()[:10].decode("ascii"))
    except (OSError, ValueError):
        return None

def delete_old_reports(report_dir: Path, keep_days: int, now: datetime) -> list:
    """Delete the scheduler's reports and daily records last changed more than keep_days ago; never other files

    A file that can't be deleted is logged and tried again the next day; nothing here raises.

    Parameters:
        report_dir (Path): The reports folder
        keep_days (int): How many days to keep them
        now (datetime): The time now, timezone-aware

    Returns:
        The deleted paths
    """
    oldest = (now - timedelta(days=keep_days)).timestamp()
    deleted = []
    try:
        paths = sorted(Path(report_dir).glob("scheduler_*"))
    except OSError as error:
        health_log.warning(f"Couldn't list the old reports ({type(error).__name__}: {error})")
        return []
    for path in paths:
        try:
            if path.is_file() and path.stat().st_mtime < oldest:
                path.unlink()
                deleted.append(path)
        except OSError as error:
            health_log.warning(f"Couldn't delete the old report {path.name} ({type(error).__name__}: {error}); it's "
                               f"tried again tomorrow")
    return deleted
