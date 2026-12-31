"""
logger.py
Set up the log files and hide every secret value in what they write
"""

#Standard Library
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import tempfile
import threading
import time
import traceback
import os

#Local Imports
from config.constants import DEFAULT_LOG_FOLDER, LOG_DIR_VARIABLE, MIN_MASK_CHARS
from config.settings import MASK_ENV_VARS

BASE_DIR = Path(__file__).resolve().parent.parent
PROGRAM_NAMES = {"main": "bot"}
"""Program files whose process has another name than the file"""

def pick_log_dir(environ, base: Path) -> tuple:
    """Return the log folder, created, from NOCTIS_LOG_DIR, and its problems

    A relative NOCTIS_LOG_DIR counts from base. Unset or blank means base/logs, and so does a folder that can't be
    created or written, with one problem naming only the variable and the error type, never the path.

    Parameters:
        environ (dict): The environment variables
        base (Path): The repo folder

    Returns:
        (Path, tuple): The folder, and the problems to report at startup (empty when nothing is wrong)
    """
    default = base / DEFAULT_LOG_FOLDER
    raw = (environ.get(LOG_DIR_VARIABLE) or "").strip()
    problems = ()
    if raw:
        folder = base / raw
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tempfile.TemporaryFile(dir=folder).close()
            return folder, ()
        except (OSError, ValueError) as error:
            problems = (f"{LOG_DIR_VARIABLE} can't be written ({type(error).__name__}), so the logs go to "
                        f"{DEFAULT_LOG_FOLDER}/",)
    default.mkdir(parents=True, exist_ok=True)
    return default, problems

def process_name(program: str) -> str:
    """Return the name of the process a program file starts

    Parameters:
        program (str): sys.argv[0], e.g. "src/main.py"

    Returns:
        "bot" for main.py, else the file's name without .py; "python" when Python wasn't given a file
    """
    name = Path(program).stem
    if not name or name.startswith("-"):
        return "python"
    return PROGRAM_NAMES.get(name, name)

def pick_process_dir(folder: Path, process: str) -> tuple:
    """Return the process's own folder inside the log folder, created, and its problems

    Two processes writing one file lose lines when it rotates, so each has its own files.

    Parameters:
        folder (Path): The log folder
        process (str): The process's name from process_name

    Returns:
        (Path, tuple): The folder and no problem, or the log folder itself and the problem when it, or a log
            file already in it, can't be written
    """
    own = folder / process
    try:
        own.mkdir(exist_ok=True)
        tempfile.TemporaryFile(dir=own).close()
        for log_file in own.glob("*.log"):
            log_file.open("ab").close()
        return own, ()
    except (OSError, ValueError) as error:
        return folder, (f"The log folder of {process} can't be written ({type(error).__name__}), so it shares the "
                        "main one",)

LOG_DIR, _folder_problems = pick_log_dir(os.environ, BASE_DIR)
"""The log folder, holding the files later runs read back (watchdog.log, the failed messages)"""
PROCESS_LOG_DIR, _process_problems = pick_process_dir(LOG_DIR, process_name(sys.argv[0]))
"""This process's folder, holding its .log files"""
LOG_DIR_PROBLEMS = _folder_problems + _process_problems

