"""
test_momentum.py
Unit tests for the momentum strategy: when it buys, when it sells, and where its stop and target go
"""

#Standard Library
from datetime import time

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from config.constants import MARKET_DATA_PROFILES
from strategies import ALL
from strategies.momentum import Momentum

COLUMNS = ["open", "high", "low", "close", "volume"]
"""The order of the numbers in each candle row"""
BREAKOUT_VOLUME = 2000
"""Twice the 1000 every other candle trades"""

def flat_rows(count, price=10.0):
    """Return candles that go nowhere, each touching the same high"""
    return [[price, price + 0.02, price - 0.02, price, 1000] for _ in range(count)]

def candles_from(rows, closes_at="10:30"):
    """Build 15-minute candles whose last one closes at a New York time on a summer day"""
    last_start = pd.Timestamp(f"2026-07-15 {closes_at}", tz="America/New_York") - pd.Timedelta(minutes=15)
    candles = pd.DataFrame(rows, columns=COLUMNS).astype(float)
    candles["timestamp"] = pd.date_range(end=last_start.tz_convert("UTC"), periods=len(rows), freq="15min")
    return candles

def bull_flag_candles(closes_at="10:30", base=10.0, top=10.9, flag_high=None, flag_low=None, opens=10.8,
                      volume=BREAKOUT_VOLUME):
    """Build a quiet base, a pole closing from 10 up to top, a 5-candle flag and a breakout closing 0.3 over top"""
    flag_high, flag_low = flag_high or top, flag_low or top - 0.3
    pole = [[close - 0.05, close + 0.1, close - 0.1, close, 1000]
            for close in (10 + step * (top - 10) / 9 for step in range(10))]
    flag = [[top - 0.1, flag_high, flag_low, top - 0.1, 1000]] * 5
    breakout = [[opens, top + 0.5, opens, round(top + 0.3, 2), volume]]
    return candles_from(flat_rows(32, base) + pole + flag + breakout, closes_at)

def flat_top_candles(window=None):
    """Build a flat top at 10.02 over lows of 9.98, or the last candles given, and a breakout closing at 10.3"""
    window = window or []
    return candles_from(flat_rows(47 - len(window)) + window + [[10.0, 10.35, 10.0, 10.3, BREAKOUT_VOLUME]])

def signal_for(candles, position=0):
    """Return what a new Momentum decides on these candles"""
    return Momentum().generate_signal("AAPL", candles, position)

def test_settings_pass_on_every_market_data_plan():
    """Pass the startup check on every market data plan, so switching plans never skips it"""
    for profile in MARKET_DATA_PROFILES.values():
        Momentum().check_settings(profile)

def test_momentum_is_in_the_list_the_bot_runs():
    """List momentum in strategies.ALL, so the bot builds it"""
    assert Momentum in ALL

def test_lookback_covers_each_pattern():
    """Give each pattern every candle it needs, breakout included"""
    assert Momentum.LOOKBACK_WINDOW >= Momentum.POLE_WINDOW + Momentum.FLAG_WINDOW + 1
    assert Momentum.LOOKBACK_WINDOW >= Momentum.FLAT_TOP_WINDOW + 1

@pytest.mark.parametrize("setting, value, problem", [
    ("MIN_POLE_GAIN", 8, "min_pole_gain 8"), ("MAX_PULLBACK", 50, "max_pullback 50"),
    ("FLAT_TOP_TOLERANCE", 5, "tolerance 5"), ("VOLUME_MULTIPLIER", 0, "volume_multiplier 0"),
    ("MIN_TOUCHES", 11, "min_touches 11"), ("FLAG_WINDOW", 0, "flag_window 0"),
    ("REWARD_TO_RISK", 0, "REWARD_TO_RISK 0"), ("MAX_STOP_PERCENT", 10, "MAX_STOP_PERCENT 10")])
def test_bad_setting_is_caught_at_startup(setting, value, problem):
    """Fail the startup check on a mistyped number, naming it, instead of trading on it or never trading"""
    changed = type("ChangedMomentum", (Momentum,), {setting: value})()

    with pytest.raises(ValueError, match=problem):
        changed.check_settings(MARKET_DATA_PROFILES["delayed"])

@pytest.mark.parametrize("setting", ["POLE_WINDOW", "FLAT_TOP_WINDOW"])
def test_lookback_too_short_for_a_pattern_is_caught_at_startup(setting):
    """Fail the startup check when a pattern needs more candles than the strategy gets"""
    changed = type("ChangedMomentum", (Momentum,), {setting: 60})()

    with pytest.raises(ValueError, match="LOOKBACK_WINDOW 48 is too short"):
        changed.check_settings(MARKET_DATA_PROFILES["delayed"])

