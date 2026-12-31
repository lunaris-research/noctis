"""
check_rate_limiter.py
Manual check for the Alpaca rate limiter, after every alpaca-py upgrade. Makes two read-only Alpaca calls (one
trading API, one market data API) through the rate-limited clients, then prints the new lines from api.log so
you can confirm each shows a real `remaining=` value.

Run from the repo root with the venv active (paper keys from the dev keyring):
    python scripts/tools/check_rate_limiter.py
"""

import re
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

import credentials
from app import IdentityError, check_app_settings, configured, load_environment
from alpaca_client import create_alpaca_trading_client, create_alpaca_shd_client
from config.constants import MARKET_DATA_PLAN, MARKET_DATA_PROFILES
from config.settings import get_market_data_profile
from data import get_latest_trades
from logger import PROCESS_LOG_DIR

API_LOG = PROCESS_LOG_DIR / "api.log"


def main():
    try:
        load_environment("dev")
        api_key = credentials.require("ALPACA_API_KEY_PAPER")
        secret_key = credentials.require("ALPACA_SECRET_KEY_PAPER")
    except (IdentityError, credentials.MissingSecret) as error:
        sys.exit(f"Setup problem: {error}")
    settings, _ = check_app_settings(configured(), environment="dev")
    trading_client = create_alpaca_trading_client(api_key=api_key, secret_key=secret_key, paper=True,
                                                  max_calls=settings.trading_max_calls("bot", "paper"))
    stock_data_client = create_alpaca_shd_client(api_key=api_key, secret_key=secret_key,
                                                 max_calls=settings.data_max_calls)

    lines_before = len(API_LOG.read_text().splitlines()) if API_LOG.exists() else 0

    account = trading_client.get_account()
    print(f"Trading API ok: buying power ${account.buying_power}")
    feed = get_market_data_profile(MARKET_DATA_PLAN, MARKET_DATA_PROFILES)["price_feed"]
    trades = get_latest_trades(stock_data_client, ["AAPL"], feed)
    print(f"Data API ok: AAPL {trades['AAPL'].price if 'AAPL' in trades else f'has no latest {feed} trade'}")

    new_lines = API_LOG.read_text().splitlines()[lines_before:]
    print(f"\nNew lines in {API_LOG.relative_to(REPO_DIR)}:")
    for line in new_lines:
        print(f"  {line}")
    if len([line for line in new_lines if re.search(r"remaining=\d", line)]) < 2:
        sys.exit("The two calls didn't both log a remaining count: the rate limiter can't read Alpaca's answers")


if __name__ == "__main__":
    main()