formatter = logging.Formatter(
    "%(asctime)s.%(msecs)03dZ %(levelname)-8s %(name)-8s %(module)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
formatter.converter = time.gmtime

MASK = "********"

class MaskedValues:
    """The secret values redact() hides; never shows them

    Longest first, so a value is hidden whole before a part of it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._values = frozenset()
        self.ordered = ()

    def add(self, value: str):
        """Hide value from now on

        Parameters:
            value (str): The secret
        """
        with self._lock:
            self._values = self._values | {value}
            self.ordered = tuple(sorted(self._values, key=len, reverse=True))

    def __repr__(self) -> str:
        return f"<{len(self.ordered)} masked values>"

    __str__ = __repr__

_masked = MaskedValues()

def mask(value: str) -> bool:
    """Hide value in every log line and Discord message from now on

    A value shorter than MIN_MASK_CHARS (blank included) isn't hidden; the caller warns.

    Parameters:
        value (str): The secret

    Returns:
        True when the value is now hidden
    """
    if not isinstance(value, str) or len(value.strip()) < MIN_MASK_CHARS:
        return False
    _masked.add(value)
    return True

def redact(text):
    """Return text with every masked value and MASK_ENV_VARS value replaced by MASK

    Parameters:
        text (str): Any text

    Returns:
        The text with each secret hidden
    """
    for value in _masked.ordered:
        if value in text:
            text = text.replace(value, MASK)
    for name in MASK_ENV_VARS:
        value = os.environ.get(name)
        if value and value in text:
            text = text.replace(value, MASK)
    return text

class RedactFilter(logging.Filter):
    """Hide every masked value in a log record's message, traceback and stack"""

    def filter(self, record):
        """Hide the masked values in one record

        Parameters:
            record (LogRecord): The record about to be written

        Returns:
            True, so the record is always written
        """
        message = record.getMessage()
        record.args = None
        record.msg = redact(message)
        if record.exc_info:
            record.exc_text = redact(formatter.formatException(record.exc_info))
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True

def write_uncaught(exc_type, exc, tb, *, write=None):
    """Write the traceback of an exception nothing caught to stderr with every masked value hidden (sys.excepthook)

    Parameters:
        exc_type (type): The exception's class
        exc (BaseException): The exception
        tb (traceback | None): Its traceback
        write (callable | None): Takes the text; None writes to sys.stderr (skipped when there's none)
    """
    if write is None:
        if sys.stderr is None:
            return
        write = sys.stderr.write
    write(redact("".join(traceback.format_exception(exc_type, exc, tb))))

def _write_uncaught_in_thread(args):
    """threading.excepthook: the thread's name, then its traceback masked; a SystemExit is silent, as by default"""
    if args.exc_type is SystemExit or sys.stderr is None:
        return
    name = args.thread.name if args.thread is not None else threading.get_ident()
    sys.stderr.write(redact(f"Exception in thread {name}:\n"))
    write_uncaught(args.exc_type, args.exc_value, args.exc_traceback)

def install_excepthook():
    """Mask every traceback Python writes to stderr for an exception nothing caught, in any thread"""
    sys.excepthook = write_uncaught
    threading.excepthook = _write_uncaught_in_thread

mask_filter = RedactFilter()
error_handler = RotatingFileHandler(PROCESS_LOG_DIR / "errors.log", maxBytes=5000000, backupCount=3, encoding="utf-8",
                                    delay=True)
error_handler.setLevel(logging.WARNING)
error_handler.setFormatter(formatter)
error_handler.addFilter(mask_filter)
# On the root logger so it catches warnings from our loggers (they propagate up) and from libraries.
logging.getLogger().addHandler(error_handler)

def get_logger(name):
    """Return a logger that writes to <name>.log in the process's folder and the console, with every masked value hidden

    Handlers are added only the first time a name is asked for, and a file is created at its first line.

    Parameters:
        name (str): The log's name, e.g. "trades"

    Returns:
        The logging.Logger
    """
    logger = logging.getLogger(name)

    if not logger.handlers:
        log_path = PROCESS_LOG_DIR / f"{name}.log"
        logger.setLevel(logging.INFO)

        handler = RotatingFileHandler(log_path, maxBytes=5000000, backupCount=3, encoding="utf-8", delay=True)
        handler.setFormatter(formatter)
        handler.addFilter(mask_filter)

        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.addFilter(mask_filter)

        logger.addHandler(handler)
        logger.addHandler(console)
    
    return logger

trades_log = get_logger("trades")
signals_log = get_logger("signals")
audit_log = get_logger("audit")
health_log = get_logger("health")
routine_log = get_logger("routine")
db_log = get_logger("db")
api_log = get_logger("api")
for _problem in LOG_DIR_PROBLEMS:
    health_log.warning(_problem)

class ChangeLog:
    """Log a problem once when it starts and once when it ends, per key, never on every check (alert on change)"""

    def __init__(self, log):
        self.log = log
        self.failing = set()
        self.urgent = set()
        """The failures whose alerts went to critical, kept by the caller"""

    def __contains__(self, key) -> bool:
        return key in self.failing

    def failed(self, key, message: str, notify=None, detail: str | None = None) -> bool:
        """Log a warning if key wasn't failing yet, and hand message to notify then

        Parameters:
            key (Hashable): What failed
            message (str): The message
            notify (callable | None): Sends the message on; it must never raise, since key is already marked failing
            detail (str | None): What the log says instead, in full; None logs the message

        Returns:
            True when this call logged
        """
        if key in self.failing:
            return False
        self.log.warning(detail or message)
        self.failing.add(key)
        if notify is not None:
            notify(message)
        return True

    def recovered(self, key, message: str, notify=None, detail: str | None = None) -> bool:
        """Log an info line if key was failing, and hand message to notify then

        Parameters:
            key (Hashable): What recovered
            message (str): The message
            notify (callable | None): Sends the message on; it must never raise
            detail (str | None): What the log says instead, in full; None logs the message

        Returns:
            True when this call logged
        """
        if key not in self.failing:
            return False
        self.log.info(detail or message)
        self.failing.discard(key)
        if notify is not None:
            notify(message)
        return True

    def update(self, key, ok: bool, broken: str, back: str, notify=None, detail: str | None = None,
               back_detail: str | None = None) -> bool:
        """Record one check of key: failed with the broken message when not ok, recovered with the back one when ok

        Parameters:
            key (Hashable): What was checked
            ok (bool): Whether it works now
            broken (str): The message when it starts failing
            back (str): The message when it works again
            notify (callable | None): Sends the message on; it must never raise
            detail (str | None): What the log says instead of the broken message, in full
            back_detail (str | None): What the log says instead of the back message, in full

        Returns:
            True when this call logged
        """
        return self.recovered(key, back, notify, back_detail) if ok else self.failed(key, broken, notify, detail)

    def clear(self):
        """Forget every failure, so each is logged again the next time"""
        self.failing.clear()

    def forget(self, key):
        """Forget one failure without logging, so it's logged again the next time

        Parameters:
            key (Hashable): The failure whose problem stopped coming up
        """
        self.failing.discard(key)
