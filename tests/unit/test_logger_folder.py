"""
test_logger_folder.py
Unit tests for where the log files go: NOCTIS_LOG_DIR picks the folder, a folder that can't be written falls back to
logs/, and a test run never writes into the repo's logs/
"""

#Standard Library
import inspect
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

#Third Party Libraries
import pytest

#Local Imports
import logger
import notifications
from config.constants import LOG_DIR_VARIABLE
from logger import BASE_DIR, pick_log_dir, pick_process_dir, process_name
from watchdog import WatchdogLog

SRC = BASE_DIR / "src"
# pytest's own log file handler, on the root logger during each test, writes to the null device unless --log-file is set
PYTEST_LOG_FILE = os.path.abspath(os.devnull)
HARD_CODED_LOGS = re.compile(r"""/\s*["']logs["']""")

def test_unset_folder_is_the_repo_logs_folder(tmp_path):
    """Use base/logs, created, with no problem when NOCTIS_LOG_DIR isn't set"""
    folder, problems = pick_log_dir({}, tmp_path)

    assert (folder, problems) == (tmp_path / "logs", ())
    assert folder.is_dir()

def test_blank_folder_is_the_repo_logs_folder(tmp_path):
    """Treat a blank NOCTIS_LOG_DIR as unset"""
    assert pick_log_dir({LOG_DIR_VARIABLE: "  "}, tmp_path) == (tmp_path / "logs", ())

def test_relative_folder_counts_from_the_repo_folder(tmp_path):
    """Put a relative NOCTIS_LOG_DIR under base, not the current folder, and create it"""
    folder, problems = pick_log_dir({LOG_DIR_VARIABLE: " var/noctis "}, tmp_path)

    assert (folder, problems) == (tmp_path / "var" / "noctis", ())
    assert folder.is_dir()

def test_absolute_folder_is_used_as_given(tmp_path):
    """Use an absolute NOCTIS_LOG_DIR outside base as it is"""
    elsewhere = tmp_path / "elsewhere"

    assert pick_log_dir({LOG_DIR_VARIABLE: str(elsewhere)}, tmp_path / "repo") == (elsewhere, ())

@pytest.mark.parametrize("raw, error", [("taken", "FileExistsError"), ("bad\0name", "ValueError")])
def test_folder_that_cant_be_written_falls_back_to_logs(tmp_path, raw, error):
    """Fall back to base/logs and name only the variable and the error type, never the path, in the problem"""
    (tmp_path / "taken").write_text("a file, not a folder", encoding="utf-8")

    folder, problems = pick_log_dir({LOG_DIR_VARIABLE: raw}, tmp_path)

    assert folder == tmp_path / "logs" and folder.is_dir()
    assert problems == (f"{LOG_DIR_VARIABLE} can't be written ({error}), so the logs go to logs/",)

def test_folder_that_takes_no_new_files_falls_back_to_logs(tmp_path, monkeypatch):
    """Fall back to base/logs when a new file can't be created in the folder, even though the folder exists"""
    def refuse(**options):
        raise PermissionError("no new files here")

    (tmp_path / "locked").mkdir()
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)

    assert pick_log_dir({LOG_DIR_VARIABLE: "locked"}, tmp_path) == (
        tmp_path / "logs", (f"{LOG_DIR_VARIABLE} can't be written (PermissionError), so the logs go to logs/",))

@pytest.mark.parametrize("program, name", [("/opt/app/src/main.py", "bot"), ("src/fill_stream.py", "fill_stream"),
                                           ("src/watchdog.py", "watchdog"), ("scripts/scheduler.py", "scheduler"),
                                           ("-c", "python"), ("-m", "python"), ("", "python")])
def test_process_is_named_after_the_file_it_runs(program, name):
    """Name main.py's process bot, any other after its file, and one without a file python"""
    assert process_name(program) == name

def test_process_gets_its_own_folder(tmp_path):
    """Create the process's folder inside the log folder"""
    assert pick_process_dir(tmp_path, "bot") == (tmp_path / "bot", ())
    assert (tmp_path / "bot").is_dir()

def test_process_folder_that_cant_be_written_falls_back_to_the_log_folder(tmp_path):
    """Keep logging in the shared folder, with one problem that never names the path, when a file is in the way"""
    (tmp_path / "bot").write_text("a file, not a folder", encoding="utf-8")

    assert pick_process_dir(tmp_path, "bot") == (
        tmp_path, ("The log folder of bot can't be written (FileExistsError), so it shares the main one",))

def test_process_folder_that_takes_no_new_files_falls_back_to_the_log_folder(tmp_path, monkeypatch):
    """Keep logging in the shared folder when the process's folder exists but no file can be created in it"""
    def refuse(**options):
        raise PermissionError("no new files here")

    (tmp_path / "bot").mkdir()
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)

    assert pick_process_dir(tmp_path, "bot") == (
        tmp_path, ("The log folder of bot can't be written (PermissionError), so it shares the main one",))

