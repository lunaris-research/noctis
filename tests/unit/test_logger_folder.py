"""
test_logger_folder.py
Unit tests for where the log files go: NOCTIS_LOG_DIR picks the folder, a folder that can't be written falls back to
logs/, and a test run never writes into the repo's logs/
"""

#Standard Library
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
from config.constants import LOG_DIR_VARIABLE
from logger import BASE_DIR, pick_log_dir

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
    assert Path(os.environ[LOG_DIR_VARIABLE]) == logger.LOG_DIR
    assert handlers
    assert [handler.baseFilename for handler in handlers if Path(handler.baseFilename).parent != logger.LOG_DIR] == []
    assert [handler.baseFilename for handler in handlers if logger.mask_filter not in handler.filters] == []

def test_new_process_writes_its_logs_in_the_set_folder(tmp_path):
    """Write a new Python's log lines into NOCTIS_LOG_DIR and nothing into the repo's logs/"""
    code = "import logger; logger.get_logger('folder_check').info('written')"

    subprocess.run([sys.executable, "-c", code], cwd=SRC, env={**os.environ, LOG_DIR_VARIABLE: str(tmp_path)},
                   check=True, capture_output=True, timeout=120)

    assert "written" in (tmp_path / "folder_check.log").read_text(encoding="utf-8")
    assert not (BASE_DIR / "logs" / "folder_check.log").exists()
