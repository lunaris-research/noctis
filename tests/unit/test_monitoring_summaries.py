"""
test_monitoring_summaries.py
Unit tests for the daily summaries: when each one is due (after the close, once its job finished or at
SUMMARY_LATEST_TIME) and what it says per asset
"""

#Standard Library
from datetime import date, datetime, time
from decimal import Decimal

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from monitoring import (LATE, READY, SummaryFacts, summary_day, summary_detail, summary_due, summary_messages)
from monitoring.summaries import SUMMARY_EVENTS
from storage.digests import DayEvent, DayResult, OrderCount, ShadowResult

def ny(text: str):
    """A New York wall-clock time as a UTC datetime"""
    return pd.Timestamp(text).tz_localize("America/New_York").tz_convert("UTC").to_pydatetime()

def session(day: str, close: str = "16:00") -> dict:
    """One trading day as get_calendar gives it"""
    return {"open": pd.Timestamp(f"{day} 09:30", tz="America/New_York").tz_convert("UTC"),
            "close": pd.Timestamp(f"{day} {close}", tz="America/New_York").tz_convert("UTC")}

CALENDAR = {date(2026, 11, 25): session("2026-11-25"), date(2026, 11, 27): session("2026-11-27", close="13:00")}
LATEST = time(18, 0)
WEDNESDAY = date(2026, 11, 25)

def test_summary_is_due_once_its_job_finished_after_the_close():
    """Send at 16:20 when today's audit (or labeler) has run"""

    assert summary_due(CALENDAR, ny("2026-11-25 16:20"), None, True, LATEST) == READY

def test_summary_waits_for_its_job_until_the_latest_time():
    """Wait at 17:59 while the job hasn't finished, and send late at 18:00"""

    assert summary_due(CALENDAR, ny("2026-11-25 17:59"), None, False, LATEST) is None
    assert summary_due(CALENDAR, ny("2026-11-25 18:00"), None, False, LATEST) == LATE

def test_summary_is_never_due_before_the_close():
    """Send nothing while the market is open, even with the job done"""

    assert summary_due(CALENDAR, ny("2026-11-25 15:59"), None, True, LATEST) is None

def test_summary_sent_today_isnt_due_again():
    """Send nothing more once today's summary went out"""

    assert summary_due(CALENDAR, ny("2026-11-25 19:00"), WEDNESDAY, True, LATEST) is None

def test_half_day_summary_follows_its_early_close():
    """Send at 13:20 on a half day once the job ran"""

    assert summary_due(CALENDAR, ny("2026-11-27 13:20"), date(2026, 11, 25), True, LATEST) == READY

def test_no_summary_on_a_holiday():
    """Send nothing on Thanksgiving (no session)"""

    assert summary_due(CALENDAR, ny("2026-11-26 19:00"), None, True, LATEST) is None

FACTS = SummaryFacts(day=WEDNESDAY,
                     orders=[OrderCount("momentum", "day", "buy", 2), OrderCount("momentum", "day", "sell", 2)],
                     results=[DayResult("momentum", "day", 2, 1, Decimal("8.5000"))],
                     shadow=[ShadowResult("scout", "day", 5, 2, 2, 1, 0)],
                     events=[DayEvent("job_failed", "digests: down", "bot", None, datetime(2026, 11, 25, 15, 5))],
                     data_warnings={"ATYR": 5, "BODI": 1, "CSBR": 1, "GAP": 1})
QUIET = SummaryFacts(day=WEDNESDAY, orders=[], results=[], shadow=[], events=[], data_warnings={})
STRATEGY_EVENTS = {"drawdown_limit": "its drawdown limit", "daily_halt_day": "its daily limit for day trades",
                   "daily_halt_swing": "its daily limit for swing trades"}

def test_trades_summary_lists_each_strategy_then_the_bot():
    """Write each loaded strategy's orders, closed positions, wins and P/L, then the data warnings and events"""

    messages = summary_messages("summary_trades", FACTS, False, {}, {"momentum": "day", "breakout": "day"}, 3)

    assert messages == {"day": "Wed Nov 25\n"
                               "breakout: no trades\n"
                               "momentum: 2 buys, 2 sells; 2 closed, 1 won; P/L $8.50\n"
                               "Data warnings: 8 (ATYR x5, BODI, CSBR, +1 more)\n"
                               "Today: digests job failed at 10:05 AM ET"}

