"""
test_monitoring_digests.py
Unit tests for the hourly digests' timing: which window of today's session is due, from the open to the close
"""

#Standard Library
from datetime import date

#Third Party Libraries
import pandas as pd

#Local Imports
from monitoring import digest_detail, digest_messages, digest_window, sent_until
from monitoring.digests import ticker_list
from storage.digests import OrderCount, SignalCount

def ny(text: str):
    """A New York wall-clock time as a UTC datetime"""
    return pd.Timestamp(text).tz_localize("America/New_York").tz_convert("UTC").to_pydatetime()

def session(day: str, close: str = "16:00") -> dict:
    """One trading day as get_calendar gives it"""
    return {"open": pd.Timestamp(f"{day} 09:30", tz="America/New_York").tz_convert("UTC"),
            "close": pd.Timestamp(f"{day} {close}", tz="America/New_York").tz_convert("UTC")}

CALENDAR = {date(2026, 11, 25): session("2026-11-25"), date(2026, 11, 27): session("2026-11-27", close="13:00")}

def test_first_window_runs_from_the_open_to_the_first_whole_hour():
    """Cover 09:30-10:00 at 10:00, the session's first part hour"""

    window = digest_window(CALENDAR, ny("2026-11-25 10:00"), None, 60)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 10:00"))

def test_window_covers_the_hour_after_the_last_one_sent():
    """Cover 10:00-11:00 at 11:00:30 when the digest up to 10:00 went out"""

    window = digest_window(CALENDAR, ny("2026-11-25 11:00:30"), ny("2026-11-25 10:00"), 60)

    assert window == (ny("2026-11-25 10:00"), ny("2026-11-25 11:00"))

def test_nothing_is_due_until_the_next_boundary():
    """Send nothing at 10:59 when the digest up to 10:00 went out"""

    assert digest_window(CALENDAR, ny("2026-11-25 10:59"), ny("2026-11-25 10:00"), 60) is None

def test_missed_hours_earlier_today_go_out_as_one_window():
    """Cover 10:00-13:00 in one window at 13:05 when the last digest sent ended at 10:00"""

    window = digest_window(CALENDAR, ny("2026-11-25 13:05"), ny("2026-11-25 10:00"), 60)

    assert window == (ny("2026-11-25 10:00"), ny("2026-11-25 13:00"))

def test_last_window_ends_at_the_close():
    """Cover 15:00-16:00 after the close, and nothing more once it went out"""

    last = digest_window(CALENDAR, ny("2026-11-25 16:20"), ny("2026-11-25 15:00"), 60)
    after = digest_window(CALENDAR, ny("2026-11-25 18:00"), ny("2026-11-25 16:00"), 60)

    assert (last, after) == ((ny("2026-11-25 15:00"), ny("2026-11-25 16:00")), None)

def test_half_day_ends_at_its_early_close():
    """End the last window at 13:00 on a half day, even hours later"""

    window = digest_window(CALENDAR, ny("2026-11-27 15:00"), ny("2026-11-27 12:00"), 60)

    assert window == (ny("2026-11-27 12:00"), ny("2026-11-27 13:00"))

def test_holiday_and_weekend_have_no_window():
    """Send nothing on Thanksgiving and on a Saturday (no session in the calendar)"""

    assert digest_window(CALENDAR, ny("2026-11-26 12:00"), None, 60) is None
    assert digest_window(CALENDAR, ny("2026-11-28 12:00"), None, 60) is None

def test_before_the_open_nothing_is_due():
    """Send nothing at 09:45, before the first boundary after the open"""

    assert digest_window(CALENDAR, ny("2026-11-25 09:45"), None, 60) is None

def test_digest_sent_on_an_earlier_day_is_never_caught_up():
    """Start today's window at the open when the last digest sent was yesterday's"""

    window = digest_window(CALENDAR, ny("2026-11-25 10:00"), ny("2026-11-24 16:00"), 60)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 10:00"))

def test_shorter_windows_follow_digest_minutes():
    """Cover 09:30-09:45 at 09:45 with 15-minute digests"""

    window = digest_window(CALENDAR, ny("2026-11-25 09:47"), None, 15)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 09:45"))

def test_day_long_window_goes_out_once_after_the_close():
    """Cover the whole session after the close with a DIGEST_MINUTES of 1440 (its only boundary is midnight)"""

    window = digest_window(CALENDAR, ny("2026-11-25 16:01"), None, 1440)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 16:00"))

def test_window_on_a_daylight_saving_day_uses_new_york_hours():
    """Cover 09:30-10:00 New York time in summer too (UTC-4, not UTC-5)"""

    calendar = {date(2026, 7, 1): session("2026-07-01")}

    window = digest_window(calendar, ny("2026-07-01 10:00"), None, 60)

    assert window == (ny("2026-07-01 09:30"), ny("2026-07-01 10:00"))

WINDOW = (ny("2026-11-25 10:00"), ny("2026-11-25 11:00"))
ASSETS = {"momentum": "stock", "breakout": "stock", "spreads": "option"}

