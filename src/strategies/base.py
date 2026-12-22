"""
base.py
Define the Strategy base class every strategy inherits from
"""

#Standard Library
from abc import ABC, abstractmethod
from datetime import time
import math
import re

#Third Party Libraries
import pandas as pd

#Local Imports
from strategies.signals import VERSION_LENGTH, Signal
from data import NEW_YORK, TIME_FRAMES, is_allowed, kind, to_minutes
from config.constants import (ENABLED_ASSET_CLASSES, ENABLED_HOLDING_TYPES, ENVIRONMENT_FILES, MARKET_OPEN_TIME,
                              MARKET_CLOSE_TIME, SEED_TOLERANCE)
from config.settings import VERSION_FORMAT
from indicators.indicators import candles_needed

REQUIRED_SETTINGS = ["NAME", "TIME_FRAME", "DEFAULT_HOLDING_TYPE", "LOOKBACK_WINDOW", "VERSION"]
NAME_LENGTH = 50
"""The size of strategies.strategy"""
NAME_FORMAT = re.compile(rf"[a-z0-9_]{{1,{NAME_LENGTH}}}")
"""The database sees RSI_TEST, rsi_test and "rsi_test " as one name, so only one spelling is allowed"""
TICKER_FORMAT = re.compile(r"[A-Z][A-Z.]{0,9}")
"""The size of tickers.ticker"""
market_open = time.fromisoformat(MARKET_OPEN_TIME)
market_close = time.fromisoformat(MARKET_CLOSE_TIME)