def test_bull_flag_buy_stops_at_the_flag_low():
    """Buy a bull flag with the stop at the flag's low and the target at twice the risk"""
    signal = signal_for(bull_flag_candles())

    assert signal.side == "buy"
    assert signal.entry_price == pytest.approx(11.2)
    assert signal.stop_price == pytest.approx(10.6)
    assert signal.target_price == pytest.approx(12.4)
    assert signal.reason == "Bull flag breakout"

def test_flat_top_buy_stops_at_the_window_low():
    """Buy a flat top with the stop at its window's low and the target at twice the risk"""
    signal = signal_for(flat_top_candles())

    assert signal.side == "buy"
    assert signal.entry_price == pytest.approx(10.3)
    assert signal.stop_price == pytest.approx(9.98)
    assert signal.target_price == pytest.approx(10.94)
    assert signal.reason == "Flat top breakout"

def test_stop_is_never_more_than_ten_percent_below_the_entry():
    """Cap the stop 10% under the entry when the price jumped overnight, and aim the target from the capped stop"""
    gap_up = candles_from(flat_rows(47, price=5.0) + [[8.0, 8.3, 7.9, 8.2, BREAKOUT_VOLUME]], closes_at="9:45")

    signal = signal_for(gap_up)

    assert signal.stop_price == pytest.approx(7.38)
    assert signal.target_price == pytest.approx(9.84)
    assert signal.features["window_low"] == pytest.approx(4.98)

@pytest.mark.parametrize("change, buys", [
    ({"top": 10.9}, True), ({"top": 10.7}, False),
    ({"flag_low": 10.51}, True), ({"flag_low": 10.39}, False),
    ({"volume": 1600}, True), ({"volume": 1400}, False)],
    ids=["pole_9%", "pole_7%", "pullback_45%", "pullback_55%", "volume_1.6x", "volume_1.4x"])
def test_bull_flag_buys_only_inside_each_limit(change, buys):
    """Buy just inside each of the bull flag's limits and not just outside it"""
    assert (signal_for(bull_flag_candles(**change)) is not None) is buys

def test_bull_flag_uses_exactly_ten_pole_and_five_flag_candles():
    """Read the pole from its 10th candle and the flag from its 5th, whatever the candles around them did"""
    before = [[10.5, 10.52, 10.48, 10.5, 1000]]
    pole = [[10.0, 10.1, 9.9, 10.0, 1000]] + [[10.9, 11.0, 10.8, 10.9, 1000]] * 8 + [[10.9, 11.0, 10.5, 10.9, 1000]]
    flag = [[10.8, 10.9, 10.6, 10.8, 1000]] + [[10.8, 10.9, 10.7, 10.8, 1000]] * 4
    breakout = [[10.8, 11.25, 10.8, 11.2, BREAKOUT_VOLUME]]

    signal = signal_for(candles_from(flat_rows(31) + before + pole + flag + breakout))

    assert signal.reason == "Bull flag breakout"
    assert signal.features["pole_gain"] == pytest.approx(0.09)
    assert signal.stop_price == pytest.approx(10.6)

@pytest.mark.parametrize("second_high, buys", [(9.98, True), (9.96, False)])
def test_flat_top_needs_a_second_high_within_the_tolerance(second_high, buys):
    """Buy when a second high comes within 0.5% of the 10.02 ceiling, not when it stays further away"""
    window = [[9.8, 9.9, 9.7, 9.8, 1000]] * 8 + [[9.8, 10.02, 9.7, 9.9, 1000], [9.8, second_high, 9.7, 9.9, 1000]]

    assert (signal_for(flat_top_candles(window)) is not None) is buys

def test_flat_top_stop_uses_exactly_ten_candles():
    """Take the stop from the 10 candles before the breakout, not from a lower low just before them"""
    window = [[10.0, 10.02, 9.5, 10.0, 1000], [10.0, 10.02, 9.9, 10.0, 1000]] + flat_rows(9)

    assert signal_for(flat_top_candles(window)).stop_price == pytest.approx(9.9)

@pytest.mark.parametrize("opens", [11.3, 11.2])
def test_no_buy_on_a_candle_that_did_not_rise(opens):
    """Skip a breakout whose candle closed below or at its open, since a red candle is the sell signal"""
    assert signal_for(bull_flag_candles(opens=opens)) is None

