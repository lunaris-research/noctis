"""
test_exerciser.py
Unit tests for the exerciser: the dev test strategy that forces each order path on a fixed list of tickers
"""

#Standard Library
from datetime import date, timedelta

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from strategies import ALL, check_classes
from strategies.exerciser import SCENARIOS, Exerciser

DELAYED_PROFILE = {"feed": "sip", "lag_minutes": 15, "min_time_frame_minutes": 15}
FIRST_DAY = date(2026, 12, 21)

def candles_closing_at(day: date, closes_at: str, close: float = 10.0) -> pd.DataFrame:
    """One 15-minute candle that closes at this New York time on this day, stamped at its start in UTC like Alpaca's"""
    start = pd.Timestamp(f"{day} {closes_at}", tz="America/New_York") - pd.Timedelta(minutes=15)
    return pd.DataFrame({"timestamp": [start.tz_convert("UTC")], "open": [close], "high": [close], "low": [close],
                         "close": [close], "volume": [1000.0]})

def day_for(ticker: str, scenario: str) -> date:
    """Return the first day from FIRST_DAY on which the ticker runs this scenario"""
    for offset in range(len(SCENARIOS)):
        day = FIRST_DAY + timedelta(days=offset)
        if Exerciser().scenario_for(ticker, day) == scenario:
            return day
    raise AssertionError(f"{ticker} never runs {scenario}")

def signal_at(ticker: str, scenario: str, closes_at: str, position: int = 0, close: float = 10.0):
    """Return the exerciser's signal for the ticker on a day it runs this scenario"""
    return Exerciser().generate_signal(ticker, candles_closing_at(day_for(ticker, scenario), closes_at, close), position)

def test_exerciser_passes_its_settings_check_and_is_built_by_the_bot():
    """Load on the delayed plan and sit in strategies.ALL, so dev's bot runs it"""
    Exerciser().check_settings(DELAYED_PROFILE)

    assert Exerciser in ALL

def test_tickers_are_three_of_each_size():
    """Trade three small, three mid and three large caps, all of them TICKERS"""
    tiers = Exerciser.TIERS

    assert ({tier: len(tickers) for tier, tickers in tiers.items()}, Exerciser.TICKERS) == (
        {"small": 3, "mid": 3, "large": 3}, tiers["small"] + tiers["mid"] + tiers["large"])

def test_every_scenario_runs_every_day():
    """Give the nine tickers every scenario each day"""
    for offset in range(7):
        day = FIRST_DAY + timedelta(days=offset)

        assert {Exerciser().scenario_for(ticker, day) for ticker in Exerciser.TICKERS} == set(SCENARIOS)

def test_each_ticker_runs_every_scenario_over_six_days():
    """Rotate each ticker through every scenario, so each size meets every path during the test"""
    for ticker in Exerciser.TICKERS:
        days = [FIRST_DAY + timedelta(days=offset) for offset in range(len(SCENARIOS))]

        assert {Exerciser().scenario_for(ticker, day) for day in days} == set(SCENARIOS)

def test_ticker_off_its_list_is_never_traded():
    """Ignore watchlist tickers: the exerciser trades only its own list"""
    for closes_at in ("10:00", "10:30", "11:00", "12:00", "15:30"):

        assert Exerciser().generate_signal("EUDA", candles_closing_at(FIRST_DAY, closes_at), 0) is None

@pytest.mark.parametrize("ticker, percent", [("SNDL", 0.03), ("AAL", 0.02), ("F", 0.01)])
def test_bracket_buys_once_at_ten_with_its_sizes_bracket(ticker, percent):
    """Buy at the 10:00 close with a bracket as close as the size allows, so a stop or a target fills during the day"""
    signal = signal_at(ticker, "bracket", "10:00", close=100.0)

    assert (signal.side, signal.stop_price, signal.target_price) == (
        "buy", pytest.approx(100 * (1 - percent)), pytest.approx(100 * (1 + percent)))
    assert (signal_at(ticker, "bracket", "10:15"), signal_at(ticker, "bracket", "10:00", position=5)) == (None, None)

