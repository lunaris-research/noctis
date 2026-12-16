"""
test_patterns.py
Unit tests for the candlestick pattern functions
"""

#Third Party Libraries
import pandas as pd
import pandas.testing as pdt
import pytest

#Local Imports
from patterns import detect_bull_flag, detect_flat_top

COLUMNS = ["open", "high", "low", "close", "volume"]
"""The order of the numbers in each candle row"""
BULL_FLAG_ROWS = [
    [10.0, 10.1, 9.9, 10.0, 100],
    [10.0, 10.6, 10.0, 10.5, 300],
    [10.5, 11.0, 10.4, 10.9, 300],
    [10.9, 10.9, 10.6, 10.7, 100],
    [10.7, 10.8, 10.5, 10.6, 100],
    [10.6, 11.2, 10.6, 11.1, 200],
    [11.1, 11.1, 11.0, 11.0, 100],
]
"""A 3-candle pole, a 2-candle flag, the breakout (row 5) and one quiet candle"""
FLAT_TOP_ROWS = [
    [9.6, 10.00, 9.5, 9.7, 100],
    [9.7, 9.80, 9.4, 9.6, 100],
    [9.6, 9.96, 9.6, 9.8, 100],
    [9.8, 9.70, 9.55, 9.6, 100],
    [9.6, 10.30, 9.6, 10.2, 200],
    [10.2, 10.2, 10.1, 10.1, 100],
]
"""A 4-candle top tested twice, the breakout (row 4) and one quiet candle"""

def bull_flag(candles, **changes):
    """Run detect_bull_flag with windows that fit BULL_FLAG_ROWS"""
    settings = {"pole_window": 3, "flag_window": 2, "min_pole_gain": 0.08, "max_pullback": 0.5,
                "volume_multiplier": 1.5}
    return detect_bull_flag(candles, **(settings | changes))

def flat_top(candles, **changes):
    """Run detect_flat_top with a window that fits FLAT_TOP_ROWS"""
    settings = {"window": 4, "tolerance": 0.005, "min_touches": 2, "volume_multiplier": 1.5}
    return detect_flat_top(candles, **(settings | changes))

def candles_from(rows, changes=()):
    """Build candles from rows, with (row, column, value) changes applied"""
    candles = pd.DataFrame(rows, columns=COLUMNS).astype(float)
    for row, column, value in changes:
        candles.loc[row, column] = value
    return candles

PATTERNS = [(bull_flag, BULL_FLAG_ROWS, 5), (flat_top, FLAT_TOP_ROWS, 4)]
"""Each pattern with its sample rows and the row of its breakout"""

@pytest.fixture(params=PATTERNS, ids=["bull_flag", "flat_top"])
def pattern(request):
    """Give each pattern with its sample rows and the row of its breakout"""
    return request.param

def test_bull_flag_matches_hand_calculation():
    """Match hand-calculated levels on the breakout candle"""
    breakout = bull_flag(candles_from(BULL_FLAG_ROWS)).loc[5]

    assert breakout["match"]
    assert breakout["pole_gain"] == pytest.approx(0.09)
    assert breakout["flag_high"] == pytest.approx(10.9)
    assert breakout["flag_low"] == pytest.approx(10.5)
    assert breakout["volume_ratio"] == pytest.approx(2.0)

def test_bull_flag_needs_a_pole_that_ends_higher():
    """Find no bull flag when one spike made the pole's high and the price ended where it started"""
    spike = [(1, "close", 10.0), (2, "close", 10.1)]

    assert not bull_flag(candles_from(BULL_FLAG_ROWS, spike))["match"].any()

def test_bull_flag_needs_a_flag_under_the_pole():
    """Find no bull flag when the price kept climbing past the pole instead of pulling back"""
    climb = [(3, "high", 11.5), (3, "low", 10.9), (4, "low", 10.9), (5, "close", 11.6)]

    assert not bull_flag(candles_from(BULL_FLAG_ROWS, climb))["match"].any()

def test_pullback_is_measured_against_the_poles_whole_height():
    """Measure the pullback from the pole's lowest low, its first candle's included: 0.9 of 2.0 is under half"""
    tall_pole = [(0, "low", 9.0), (4, "low", 10.1)]

    assert bull_flag(candles_from(BULL_FLAG_ROWS, tall_pole)).loc[5, "match"]

def test_bull_flag_accepts_a_pole_gain_exactly_at_its_limit():
    """Count a pole that rose exactly min_pole_gain, from 10 to 15"""
    candles = candles_from(BULL_FLAG_ROWS, [(2, "high", 16.0), (2, "close", 15.0)])

    result = bull_flag(candles, min_pole_gain=0.5, max_pullback=0.95)

    assert result.loc[5, "match"]

def test_bull_flag_accepts_a_pullback_exactly_at_its_limit():
    """Count a flag that gave back exactly max_pullback, 0.5 of a pole 1.0 high"""
    result = bull_flag(candles_from(BULL_FLAG_ROWS, [(0, "low", 10.0)]))

    assert result.loc[5, "match"]

def test_flat_top_counts_a_high_exactly_at_the_tolerance():
    """Count a touch whose high is exactly resistance x (1 - tolerance)"""
    highs = [(1, "high", 4.0), (2, "high", 5.0), (3, "high", 4.0)]

    assert flat_top(candles_from(FLAT_TOP_ROWS, highs), tolerance=0.5).loc[4, "touches"] == 2

def test_breakout_candles_own_low_is_not_the_flag_low():
    """Leave the breakout candle out of flag_low, so it can't move the stop"""
    result = bull_flag(candles_from(BULL_FLAG_ROWS, [(5, "low", 9.0)]))

    assert result.loc[5, "flag_low"] == pytest.approx(10.5)