@pytest.mark.parametrize("pnl, shown", [(Decimal("-8.2500"), "-$8.25"), (Decimal("1234.5"), "$1,234.50"),
                                        (Decimal("0"), "$0.00"), (Decimal("-0.0010"), "$0.00"), (None, "unknown")])
def test_pnl_is_shown_in_dollars_with_its_sign_first(pnl, shown):
    """Write a loss as -$8.25, and say that P/L is unknown when a closed position had none"""
    facts = QUIET._replace(results=[DayResult("momentum", "day", 1, 0, pnl)])

    messages = summary_messages("summary_trades", facts, False, {}, {}, 3)

    assert messages["day"] == f"Wed Nov 25\nmomentum: 0 buys, 0 sells; 1 closed, 0 won; P/L {shown}"

def event(event_type: str, details: str, *, process: str | None = None, strategy: str | None = None, hour: int = 15,
          minute: int = 0) -> DayEvent:
    """One bot_events row at a UTC time (15:00 is 10:00 AM in New York)"""
    return DayEvent(event_type, details, process, strategy, datetime(2026, 11, 25, hour, minute))

@pytest.mark.parametrize("row, said", [
    (event("restart_reason", "unknown: no stop record", process="bot"), "bot restarted at 10:00 AM ET"),
    (event("restart_reason", "deploy (a -> b)", process="fill_stream"), "fill stream restarted at 10:00 AM ET"),
    (event("restart_reason", "first start", process="bot"), "bot started at 10:00 AM ET"),
    (event("restart_reason", "crash: boom"), "bot restarted at 10:00 AM ET"),
    (event("job_failed", "failed_report: down"), "failed report job failed at 10:00 AM ET"),
    (event("kill_switch", "Account down 5%"), "kill switch came on at 10:00 AM ET"),
    (event("drawdown_limit", "...", strategy="momentum"), "momentum hit its drawdown limit at 10:00 AM ET"),
    (event("daily_halt_day", "...", strategy="momentum"), "momentum hit its daily limit for day trades at 10:00 AM ET"),
    (event("daily_halt_swing", "...", strategy="momentum"),
     "momentum hit its daily limit for swing trades at 10:00 AM ET"),
    (event("mode_changed", "momentum: shadow -> live", strategy="momentum"),
     "momentum switched from shadow to live at 10:00 AM ET"),
])
def test_each_event_is_said_in_plain_words(row, said):
    """Say what happened and when in New York, without event names or error text"""
    messages = summary_messages("summary_trades", QUIET._replace(events=[row]), False, {}, {"momentum": "day"}, 3)

    assert messages["day"].split("\n")[-1] == f"Today: {said}"

@pytest.mark.parametrize("event_type, said", [
    ("restart_reason", "bot restarted"), ("job_failed", "a job failed"), ("kill_switch", "kill switch came on"),
    ("mode_changed", "a strategy's mode changed"),
    *((event_type, f"a strategy hit {limit}") for event_type, limit in STRATEGY_EVENTS.items())])
@pytest.mark.parametrize("details", [None, ""])
def test_event_without_details_still_reads_well(event_type, said, details):
    """Say what's known when a row has no details, process or strategy"""
    messages = summary_messages("summary_trades", QUIET._replace(events=[event(event_type, details)]), False, {},
                                {"momentum": "day"}, 3)

    assert messages["day"].split("\n")[-1] == f"Today: {said} at 10:00 AM ET"

def test_every_event_a_summary_lists_has_its_own_words():
    """Say each of SUMMARY_EVENTS differently, so a type added later can't be described as another"""
    said = {summary_messages("summary_trades", QUIET._replace(events=[event(event_type, "")]), False, {},
                             {"momentum": "day"}, 3)["day"] for event_type in SUMMARY_EVENTS}

    assert len(said) == len(SUMMARY_EVENTS)

def test_repeated_event_is_said_once_with_its_last_time():
    """Group the same event into one count with the last time, in the order each first happened"""
    rows = [event("restart_reason", "clean stop (SIGINT)", process="bot"),
            event("job_failed", "digests: down", minute=5),
            event("restart_reason", "unknown: no stop record", process="bot", minute=35)]

    messages = summary_messages("summary_trades", QUIET._replace(events=rows), False, {}, {"momentum": "day"}, 3)

    assert messages["day"].endswith("\nToday: bot restarted 2 times, last at 10:35 AM ET, "
                                    "digests job failed at 10:05 AM ET")

