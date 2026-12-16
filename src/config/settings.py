"""
settings.py
Settings shared across modules: the trading modes, the version format, the settings-file values to mask, and the market
data profile check
"""

#Standard Library
import re

class SettingsError(Exception):
    """Raised when a setting has a value the code can't use"""

MASK_ENV_VARS = ["DB_USER"]

ALLOWED_TRADING_MODES = ["paper", "live"]

VERSION_FORMAT = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
"""Three parts, like 1.0.0"""

def get_market_data_profile(plan, profiles) -> dict:
    """Return the profile for the chosen market data plan, checked at startup

    Parameters:
        plan (str): MARKET_DATA_PLAN from constants.py
        profiles (dict): MARKET_DATA_PROFILES from constants.py

    Returns:
        The profile dict (feed, lag_minutes, min_time_frame_minutes, price_feed, max_price_age_seconds, data_max_calls)

    Raises:
        SettingsError if plan isn't a key in profiles
    """
    if plan not in profiles:
        raise SettingsError(f"Received {plan!r} instead of one of: {list(profiles)}")
    return profiles[plan]