def _is_number(value) -> bool:
    """Return True for a finite int or float that isn't a bool"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

class Strategy(ABC):
    """Parent of every strategy"""
    NAME = None
    TIME_FRAME = None
    DEFAULT_HOLDING_TYPE = None
    ASSET_CLASS = "stock"
    TRADING_WINDOW = None
    INDICATORS = ()
    TICKERS = ()
    ENVIRONMENTS = None
    STOP_PERCENT_FROM_ENTRY = 0.02
    TARGET_PERCENT_FROM_ENTRY = 0.04
    LOOKBACK_WINDOW = None
    VERSION = None

    @abstractmethod
    def generate_signal(self, ticker: str, candles: pd.DataFrame, position: int) -> Signal | None:
        """Decide whether to buy or sell a ticker from its latest closed candles

        Parameters:
            ticker (str): The stock symbol
            candles (pd.DataFrame): Closed candles, oldest first; work on a copy
            position (int): Shares currently held by this strategy (0 = none)

        Returns:
            A Signal, or None when there is nothing to do
        """
        ...

    def check_settings(self, profile: dict):
        """Check that this strategy's settings are complete and can work together

        Missing settings are reported first, on their own; every other problem is reported together in one error.

        Parameters:
            profile (dict): The market data profile from get_market_data_profile

        Raises:
            ValueError naming every required setting that is still None,
            or ValueError listing every invalid setting
        """
        missing = []
        problems = []
        largest_need = 0
        largest_indicator = None
        
        for setting in REQUIRED_SETTINGS:
            if getattr(self, setting) is None:
                missing.append(setting)
        if missing:
            raise ValueError(f"{type(self).__name__} is missing required settings: {', '.join(missing)}")

        if not isinstance(self.NAME, str) or NAME_FORMAT.fullmatch(self.NAME) is None:
            problems.append(f"NAME {self.NAME!r} is invalid. Expected 1 to {NAME_LENGTH} lowercase letters, digits and _")
        if (not isinstance(self.VERSION, str)
                or len(self.VERSION) > VERSION_LENGTH
                or VERSION_FORMAT.fullmatch(self.VERSION) is None):
            problems.append(f"VERSION {self.VERSION!r} is invalid. Expected three parts like '1.0.0', "
                            f"{VERSION_LENGTH} characters at most")
        if (not isinstance(self.TICKERS, tuple) or len(set(self.TICKERS)) != len(self.TICKERS)
                or not all(isinstance(ticker, str) and TICKER_FORMAT.fullmatch(ticker) for ticker in self.TICKERS)):
            problems.append(f"TICKERS {self.TICKERS!r} is invalid. Expected a tuple of different upper-case symbols "
                            "of at most 10 characters")
        if self.ENVIRONMENTS is not None and (
                not isinstance(self.ENVIRONMENTS, tuple) or not self.ENVIRONMENTS
                or len(set(self.ENVIRONMENTS)) != len(self.ENVIRONMENTS)
                or not all(environment in ENVIRONMENT_FILES for environment in self.ENVIRONMENTS)):
            problems.append(f"ENVIRONMENTS {self.ENVIRONMENTS!r} is invalid. Expected None (every environment) or a "
                            f"tuple of different environments from {list(ENVIRONMENT_FILES)}")
        if not _is_number(self.STOP_PERCENT_FROM_ENTRY) or not 0 < self.STOP_PERCENT_FROM_ENTRY < 1:
            problems.append(f"STOP_PERCENT_FROM_ENTRY {self.STOP_PERCENT_FROM_ENTRY!r} is invalid. "
                            "Expected a number above 0 and below 1 (0.02 is 2%)")
        if not _is_number(self.TARGET_PERCENT_FROM_ENTRY) or self.TARGET_PERCENT_FROM_ENTRY <= 0:
            problems.append(f"TARGET_PERCENT_FROM_ENTRY {self.TARGET_PERCENT_FROM_ENTRY!r} is invalid. "
                            "Expected a number above 0 (0.04 is 4%)")

        for indicator in self.INDICATORS:
            if not isinstance(indicator, tuple):
                problems.append(f"INDICATORS entry {indicator!r} is invalid. Expected a tuple like ('rsi', 14)")
                continue
            try:
                need = candles_needed(indicator, SEED_TOLERANCE)
            except ValueError as error:
                problems.append(f"INDICATORS entry {indicator!r} is invalid: {error}")
                continue
            if need > largest_need:
                largest_need = need
                largest_indicator = indicator
        if (not isinstance(self.LOOKBACK_WINDOW, int)
                or isinstance(self.LOOKBACK_WINDOW, bool)
                or self.LOOKBACK_WINDOW < 1):
            problems.append(f"LOOKBACK_WINDOW {self.LOOKBACK_WINDOW!r} is invalid. Expected a whole number of 1 or more")
        elif self.LOOKBACK_WINDOW < largest_need:
            problems.append(f"LOOKBACK_WINDOW {self.LOOKBACK_WINDOW!r} is too short. "
                            f"{largest_indicator!r} needs {largest_need} candles at SEED_TOLERANCE {SEED_TOLERANCE}")

        if self.TRADING_WINDOW is not None:
            if (
                not isinstance(self.TRADING_WINDOW, tuple)
                or len(self.TRADING_WINDOW) != 2
                or not all([isinstance(t, time) for t in (self.TRADING_WINDOW)])
            ):
                problems.append(f"Invalid TRADING_WINDOW {self.TRADING_WINDOW!r}. Expected a tuple of time objects with length of 2")
            else:
                start, end = self.TRADING_WINDOW
                window = f"{start:%H:%M}-{end:%H:%M}"
                if self.TIME_FRAME in TIME_FRAMES and kind(self.TIME_FRAME) == "session":
                    problems.append(f"A window cannot apply to invalid kind {kind(self.TIME_FRAME)}")
                if start >= end:
                    problems.append(f"Invalid TRADING_WINDOW {window}. start_time {start:%H:%M} cannot be at or after end_time {end:%H:%M}")
                if start < market_open or end > market_close:
                    problems.append(f"Invalid TRADING_WINDOW {window}. Expected window between {market_open:%H:%M}-{market_close:%H:%M}")
        
        if self.TIME_FRAME not in TIME_FRAMES:
            problems.append(f"TIME_FRAME {self.TIME_FRAME!r} is unknown. Expected one of {list(TIME_FRAMES)}")
        elif not is_allowed(self.TIME_FRAME, profile):
            problems.append(f"TIME_FRAME {self.TIME_FRAME!r} is shorter than the market data plan's minimum of {profile['min_time_frame_minutes']!r} minutes")
        if self.DEFAULT_HOLDING_TYPE not in ENABLED_HOLDING_TYPES:
            problems.append(f"DEFAULT_HOLDING_TYPE {self.DEFAULT_HOLDING_TYPE!r} isn't enabled. Expected one of {ENABLED_HOLDING_TYPES}")
        if self.ASSET_CLASS not in ENABLED_ASSET_CLASSES:
            problems.append(f"ASSET_CLASS {self.ASSET_CLASS!r} isn't enabled. Expected one of {ENABLED_ASSET_CLASSES}")
        if problems:
            raise ValueError(f"{type(self).__name__} has invalid settings: " + "; ".join(problems))

    def in_trading_window(self, candles: pd.DataFrame) -> bool:
        """Check whether the last candle closed inside TRADING_WINDOW

        Parameters:
            candles (pd.DataFrame): Closed candles, oldest first, timestamps in UTC

        Returns:
            True if TRADING_WINDOW is None or the last candle closed inside it
        """
        if self.TRADING_WINDOW is None:
            return True
        start, end = self.TRADING_WINDOW
        closed_at = candles["timestamp"].iloc[-1] + pd.Timedelta(minutes=to_minutes(self.TIME_FRAME))
        return start <= closed_at.tz_convert(NEW_YORK).time() <= end

    def make_signal(self, ticker: str, side: str, reason: str, entry_price: float, features: dict,
                    stop_price: float | None = None, target_price: float | None = None) -> Signal:
        """Build a Signal from this strategy's settings

        A buy given no stop or target gets it from STOP_PERCENT_FROM_ENTRY or TARGET_PERCENT_FROM_ENTRY.
        Sells close a position, so they get neither, even when given.

        Parameters:
            ticker (str): The stock symbol
            side (str): "buy" or "sell"
            reason (str): Why the strategy fired
            entry_price (float | None): The price the signal is based on; a sell needs none
            features (dict): Inputs known at decision time
            stop_price (float | None): A buy's stop, e.g. a pattern's low; None uses the percent setting
            target_price (float | None): A buy's target; None uses the percent setting

        Returns:
            A Signal

        Raises:
            ValueError if side isn't "buy" or "sell", or a buy's entry isn't between its stop and its target
        """
        if side == "buy":
            if stop_price is None:
                stop_price = entry_price * (1 - self.STOP_PERCENT_FROM_ENTRY)
            if target_price is None:
                target_price = entry_price * (1 + self.TARGET_PERCENT_FROM_ENTRY)
        elif side == "sell":
            stop_price = None
            target_price = None
        else:
            raise ValueError(f"Unknown side {side!r}. Expected 'buy' or 'sell'")
        signal = Signal(side=side, time_frame=self.TIME_FRAME, holding_type=self.DEFAULT_HOLDING_TYPE,
                        entry_price=entry_price, stop_price=stop_price, target_price=target_price, reason=reason,
                        strategy_version=self.VERSION, ticker=ticker, features=features)
        if side == "buy" and not stop_price < entry_price < target_price:
            raise ValueError(f"{ticker} buy has stop {stop_price}, entry {entry_price} and target {target_price}. "
                             "Expected stop < entry < target")
        return signal