def test_process_folder_with_a_log_that_cant_be_opened_falls_back_to_the_log_folder(tmp_path):
    """Keep logging in the shared folder when one of the process's log files can't be appended to"""
    (tmp_path / "bot" / "health.log").mkdir(parents=True)

    folder, problems = pick_process_dir(tmp_path, "bot")

    assert (folder, len(problems)) == (tmp_path, 1)

def test_checking_the_process_folder_keeps_its_logs(tmp_path):
    """Leave the lines earlier runs wrote as they are"""
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "health.log").write_text("earlier", encoding="utf-8")

    assert pick_process_dir(tmp_path, "bot") == (tmp_path / "bot", ())
    assert (tmp_path / "bot" / "health.log").read_text(encoding="utf-8") == "earlier"

def test_process_folder_problem_is_reported_and_logged(tmp_path):
    """Hand a process folder's problem to the startup alerts (LOG_DIR_PROBLEMS) and write it in health.log"""
    (tmp_path / "python").write_text("a file, not a folder", encoding="utf-8")

    done = subprocess.run([sys.executable, "-c", "import logger; print(logger.LOG_DIR_PROBLEMS)"], cwd=SRC,
                          env={**os.environ, LOG_DIR_VARIABLE: str(tmp_path)}, check=True, capture_output=True,
                          text=True, timeout=120)

    assert "The log folder of python can't be written" in done.stdout
    assert "The log folder of python can't be written" in (tmp_path / "health.log").read_text(encoding="utf-8")

def test_files_read_back_by_later_runs_stay_in_the_main_log_folder():
    """Keep the watchdog's memory and the saved messages where every process, and an earlier version, finds them"""
    failed_messages = inspect.signature(notifications.configure).parameters["log_dir"].default

    assert (WatchdogLog().path.parent, failed_messages) == (logger.LOG_DIR, logger.LOG_DIR)

def test_two_processes_never_open_the_same_log_file(tmp_path):
    """Write the bot's and the fill stream's lines to different files, so neither blocks the other's rotation"""
    for name in ("main", "fill_stream"):
        program = tmp_path / f"{name}.py"
        program.write_text(f"import logger; logger.health_log.warning('from {name}')", encoding="utf-8")
        subprocess.run([sys.executable, str(program)], check=True, capture_output=True, timeout=120,
                       env={**os.environ, LOG_DIR_VARIABLE: str(tmp_path / "logs"), "PYTHONPATH": str(SRC)})

    lines = {path.relative_to(tmp_path / "logs").as_posix(): path.read_text(encoding="utf-8")
             for path in (tmp_path / "logs").rglob("*.log")}
    assert sorted(lines) == ["bot/errors.log", "bot/health.log", "fill_stream/errors.log", "fill_stream/health.log"]
    assert "from main" in lines["bot/errors.log"] and "from fill_stream" not in lines["bot/errors.log"]

def test_scripts_read_the_logs_from_the_log_folder():
    """Keep every script off a hard-coded logs folder, so NOCTIS_LOG_DIR moves what they read too"""
    hard_coded = [path.name for path in (BASE_DIR / "scripts").rglob("*.py")
                  if HARD_CODED_LOGS.search(path.read_text(encoding="utf-8"))]

    assert hard_coded == []

def test_test_run_writes_every_log_file_outside_the_repo_logs_folder_and_masked():
    """Keep every open log file in the test folder, none in the repo's logs/, each with the redact filter"""
    handlers = [handler for name in [None, *logging.Logger.manager.loggerDict]
                for handler in getattr(logging.getLogger(name), "handlers", [])
                if isinstance(handler, logging.FileHandler) and handler.baseFilename != PYTEST_LOG_FILE]

    assert logger.LOG_DIR != BASE_DIR / "logs"
    assert Path(os.environ[LOG_DIR_VARIABLE]) == logger.LOG_DIR == logger.PROCESS_LOG_DIR.parent
    assert handlers
    assert [handler.baseFilename for handler in handlers
            if Path(handler.baseFilename).parent != logger.PROCESS_LOG_DIR] == []
    assert [handler.baseFilename for handler in handlers if logger.mask_filter not in handler.filters] == []

def test_new_process_writes_its_logs_in_the_set_folder(tmp_path):
    """Write a new Python's log lines into NOCTIS_LOG_DIR and nothing into the repo's logs/"""
    code = "import logger; logger.get_logger('folder_check').info('written')"

    subprocess.run([sys.executable, "-c", code], cwd=SRC, env={**os.environ, LOG_DIR_VARIABLE: str(tmp_path)},
                   check=True, capture_output=True, timeout=120)

    assert "written" in (tmp_path / "python" / "folder_check.log").read_text(encoding="utf-8")
    assert not (BASE_DIR / "logs" / "folder_check.log").exists()