def test_signal_sell_buys_wide_then_sells_an_hour_later():
    """Buy at 10:30 with a wide bracket and sell from 11:30 on, so the open legs are cancelled before the sell"""
    buy = signal_at("BAC", "signal_sell", "10:30", close=100.0)

    assert (buy.side, buy.stop_price, buy.target_price) == ("buy", pytest.approx(92.0), pytest.approx(108.0))
    assert signal_at("BAC", "signal_sell", "11:15", position=5) is None
    assert signal_at("BAC", "signal_sell", "11:30", position=5).side == "sell"
    assert signal_at("BAC", "signal_sell", "11:30") is None

def test_end_of_day_buys_wide_at_eleven_and_never_sells():
    """Buy at 11:00 and hold, so only the end-of-day close sells it"""
    buy = signal_at("PFE", "end_of_day", "11:00", close=100.0)

    assert (buy.side, buy.stop_price) == ("buy", pytest.approx(92.0))
    assert [signal_at("PFE", "end_of_day", time, position=5) for time in ("11:15", "14:00", "15:45")] == [None] * 3

def test_rebuy_buys_whenever_flat_from_ten_to_one():
    """Buy again each candle it holds nothing from 10:00 to 13:00, so a stop-loss is followed by a cooldown skip"""
    assert [getattr(signal_at("KSS", "rebuy", time), "side", None) for time in ("09:45", "10:00", "11:30", "13:00",
                                                                             "13:15")] == [None, "buy", "buy", "buy",
                                                                                           None]
    assert signal_at("KSS", "rebuy", "11:30", position=3) is None

def test_stacked_buys_three_times_even_while_holding():
    """Buy at 12:00, 12:15 and 12:30 while holding, so the third is refused for too many positions on one ticker"""
    sides = [getattr(signal_at("GAP", "stacked", time, position=4), "side", None)
             for time in ("11:45", "12:00", "12:15", "12:30", "12:45")]

    assert sides == [None, "buy", "buy", "buy", None]

def test_late_buy_buys_after_the_last_buy_time():
    """Buy on the 15:30 close, which the bot sees after its last buy time, so the order review refuses it"""
    assert signal_at("LUMN", "late_buy", "15:30").side == "buy"
    assert signal_at("LUMN", "late_buy", "15:15") is None

def test_signal_names_its_scenario_and_size():
    """Say the scenario and size in the reason and save both as numbers, so skips can be counted by size"""
    signal = signal_at("CLOV", "bracket", "10:00", close=4.0)

    assert signal.reason == "bracket small_cap"
    assert signal.features == {"close": 4.0, "scenario": SCENARIOS.index("bracket"), "size": 0,
                               "bracket_percent": 0.03}

def test_every_bracket_leaves_room_for_the_price_check():
    """Keep each stop at least 1% away, so price_moved still allows a 0.5% move since the 15-minute-old candle"""
    assert min(Exerciser.BRACKET_PERCENT.values()) >= 0.01 and Exerciser.WIDE_PERCENT > max(
        Exerciser.BRACKET_PERCENT.values())

@pytest.mark.parametrize("environment, blocked", [("dev", False), ("test", False), ("prod", True)])
def test_exerciser_runs_only_in_dev_and_test(environment, blocked):
    """Keep the exerciser out of prod by its own ENVIRONMENTS, whatever the settings say"""

    [check] = check_classes([Exerciser()], DELAYED_PROFILE, environment)

    assert (check.blocked, check.can_run) == (blocked, not blocked)

@pytest.mark.parametrize("ticker, scenario, closes_at", [("BAC", "signal_sell", "10:30"), ("PFE", "end_of_day", "11:00"),
                                                         ("LUMN", "late_buy", "15:30")])
def test_scenario_buy_waits_until_it_holds_nothing(ticker, scenario, closes_at):
    """Skip a scenario's buy while it still holds the ticker, so only stacked opens a second position"""

    assert signal_at(ticker, scenario, closes_at, position=5) is None

def test_buy_time_is_new_york_time_in_summer_too():
    """Buy on the candle closing at 10:00 New York time on a daylight-saving day, not 10:00 UTC"""
    day = next(date(2026, 7, 1) + timedelta(days=offset) for offset in range(len(SCENARIOS))
               if Exerciser().scenario_for("F", date(2026, 7, 1) + timedelta(days=offset)) == "bracket")

    signals = [Exerciser().generate_signal("F", candles_closing_at(day, closes_at), 0) for closes_at in ("10:00", "06:00")]

    assert [getattr(signal, "side", None) for signal in signals] == ["buy", None]
