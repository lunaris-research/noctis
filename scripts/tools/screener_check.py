"""
screener_check.py
Manual check of watchlist/screener.py: runs one screen now, so results can be checked outside the bot's runs at the
open and +15 minutes. The FMP key comes from the dev keyring.

Run from the repo root with the venv active:
    python scripts/tools/screener_check.py
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from app import load_environment
from config.constants import DEFAULT_FILTERS, SCREENER_FLOAT_WORKERS, SCREENER_MAX_SECONDS
from watchlist import screen


def run_screener_check():
    print(f"Running screener with filters: {DEFAULT_FILTERS}")
    screened = screen(DEFAULT_FILTERS, SCREENER_MAX_SECONDS, SCREENER_FLOAT_WORKERS)
    print(f"Found {len(screened.hits)} tickers: {list(screened.hits)}; skipped: {screened.skipped or 'none'}")
    return 0 if screened.hits else 1


if __name__ == "__main__":
    load_environment("dev")
    sys.exit(run_screener_check())
