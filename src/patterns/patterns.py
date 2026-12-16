"""
patterns.py
Candlestick patterns: candles in, one row per candle out, saying where a pattern confirmed and at which prices
"""

#Third Party Libraries
import pandas as pd

#Local Imports
from indicators.indicators import calculate_average_volume, check_number, check_window

def _result(match: pd.Series, levels: dict) -> pd.DataFrame:
    """Return match and the levels as one DataFrame, the levels NaN where there's no match"""
    return pd.DataFrame({"match": match} | {name: level.where(match) for name, level in levels.items()})

def detect_bull_flag(candles: pd.DataFrame, pole_window: int, flag_window: int, min_pole_gain: float,
                     max_pullback: float, volume_multiplier: float) -> pd.DataFrame:
    """Return the candles that broke out of a bull flag: a strong rise (the pole), then a shallow pullback (the flag)

    A candle matches when it closes above the flag's high on enough volume. The flag must stay at or under the
    pole's high. Too few candles means no match.

    Parameters:
        candles (pd.DataFrame): Closed candles, oldest first, with high, low, close and volume columns
        pole_window (int): Number of candles in the pole
        flag_window (int): Number of candles in the flag, between the pole and the breakout
        min_pole_gain (float): Smallest rise from the pole's first close to its last, 0.08 is 8%
        max_pullback (float): Largest share of the pole's height the flag may give back, 0.5 is half
        volume_multiplier (float): Smallest breakout volume, as a multiple of the flag's average

    Returns:
        A DataFrame on the candles' index: match (bool), and pole_gain, flag_high, flag_low and volume_ratio,
        NaN where there's no match

    Raises:
        ValueError if a window isn't a whole number of 1 or more, min_pole_gain or max_pullback isn't between 0
        and 1, or volume_multiplier isn't above 0
    """
    check_window(window=pole_window, name="pole_window")
    check_window(window=flag_window, name="flag_window")
    check_number(min_pole_gain, name="min_pole_gain", above=0, below=1)
    check_number(max_pullback, name="max_pullback", above=0, below=1)
    check_number(volume_multiplier, name="volume_multiplier", above=0)

    pole_start = candles["close"].shift(pole_window + flag_window)
    pole_end = candles["close"].shift(flag_window + 1)
    pole_high = candles["high"].rolling(pole_window).max().shift(flag_window + 1)
    pole_low = candles["low"].rolling(pole_window).min().shift(flag_window + 1)
    flag_high = candles["high"].rolling(flag_window).max().shift(1)
    flag_low = candles["low"].rolling(flag_window).min().shift(1)
    flag_volume = calculate_average_volume(candles, window=flag_window).shift(1)

    pole_gain = (pole_end - pole_start) / pole_start
    pullback = (pole_high - flag_low) / (pole_high - pole_low)
    volume_ratio = candles["volume"] / flag_volume
    match = ((pole_gain >= min_pole_gain)
             & (flag_high <= pole_high)
             & (pullback <= max_pullback)
             & (candles["close"] > flag_high)
             & (flag_volume > 0)
             & (volume_ratio >= volume_multiplier))
    return _result(match, {"pole_gain": pole_gain, "flag_high": flag_high, "flag_low": flag_low,
                           "volume_ratio": volume_ratio})

def detect_flat_top(candles: pd.DataFrame, window: int, tolerance: float, min_touches: int,
                    volume_multiplier: float) -> pd.DataFrame:
    """Return the candles that broke out of a flat top: a price ceiling reached several times (the resistance)

    A candle matches when it closes above the resistance on enough volume. Too few candles means no match.

    Parameters:
        candles (pd.DataFrame): Closed candles, oldest first, with high, low, close and volume columns
        window (int): Number of candles before the breakout that form the top
        tolerance (float): How far below the resistance a high still counts as a touch, 0.005 is 0.5%
        min_touches (int): Smallest number of candles that touched the resistance, the highest one included
        volume_multiplier (float): Smallest breakout volume, as a multiple of the window's average

    Returns:
        A DataFrame on the candles' index: match (bool), and resistance, touches, window_low and volume_ratio,
        NaN where there's no match

    Raises:
        ValueError if window or min_touches isn't a whole number of 1 or more, min_touches is more than window,
        tolerance isn't between 0 and 1, or volume_multiplier isn't above 0
    """
    check_window(window=window, name="window")
    check_window(window=min_touches, name="min_touches")
    if min_touches > window:
        raise ValueError(f"The min_touches {min_touches} is more than the window {window}. Expected at most {window}")
    check_number(tolerance, name="tolerance", above=0, below=1)
    check_number(volume_multiplier, name="volume_multiplier", above=0)

    resistance = candles["high"].rolling(window).max().shift(1)
    window_low = candles["low"].rolling(window).min().shift(1)
    window_volume = calculate_average_volume(candles, window=window).shift(1)
    touch_price = resistance * (1 - tolerance)
    touches = sum((candles["high"].shift(back) >= touch_price).astype(int) for back in range(1, window + 1))

    volume_ratio = candles["volume"] / window_volume
    match = ((touches >= min_touches)
             & (candles["close"] > resistance)
             & window_low.notna()
             & (window_volume > 0)
             & (volume_ratio >= volume_multiplier))
    return _result(match, {"resistance": resistance, "touches": touches, "window_low": window_low,
                           "volume_ratio": volume_ratio})