def test_breakout_candles_own_low_is_not_the_window_low():
    """Leave the breakout candle out of window_low, so it can't move the stop"""
    result = flat_top(candles_from(FLAT_TOP_ROWS, [(4, "low", 9.0)]))

    assert result.loc[4, "window_low"] == pytest.approx(9.4)

def test_flat_top_with_a_missing_low_does_not_match():
    """Find no flat top when a low is missing, since there'd be no price for the stop"""
    assert not flat_top(candles_from(FLAT_TOP_ROWS, [(1, "low", float("nan"))]))["match"].any()

def test_flat_top_matches_hand_calculation():
    """Match hand-calculated levels on the breakout candle"""
    breakout = flat_top(candles_from(FLAT_TOP_ROWS)).loc[4]

    assert breakout["match"]
    assert breakout["resistance"] == pytest.approx(10.0)
    assert breakout["touches"] == 2
    assert breakout["window_low"] == pytest.approx(9.4)
    assert breakout["volume_ratio"] == pytest.approx(2.0)

@pytest.mark.parametrize("change", [(0, "close", 10.5), (4, "low", 10.4), (5, "close", 10.9), (5, "volume", 149)],
                         ids=["small_pole", "deep_pullback", "no_breakout", "low_volume"])
def test_bull_flag_needs_every_rule(change):
    """Find no bull flag when a single rule fails"""
    assert not bull_flag(candles_from(BULL_FLAG_ROWS, [change]))["match"].any()

@pytest.mark.parametrize("change", [(2, "high", 9.90), (4, "close", 10.0), (4, "volume", 149)],
                         ids=["one_touch", "no_breakout", "low_volume"])
def test_flat_top_needs_every_rule(change):
    """Find no flat top when a single rule fails"""
    assert not flat_top(candles_from(FLAT_TOP_ROWS, [change]))["match"].any()

def test_pattern_accepts_volume_exactly_at_the_multiplier(pattern):
    """Count a breakout whose volume is exactly the multiplier times the average"""
    detect, rows, breakout = pattern

    result = detect(candles_from(rows, [(breakout, "volume", 150)]))

    assert result.loc[breakout, "match"]

def test_pattern_needs_volume_before_the_breakout(pattern):
    """Find no pattern when the candles before the breakout traded nothing"""
    detect, rows, breakout = pattern

    result = detect(candles_from(rows, [(row, "volume", 0) for row in range(breakout)]))

    assert not result["match"].any()

def test_pattern_matches_only_the_breakout_candle(pattern):
    """Return True or False for every candle, with levels only on the match"""
    detect, rows, breakout = pattern

    result = detect(candles_from(rows))

    assert result["match"].dtype == bool
    assert result.index[result["match"]].tolist() == [breakout]
    assert result.drop(columns="match").drop(index=breakout).isna().all(axis=None)

def test_pattern_keeps_candle_index(pattern):
    """Return one row per candle on the candles' index"""
    detect, rows, _ = pattern
    candles = candles_from(rows)
    candles.index = candles.index + 100

    assert detect(candles).index.equals(candles.index)

def test_pattern_does_not_look_ahead(pattern):
    """Keep every earlier row unchanged as each new candle arrives"""
    detect, rows, _ = pattern
    candles = candles_from(rows)
    complete = detect(candles)

    for count in range(1, len(candles)):
        pdt.assert_frame_equal(detect(candles.iloc[:count]), complete.iloc[:count])

def test_pattern_finds_nothing_in_too_few_candles(pattern):
    """Return no match, not an error, when there's one candle too few"""
    detect, rows, breakout = pattern

    result = detect(candles_from(rows).iloc[1:breakout + 1])

    assert not result["match"].any()

@pytest.mark.parametrize("window", ["pole_window", "flag_window"])
def test_bull_flag_names_the_bad_window(window):
    """Name the invalid window in the error message"""
    with pytest.raises(ValueError, match=f"Invalid {window} 0"):
        bull_flag(candles_from(BULL_FLAG_ROWS), **{window: 0})

@pytest.mark.parametrize("window", ["window", "min_touches"])
def test_flat_top_names_the_bad_window(window):
    """Name the invalid window or touch count in the error message"""
    with pytest.raises(ValueError, match=f"Invalid {window} 0"):
        flat_top(candles_from(FLAT_TOP_ROWS), **{window: 0})

@pytest.mark.parametrize("setting, value", [("min_pole_gain", 8), ("min_pole_gain", 0), ("max_pullback", 50),
                                            ("max_pullback", float("nan")), ("volume_multiplier", 0),
                                            ("volume_multiplier", "1.5")])
def test_bull_flag_names_the_bad_number(setting, value):
    """Reject a percent typed as a whole number, a missing number or a text, and name it"""
    with pytest.raises(ValueError, match=f"Invalid {setting}"):
        bull_flag(candles_from(BULL_FLAG_ROWS), **{setting: value})

@pytest.mark.parametrize("setting, value", [("tolerance", 5), ("tolerance", True), ("volume_multiplier", -1)])
def test_flat_top_names_the_bad_number(setting, value):
    """Reject a number that would switch one of the flat top's rules off, and name it"""
    with pytest.raises(ValueError, match=f"Invalid {setting}"):
        flat_top(candles_from(FLAT_TOP_ROWS), **{setting: value})

def test_flat_top_rejects_more_touches_than_candles():
    """Reject min_touches above window, which could never match"""
    with pytest.raises(ValueError, match="min_touches 5 is more than the window 4"):
        flat_top(candles_from(FLAT_TOP_ROWS), min_touches=5)
