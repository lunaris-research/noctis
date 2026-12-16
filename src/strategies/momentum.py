"""
momentum.py
Momentum: buy a rising stock as it breaks out of a bull flag or a flat top, sell on the first red candle
"""

#Standard Library
import math

#Third Party Libraries
import pandas as pd

#Local Imports
from indicators.indicators import calculate_ema, check_number
from patterns import detect_bull_flag, detect_flat_top
from strategies.base import Strategy
from strategies.signals import Signal

NO_CANDLES = pd.DataFrame(columns=["high", "low", "close", "volume"], dtype=float)

class Momentum(Strategy):
    """Buy a breakout above the EMA with the stop under the pattern, at most MAX_STOP_PERCENT below the entry"""
    NAME = "momentum"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    TRADING_WINDOW = None
    EMA_WINDOW = 20
    INDICATORS = [("ema", EMA_WINDOW)]
    LOOKBACK_WINDOW = 48
    VERSION = "1.0.0"

    POLE_WINDOW = 10
    MIN_POLE_GAIN = 0.08
    FLAG_WINDOW = 5
    MAX_PULLBACK = 0.5
    FLAT_TOP_WINDOW = 10
    FLAT_TOP_TOLERANCE = 0.005
    MIN_TOUCHES = 2
    VOLUME_MULTIPLIER = 1.5
    MAX_STOP_PERCENT = 0.10
    REWARD_TO_RISK = 2

    def check_settings(self, profile: dict):
        """Check the base class's settings, then the patterns', the stop's and the target's

        Parameters:
            profile (dict): The market data profile from get_market_data_profile

        Raises:
            ValueError naming the invalid settings
        """
        super().check_settings(profile)
        self._find_patterns(NO_CANDLES)
        check_number(self.MAX_STOP_PERCENT, name="MAX_STOP_PERCENT", above=0, below=1)
        check_number(self.REWARD_TO_RISK, name="REWARD_TO_RISK", above=0)
        need = max(self.POLE_WINDOW + self.FLAG_WINDOW, self.FLAT_TOP_WINDOW) + 1
        if self.LOOKBACK_WINDOW < need:
            raise ValueError(f"LOOKBACK_WINDOW {self.LOOKBACK_WINDOW} is too short. The patterns need {need} candles")

    def generate_signal(self, ticker: str, candles: pd.DataFrame, position: int) -> Signal | None:
        """Sell on a red candle while holding; otherwise buy a breakout above the EMA

        Parameters:
            ticker (str): The stock symbol
            candles (pd.DataFrame): Closed candles, oldest first
            position (int): Shares currently held by this strategy (0 = none)

        Returns:
            A Signal, or None when there is nothing to do

        Raises:
            ValueError if it holds shares and the last candle has no open or close
        """
        if position > 0:
            return self._sell(ticker, candles)
        if not self.in_trading_window(candles):
            return None
        return self._buy(ticker, candles)

    def _sell(self, ticker: str, candles: pd.DataFrame) -> Signal | None:
        """Return a sell when the last candle closed below its open"""
        opened, close = float(candles["open"].iloc[-1]), float(candles["close"].iloc[-1])
        if not math.isfinite(opened) or not math.isfinite(close):
            raise ValueError(f"{ticker}'s last candle has no open or close (open {opened}, close {close}). "
                             "Expected two numbers to tell whether to sell")
        if close >= opened:
            return None
        return self.make_signal(ticker=ticker, side="sell", reason="Red candle", entry_price=close,
                                features={"open": opened, "close": close})

    def _find_patterns(self, candles: pd.DataFrame) -> tuple:
        """Return the bull flag and the flat top found on each candle"""
        bull_flag = detect_bull_flag(candles, pole_window=self.POLE_WINDOW, flag_window=self.FLAG_WINDOW,
                                     min_pole_gain=self.MIN_POLE_GAIN, max_pullback=self.MAX_PULLBACK,
                                     volume_multiplier=self.VOLUME_MULTIPLIER)
        flat_top = detect_flat_top(candles, window=self.FLAT_TOP_WINDOW, tolerance=self.FLAT_TOP_TOLERANCE,
                                   min_touches=self.MIN_TOUCHES, volume_multiplier=self.VOLUME_MULTIPLIER)
        return bull_flag, flat_top

    def _buy(self, ticker: str, candles: pd.DataFrame) -> Signal | None:
        """Return a buy when the last candle rose, closed above the EMA and broke out of a pattern"""
        opened, close = float(candles["open"].iloc[-1]), float(candles["close"].iloc[-1])
        ema = float(calculate_ema(candles, window=self.EMA_WINDOW).iloc[-1])
        if not close > opened or not close > ema:
            return None

        bull_flag, flat_top = (pattern.iloc[-1] for pattern in self._find_patterns(candles))
        if bull_flag["match"]:
            pattern, low, reason = bull_flag, float(bull_flag["flag_low"]), "Bull flag breakout"
        elif flat_top["match"]:
            pattern, low, reason = flat_top, float(flat_top["window_low"]), "Flat top breakout"
        else:
            return None

        stop = max(low, close * (1 - self.MAX_STOP_PERCENT))
        levels = {name: float(level) for name, level in pattern.drop("match").items()}
        features = {"close": close, f"ema_{self.EMA_WINDOW}": ema, "bull_flag": bool(bull_flag["match"]),
                    "flat_top": bool(flat_top["match"]), **levels}
        return self.make_signal(ticker=ticker, side="buy", reason=reason, entry_price=close, features=features,
                                stop_price=stop, target_price=close + self.REWARD_TO_RISK * (close - stop))
