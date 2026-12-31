"""
test_logger_encoding.py
Unit tests for the log files' encoding: every file is UTF-8, so a line with a character outside the Windows code page
(like "→") is written whole, never dropped
"""

#Standard Library
import uuid

#Third Party Libraries
import pytest

#Local Imports
from logger import PROCESS_LOG_DIR, get_logger

ARROW_LINE = "Settled order-1: pending_new → filled"

@pytest.fixture
def fresh_logger():
    """A logger with a name no other test uses, its handlers closed afterwards so Windows can delete its file"""
    name = f"encoding_{uuid.uuid4().hex[:8]}"
    log = get_logger(name)
    yield name, log
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()

def test_log_file_keeps_a_character_outside_the_windows_code_page(fresh_logger):
    """Write a line with "→" to the logger's own file as UTF-8"""
    name, log = fresh_logger

    log.info(ARROW_LINE)

    assert ARROW_LINE in (PROCESS_LOG_DIR / f"{name}.log").read_text(encoding="utf-8")

def test_errors_file_keeps_a_character_outside_the_windows_code_page(fresh_logger):
    """Write a warning with "→" to errors.log as UTF-8"""
    _, log = fresh_logger
    marker = f"{ARROW_LINE} ({uuid.uuid4().hex[:8]})"

    log.warning(marker)

    assert marker in (PROCESS_LOG_DIR / "errors.log").read_text(encoding="utf-8", errors="replace")
