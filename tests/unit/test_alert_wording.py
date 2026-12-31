"""
test_alert_wording.py
Unit tests for how alerts are shortened: the short text goes to Discord, the full detail to the logs
"""

#Standard Library
import logging
import re
from datetime import date
from pathlib import Path

#Third Party Libraries
import pytest

#Local Imports
from audit.matching import Failure
from audit.messages import pointer, result_line
from execution import order_name
from fills.handler import Alert
from logger import ChangeLog
from notifications import and_list, named

SRC = Path(__file__).resolve().parents[2] / "src"
EMOJI = re.compile("[\u2600-\u27bf\u2b00-\u2bff\U0001f000-\U0001faff]")
DAY = date(2026, 12, 30)
COUNTS = {"fills_at_alpaca": 45, "fills_in_db": 45, "catch_up_fills": 0, "audit_fills": 0}
CHECKED = {"shares_checked": True, "cash_checked": True}

def test_change_log_logs_the_detail_and_sends_the_short_text(caplog):
    """Keep the full detail in the log when the message sent on is shorter"""
    changes, sent = ChangeLog(logging.getLogger("test_alert_wording")), []

    with caplog.at_level(logging.INFO, logger="test_alert_wording"):
        changes.failed("disk", "The disk failed.", sent.append, detail="disk failed: OSError: no space on /dev/x")
        changes.recovered("disk", "The disk works again.", sent.append, detail="disk /dev/x works")

    assert sent == ["The disk failed.", "The disk works again."]
    assert [record.message for record in caplog.records] == ["disk failed: OSError: no space on /dev/x",
                                                             "disk /dev/x works"]

def test_change_log_update_passes_each_side_its_own_detail(caplog):
    """Log the broken detail when the check fails and the back detail when it recovers"""
    changes, sent = ChangeLog(logging.getLogger("test_alert_wording")), []

    with caplog.at_level(logging.INFO, logger="test_alert_wording"):
        changes.update("disk", False, "Broken.", "Back.", sent.append, detail="broken in full")
        changes.update("disk", True, "Broken.", "Back.", sent.append, back_detail="back in full")

    assert (sent, [record.message for record in caplog.records]) == (["Broken.", "Back."],
                                                                     ["broken in full", "back in full"])

def test_fill_alert_logs_its_detail_when_it_is_posted(caplog):
    """Log a fill alert's IDs and error text, and hand the sender the short text with the detail beside it"""
    sent = []

    with caplog.at_level(logging.WARNING):
        Alert("trades", "Short.", "day", detail="order 123: the whole story").post(
            lambda *args, detail: sent.append((*args, detail)))

    assert sent == [("trades", "Short.", "day", "order 123: the whole story")]
    assert "order 123: the whole story" in caplog.text

@pytest.mark.parametrize("client_order_id, name", [
    ("momentum-AAPL-buy-20261028T143005Z-3f9a", "momentum buy AAPL"),
    ("my-strategy-BRK.B-sell-20261028T143005Z-3f9a", "my-strategy sell BRK.B"),
    ("b1f0c2de-0000-4000-8000-000000000000", "b1f0c2de-0000-4000-8000-000000000000")])
def test_order_is_named_by_strategy_side_and_ticker(client_order_id, name):
    """Name the bot's own order in plain words, and leave any other ID as it is"""
    assert order_name(client_order_id) == name

def test_long_lists_name_three_and_count_the_rest():
    """Name at most three items, then how many are left out"""
    assert (named(["A", "B", "C"]), named(["A", "B", "C", "D", "E"])) == ("A, B, C", "A, B, C, +2 more")
    assert (and_list(["A"]), and_list(["A", "B"]), and_list(["A", "B", "C"]), and_list(["A", "B", "C", "D"])) == (
        "A", "A and B", "A, B and C", "A, B, C and 1 more")

def test_clean_audit_says_passed_in_one_line():
    """Say the day, that it passed and how many fills match"""
    assert result_line(DAY, [], COUNTS, **CHECKED) == "Wed Dec 30 passed: all 45 fills match"

def test_failed_audit_lists_its_problems_in_plain_words():
    """List each problem without code names, then the buys it stops"""
    failures = [Failure("missing_in_db", "F", "exec-1"), Failure("eod_position_open", "AAL", None, {}, 12)]

    assert result_line(DAY, failures, COUNTS, **CHECKED) == (
        "Wed Dec 30 failed: 2 problems\n- F: a fill at Alpaca is missing in the database\n"
        "- AAL: still open after the close\nBuys of AAL and F are stopped until this is fixed.")

def test_failed_audit_groups_repeats_and_caps_the_list():
    """Count the same problem on one ticker once, and name at most three problems"""
    failures = [Failure("price_mismatch", "F", f"f{number}") for number in range(2)]
    failures += [Failure("quantity_mismatch", ticker, "f9") for ticker in ("AAL", "GAP", "KSS", "LUMN")]

    lines = result_line(DAY, failures, COUNTS, **CHECKED).splitlines()

    assert lines == ["Wed Dec 30 failed: 6 problems", "- F: a fill's price doesn't match Alpaca (2)",
                     "- AAL: a fill's share count doesn't match Alpaca",
                     "- GAP: a fill's share count doesn't match Alpaca", "- 2 more in the log",
                     "Buys of AAL, F, GAP and 2 more are stopped until this is fixed."]

def test_audit_pointer_is_one_short_line():
    """Point the critical channel to the audit channel with the count and the stopped buys"""
    assert pointer(DAY, [Failure("missing_in_db", "F", "exec-1")]) == (
        "The Wed Dec 30 audit found 1 problem. Buys of F are stopped until it's fixed. Details are in the audit "
        "channel.")

def test_source_has_no_emojis():
    """Keep every message professional: no emoji or check mark anywhere in the source"""
    found = [path.name for path in SRC.rglob("*.py") if EMOJI.search(path.read_text(encoding="utf-8"))]

    assert found == []