def test_bull_flag_comes_first_when_both_match():
    """Use the bull flag's stop, not the flat top's, and save that both matched"""
    signal = signal_for(bull_flag_candles(flag_high=10.97))

    assert signal.stop_price == pytest.approx(10.6)
    assert signal.features["bull_flag"] is True
    assert signal.features["flat_top"] is True

def test_bull_flag_saves_the_values_it_decided_on():
    """Save the close, the EMA, which pattern matched and that pattern's levels as plain numbers"""
    features = signal_for(bull_flag_candles()).features

    assert set(features) == {"close", "ema_20", "bull_flag", "flat_top", "pole_gain", "flag_high", "flag_low",
                             "volume_ratio"}
    assert features["flat_top"] is False
    assert features["volume_ratio"] == pytest.approx(2.0)
    assert all(type(value) in (bool, float) for value in features.values())

def test_flat_top_saves_the_values_it_decided_on():
    """Save the flat top's own levels"""
    features = signal_for(flat_top_candles()).features

    assert set(features) == {"close", "ema_20", "bull_flag", "flat_top", "resistance", "touches", "window_low",
                             "volume_ratio"}
    assert features["bull_flag"] is False
    assert features["touches"] == pytest.approx(10)

def test_no_buy_without_a_pattern():
    """Do nothing when the price is going nowhere"""
    assert signal_for(candles_from(flat_rows(48))) is None

def test_no_buy_below_the_ema():
    """Skip a breakout whose close is still under the EMA after a fall from 20"""
    assert signal_for(bull_flag_candles(base=20.0)) is None

@pytest.mark.parametrize("closes_at", ["9:45", "11:45", "15:30", "16:00"])
def test_buys_at_any_time_of_the_trading_day(closes_at):
    """Buy on a breakout from the day's first candle to its last"""
    assert signal_for(bull_flag_candles(closes_at)).side == "buy"

@pytest.mark.parametrize("closes_at, buys", [("11:30", True), ("11:45", False)])
def test_a_trading_window_still_limits_buys(closes_at, buys):
    """Skip a breakout outside TRADING_WINDOW when one is set, so one setting brings the limit back"""
    morning = type("MorningMomentum", (Momentum,), {"TRADING_WINDOW": (time(9, 30), time(11, 30))})()

    signal = morning.generate_signal("AAPL", bull_flag_candles(closes_at), 0)

    assert (signal is not None) is buys

def test_no_second_buy_while_holding():
    """Do nothing on a breakout when the strategy already holds the ticker"""
    assert signal_for(bull_flag_candles(), position=10) is None

def test_red_candle_sells_a_position_at_any_time_of_day():
    """Sell on a close below the open, also late in the day"""
    candles = candles_from(flat_rows(47) + [[10.0, 10.1, 9.8, 9.9, 1000]], closes_at="15:00")

    signal = signal_for(candles, position=10)

    assert signal.side == "sell"
    assert signal.reason == "Red candle"
    assert signal.entry_price == pytest.approx(9.9)
    assert signal.features == {"open": pytest.approx(10.0), "close": pytest.approx(9.9)}

def test_unchanged_candle_keeps_the_position():
    """Hold when the candle closes exactly at its open"""
    assert signal_for(candles_from(flat_rows(48)), position=10) is None

def test_red_candle_does_nothing_when_flat():
    """Send no sell when there's nothing to sell"""
    candles = candles_from(flat_rows(47) + [[10.0, 10.1, 9.8, 9.9, 1000]])

    assert signal_for(candles) is None

def test_sell_works_on_a_single_candle():
    """Sell on a red candle even when there's too little history to calculate anything"""
    candles = candles_from([[10.0, 10.1, 9.8, 9.9, 1000]])

    assert signal_for(candles, position=10).side == "sell"

def test_no_buy_on_too_little_history():
    """Do nothing, without an error, when the EMA has no value yet"""
    assert signal_for(bull_flag_candles().tail(16)) is None

@pytest.mark.parametrize("column", ["open", "close"])
def test_missing_price_while_holding_raises(column):
    """Raise when the last candle has no open or close, so a held ticker alerts instead of quietly not selling"""
    candles = candles_from(flat_rows(48))
    candles.loc[47, column] = float("nan")

    with pytest.raises(ValueError, match="AAPL's last candle has no open or close"):
        signal_for(candles, position=10)