COOLDOWN = ("cooldown", "Still waiting after the last exit")
FULL = ("max_positions", "Account holds the maximum positions")
SHADOW = ("shadow", "Strategy is in shadow mode")

def skipped(reason: tuple, ticker: str = "AAPL", signals: int = 1, side: str = "buy") -> SignalCount:
    """One of momentum's untaken signals, with its reason's code and description"""
    return SignalCount("momentum", "day", side, *reason, ticker, signals)

def test_trades_digest_lists_each_strategys_orders_open_positions_and_skipped_buys():
    """Write one trades message per asset: orders and open positions per strategy, then a line per skip reason"""
    orders = [OrderCount("momentum", "day", "buy", 3), OrderCount("momentum", "day", "sell", 2),
              OrderCount("manual", "day", "sell", 1)]
    signals = [skipped(COOLDOWN, "GAP", 2), skipped(COOLDOWN, "AAPL"), skipped(FULL, "F")]

    messages = digest_messages("trades", WINDOW, orders, signals, {("momentum", "day"): 1}, ASSETS, 3)

    assert messages == {"day": "Trades from 10:00 AM to 11:00 AM ET\n"
                               "manual: 0 buys, 1 sell; 0 positions open now\n"
                               "momentum: 3 buys, 2 sells; 1 position open now\n"
                               "Not bought:\n"
                               "- momentum: F (Account holds the maximum positions)\n"
                               "- momentum: GAP x2, AAPL (Still waiting after the last exit)"}

def test_skipped_sells_have_their_own_list():
    """List a skipped sell under Not sold, apart from the skipped buys"""
    signals = [skipped(COOLDOWN, "GAP"), skipped(("open_order", "An order for this is already out"), side="sell")]

    messages = digest_messages("trades", WINDOW, [], signals, {}, ASSETS, 3)

    assert messages["day"].split("\n")[1:] == [
        "Not bought:", "- momentum: GAP (Still waiting after the last exit)",
        "Not sold:", "- momentum: AAPL (An order for this is already out)"]

def test_ticker_list_names_the_most_repeated_then_counts_the_rest():
    """Name at most the given tickers, most repeated first then by name, and count the others"""
    counts = {"F": 1, "GAP": 3, "AAL": 1, "KSS": 2, "BAC": 1}

    assert ticker_list(counts, 3) == "GAP x3, KSS x2, AAL, +2 more"
    assert ticker_list(counts, 5) == "GAP x3, KSS x2, AAL, BAC, F"

def test_shadowing_digest_counts_shadow_signals_only():
    """Write the shadowing message from shadow signals; fills and other skip reasons belong to the trades digest"""
    signals = [skipped(SHADOW, "AAPL", 10), skipped(SHADOW, "MSFT", 4), skipped(SHADOW, "AAPL", 9, side="sell"),
               skipped(COOLDOWN, signals=2)]

    messages = digest_messages("shadowing", WINDOW, [OrderCount("momentum", "day", "buy", 1)], signals, {}, ASSETS, 3)

    assert messages == {"day": "Shadow signals from 10:00 AM to 11:00 AM ET\nmomentum: 14 buys, 9 sells"}

def test_each_asset_gets_its_own_message():
    """Route a swing strategy's and an option strategy's rows to their own assets (feed)"""
    orders = [OrderCount("momentum", "day", "buy", 1), OrderCount("breakout", "swing", "buy", 1),
              OrderCount("spreads", "day", "buy", 2)]

    messages = digest_messages("trades", WINDOW, orders, [], {}, ASSETS, 3)

    assert sorted(messages) == ["day", "options", "swing"]
    assert messages["options"] == ("Trades from 10:00 AM to 11:00 AM ET\n"
                                   "spreads: 2 buys, 0 sells; 0 positions open now")

def test_quiet_window_has_no_message():
    """Write nothing when the window has no fills and no untaken signals, even with positions open"""

    assert digest_messages("trades", WINDOW, [], [], {("momentum", "day"): 2}, ASSETS, 3) == {}
    assert digest_messages("shadowing", WINDOW, [], [skipped(COOLDOWN)], {}, ASSETS, 3) == {}

def test_strategy_not_loaded_is_treated_as_a_stock():
    """Route manual, unknown and retired strategies by holding type as stocks"""

    messages = digest_messages("trades", WINDOW, [OrderCount("unknown", "day", "buy", 1)], [], {}, {}, 3)

    assert list(messages) == ["day"]

def test_digest_detail_names_the_kind_window_and_assets():
    """Save a readable bot_events detail: kind, New York date and times, assets"""

    detail = digest_detail("trades", WINDOW, ["day", "options"])

    assert detail == "trades 2026-11-25 10:00-11:00 ET: day, options"

def test_sent_until_reads_the_window_end_back():
    """Read the end of the saved window back as UTC"""

    assert sent_until("trades 2026-11-25 10:00-13:00 ET: day") == ny("2026-11-25 13:00")

def test_sent_until_of_an_unreadable_detail_is_none():
    """Treat a detail that can't be read as no digest sent (the window starts at the open again)"""

    assert sent_until("trades yesterday") is None
    assert sent_until(None) is None
