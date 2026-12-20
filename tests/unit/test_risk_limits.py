"""
test_risk_limits.py
Unit tests for the risk limits in effect, as saved each day
"""

#Standard Library
import json

#Local Imports
from config import constants
from risk import limits_in_effect

def test_limits_hold_every_hard_limit():
    """Hold each hard limit as constants.py sets it"""
    saved = limits_in_effect("PAPER")

    assert {key: saved[key] for key in ("max_leverage", "max_open_positions", "max_positions_per_ticker",
                                        "max_ticker_fraction", "max_order_fraction", "daily_halt_limits",
                                        "kill_switch_fraction", "shadow_budget")} == {
        "max_leverage": constants.MAX_LEVERAGE, "max_open_positions": constants.MAX_OPEN_POSITIONS,
        "max_positions_per_ticker": constants.MAX_POSITIONS_PER_TICKER,
        "max_ticker_fraction": constants.MAX_TICKER_FRACTION, "max_order_fraction": constants.MAX_ORDER_FRACTION,
        "daily_halt_limits": constants.DAILY_HALT_LIMITS, "kill_switch_fraction": constants.KILL_SWITCH_FRACTION,
        "shadow_budget": constants.SHADOW_BUDGET}

def test_limits_keys_are_the_ones_power_bi_reads():
    """Hold exactly the documented keys, so a renamed limit breaks a test before it breaks a report"""
    assert set(limits_in_effect("PAPER")) == {
        "max_leverage", "max_open_positions", "max_positions_per_ticker", "max_ticker_fraction", "max_order_fraction",
        "daily_halt_limits", "kill_switch_fraction", "risk_equity_cap", "shadow_budget", "risk_parameters"}

def test_limits_hold_every_tunable_parameter_with_its_bounds():
    """Hold each risk parameter's provider, value, bounds and daily change"""
    assert limits_in_effect("PAPER")["risk_parameters"] == constants.RISK_PARAMETERS

def test_equity_cap_is_the_trading_mode_s():
    """Save only the equity cap of the mode the bot trades in"""
    assert (limits_in_effect("PAPER")["risk_equity_cap"], limits_in_effect("LIVE")["risk_equity_cap"]) == (
        constants.RISK_EQUITY_CAP["PAPER"], constants.RISK_EQUITY_CAP["LIVE"])

def test_limits_are_json():
    """Turn into JSON and back unchanged, so OPENJSON can read the saved row"""
    saved = limits_in_effect("LIVE")

    assert json.loads(json.dumps(saved)) == saved

def test_limits_are_a_copy():
    """Never hand out constants.py's own dicts, so a caller can't change a limit in effect"""
    saved = limits_in_effect("PAPER")

    assert saved["risk_parameters"] is not constants.RISK_PARAMETERS
    assert saved["risk_parameters"]["drawdown_limit"] is not constants.RISK_PARAMETERS["drawdown_limit"]
    assert saved["daily_halt_limits"]["day"] is not constants.DAILY_HALT_LIMITS["day"]
