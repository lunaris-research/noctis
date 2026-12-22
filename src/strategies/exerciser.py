"""
exerciser.py
Exerciser: the dev test strategy that forces each order path on a fixed list of small, mid and large caps
"""

#Standard Library
from datetime import date, time

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK, to_minutes
from strategies.base import Strategy
from strategies.signals import Signal

SCENARIOS = ("bracket", "signal_sell", "end_of_day", "rebuy", "stacked", "late_buy")

class Exerciser(Strategy):
    """Run one scenario per ticker per day, rotated by date, deciding only from the candle's close time"""
    NAME = "exerciser"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 1
    VERSION = "1.0.0"
    ENVIRONMENTS = ("dev", "test")

    TIERS = {"small": ("SNDL", "CLOV", "KSS"), "mid": ("AAL", "GAP", "LUMN"), "large": ("F", "BAC", "PFE")}
    TICKERS = TIERS["small"] + TIERS["mid"] + TIERS["large"]
    BRACKET_PERCENT = {"small": 0.03, "mid": 0.02, "large": 0.01}
    WIDE_PERCENT = 0.08

    BRACKET_BUY = time(10, 0)
    SIGNAL_SELL_BUY, SIGNAL_SELL_SELL = time(10, 30), time(11, 30)
    END_OF_DAY_BUY = time(11, 0)
    REBUY_WINDOW = (time(10, 0), time(13, 0))
    STACKED_BUYS = (time(12, 0), time(12, 15), time(12, 30))
    LATE_BUY = time(15, 30)

    def scenario_for(self, ticker: str, day: date) -> str:
        """Return the ticker's scenario on this day: each day covers every scenario, each ticker cycles through them

        Parameters:
            ticker (str): One of TICKERS
            day (date): The New York trading day

        Returns:
            One of SCENARIOS
        """
        return SCENARIOS[(day.toordinal() + self.TICKERS.index(ticker)) % len(SCENARIOS)]

    def generate_signal(self, ticker: str, candles: pd.DataFrame, position: int) -> Signal | None:
        """Buy or sell when the last candle's close time is the one the ticker's scenario acts on today

        Parameters:
            ticker (str): The stock symbol; a ticker off TICKERS is never traded
            candles (pd.DataFrame): Closed candles, oldest first
            position (int): Shares currently held by this strategy (0 = none)

        Returns:
            A Signal, or None when there is nothing to do
        """
        if ticker not in self.TICKERS:
            return None
        closed = (candles["timestamp"].iloc[-1] + pd.Timedelta(minutes=to_minutes(self.TIME_FRAME))).tz_convert(NEW_YORK)
        scenario, at = self.scenario_for(ticker, closed.date()), closed.time()
        start, end = self.REBUY_WINDOW
        buys = {"bracket": position == 0 and at == self.BRACKET_BUY,
                "signal_sell": position == 0 and at == self.SIGNAL_SELL_BUY,
                "end_of_day": position == 0 and at == self.END_OF_DAY_BUY,
                "rebuy": position == 0 and start <= at <= end,
                "stacked": at in self.STACKED_BUYS,
                "late_buy": position == 0 and at == self.LATE_BUY}
        close = float(candles["close"].iloc[-1])
        if scenario == "signal_sell" and position > 0 and at >= self.SIGNAL_SELL_SELL:
            return self.make_signal(ticker=ticker, side="sell", reason=f"{scenario} {self._tier(ticker)}_cap",
                                    entry_price=close, features={"close": close})
        if not buys[scenario]:
            return None
        return self._buy(ticker, scenario, close)

    def _tier(self, ticker: str) -> str:
        """Return the ticker's size: small, mid or large"""
        return next(tier for tier, tickers in self.TIERS.items() if ticker in tickers)

    def _buy(self, ticker: str, scenario: str, close: float) -> Signal:
        """Return the scenario's buy: a close bracket for bracket and rebuy, a wide one for the rest"""
        tier = self._tier(ticker)
        percent = self.BRACKET_PERCENT[tier] if scenario in ("bracket", "rebuy") else self.WIDE_PERCENT
        features = {"close": close, "scenario": SCENARIOS.index(scenario), "size": list(self.TIERS).index(tier),
                    "bracket_percent": percent}
        return self.make_signal(ticker=ticker, side="buy", reason=f"{scenario} {tier}_cap", entry_price=close,
                                features=features, stop_price=close * (1 - percent),
                                target_price=close * (1 + percent))