def test_strategys_first_mode_is_not_an_event():
    """Leave out the row saved the first time a strategy is seen, as the routine channel does"""
    rows = [event("mode_changed", "momentum: none -> shadow", strategy="momentum")]

    messages = summary_messages("summary_trades", QUIET._replace(events=rows), False, {}, {"momentum": "day"}, 3)

    assert messages["day"] == "Wed Nov 25\nmomentum: no trades"

def test_shadow_summary_lists_each_strategys_simulated_outcomes():
    """Write each strategy's shadow buys, wins, losses and the ones still waiting"""

    messages = summary_messages("summary_shadow", FACTS, False, {"scout": "stock"}, {"scout": "day"}, 3)

    assert messages == {"day": "Shadow trades, Wed Nov 25\nscout: 5 buys; 2 won, 2 lost, 1 waiting"}

def test_shadow_buys_that_couldnt_be_scored_are_named_only_when_there_are_some():
    """Add the buys taken off the labeler's list, so the outcomes still add up to the buys"""
    facts = QUIET._replace(shadow=[ShadowResult("scout", "day", 6, 2, 2, 1, 1)])

    messages = summary_messages("summary_shadow", facts, False, {}, {}, 3)

    assert messages["day"].endswith("scout: 6 buys; 2 won, 2 lost, 1 waiting, 1 not scored")

def test_late_summary_says_its_numbers_may_change():
    """End a summary sent at SUMMARY_LATEST_TIME with what isn't finished"""

    trades = summary_messages("summary_trades", FACTS, True, {}, {"momentum": "day"}, 3)["day"]
    shadow = summary_messages("summary_shadow", FACTS, True, {}, {"scout": "day"}, 3)["day"]

    assert trades.endswith("\nThe audit isn't finished; numbers may change.")
    assert shadow.endswith("\nThe shadow results aren't finished; numbers may change.")

def test_quiet_day_still_sends_each_loaded_assets_summary():
    """Send a summary to each loaded strategy's asset on a day with nothing to report"""
    strategies = {"momentum": "day", "breakout": "swing"}

    trades = summary_messages("summary_trades", QUIET, False, {}, strategies, 3)
    shadow = summary_messages("summary_shadow", QUIET, False, {}, strategies, 3)

    assert trades == {"day": "Wed Nov 25\nmomentum: no trades", "swing": "Wed Nov 25\nbreakout: no trades"}
    assert shadow == {asset: "Shadow trades, Wed Nov 25\nNo shadow buys today." for asset in ("day", "swing")}

def test_each_asset_gets_its_own_strategies():
    """Route an option strategy's results to the options summary"""
    facts = QUIET._replace(orders=[OrderCount("spreads", "day", "buy", 1)])

    messages = summary_messages("summary_trades", facts, False, {"spreads": "option"},
                                {"spreads": "options", "momentum": "day"}, 3)

    assert messages == {"day": "Wed Nov 25\nmomentum: no trades",
                        "options": "Wed Nov 25\nspreads: 1 buy, 0 sells; 0 closed, 0 won; P/L $0.00"}

def test_one_strategys_day_and_swing_results_go_to_their_own_summaries():
    """Keep a strategy's swing orders and results out of its day summary, with the bot's lines in both"""
    facts = QUIET._replace(orders=[OrderCount("momentum", "day", "buy", 2), OrderCount("momentum", "swing", "buy", 1)],
                           results=[DayResult("momentum", "day", 2, 1, Decimal("3")),
                                    DayResult("momentum", "swing", 1, 0, Decimal("-2"))],
                           events=[event("kill_switch", "Account down 5%")], data_warnings={"GAP": 1})
    shared = "Data warnings: 1 (GAP)\nToday: kill switch came on at 10:00 AM ET"

    messages = summary_messages("summary_trades", facts, False, {}, {"momentum": "day"}, 3)

    assert messages == {
        "day": f"Wed Nov 25\nmomentum: 2 buys, 0 sells; 2 closed, 1 won; P/L $3.00\n{shared}",
        "swing": f"Wed Nov 25\nmomentum: 1 buy, 0 sells; 1 closed, 0 won; P/L -$2.00\n{shared}"}

def test_summary_detail_names_the_kind_day_and_assets():
    """Save a readable bot_events detail that summary_day reads back"""

    detail = summary_detail("summary_trades", WEDNESDAY, ["day"])

    assert (detail, summary_day(detail)) == ("summary_trades 2026-11-25: day", WEDNESDAY)

def test_summary_day_of_an_unreadable_detail_is_none():
    """Treat a detail that can't be read as no summary sent"""

    assert (summary_day("summary_trades soon"), summary_day(None)) == (None, None)
