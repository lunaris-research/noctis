"""
limits.py
The risk limits in effect, saved each day so that day's headroom can be worked out later
"""

#Standard Library
from copy import deepcopy

#Local Imports
from config.constants import (DAILY_HALT_LIMITS, KILL_SWITCH_FRACTION, MAX_LEVERAGE, MAX_OPEN_POSITIONS,
                              MAX_ORDER_FRACTION, MAX_POSITIONS_PER_TICKER, MAX_TICKER_FRACTION, RISK_EQUITY_CAP,
                              RISK_PARAMETERS, SHADOW_BUDGET)

def limits_in_effect(trading_mode: str) -> dict:
    """Return the hard limits and each tunable risk parameter with its bounds, as a copy that turns into JSON

    Parameters:
        trading_mode (str): "PAPER" or "LIVE", picks RISK_EQUITY_CAP

    Returns:
        {"max_leverage", "max_open_positions", "max_positions_per_ticker", "max_ticker_fraction", "max_order_fraction",
        "daily_halt_limits", "kill_switch_fraction", "risk_equity_cap", "shadow_budget", "risk_parameters"}
    """
    return deepcopy({"max_leverage": MAX_LEVERAGE, "max_open_positions": MAX_OPEN_POSITIONS,
                     "max_positions_per_ticker": MAX_POSITIONS_PER_TICKER, "max_ticker_fraction": MAX_TICKER_FRACTION,
                     "max_order_fraction": MAX_ORDER_FRACTION, "daily_halt_limits": DAILY_HALT_LIMITS,
                     "kill_switch_fraction": KILL_SWITCH_FRACTION, "risk_equity_cap": RISK_EQUITY_CAP[trading_mode],
                     "shadow_budget": SHADOW_BUDGET, "risk_parameters": RISK_PARAMETERS})
