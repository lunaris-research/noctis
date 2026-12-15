"""
iex_freshness_check.py
Measure how old the latest IEX trade is for today's gainers, to set max_price_age_seconds

Run from the repo root with the venv active:
    python scripts/tools/iex_freshness_check.py             # market hours: ~10 minutes, read-only
    python scripts/tools/iex_freshness_check.py --dry-run   # any time: one round

The report goes to scripts/reports/iex_freshness_<time>.json.
"""

#Standard Library
import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Third Party Libraries
from alpaca.data.historical.screener import ScreenerClient
from alpaca.data.requests import MarketMoversRequest

#Local Imports
from paper_helpers import connect_paper
import credentials
from config.constants import DEFAULT_FILTERS, MARKET_DATA_PROFILES
from data.market_calendar import get_calendar
from data.prices import PriceUnavailable, get_latest_trades
from order_review import build_order_facts
from storage.connections import get_connection

OUTPUT_DIR = REPO_DIR / "scripts" / "reports"
CANDIDATE_AGES = (30, 60, 90, 120, 180, 300)
TYPICAL_LIMIT = 0.01
"""The price_moved limit of a buy with a 2% stop (half the way to it)"""

def gainers(top=40) -> list:
    """Return today's top gainers priced like the screen, at most 20"""
    client = ScreenerClient(credentials.require("ALPACA_API_KEY_PAPER"), credentials.require("ALPACA_SECRET_KEY_PAPER"))
    movers = client.get_market_movers(MarketMoversRequest(top=top)).gainers
    priced = [m.symbol for m in movers if DEFAULT_FILTERS["price_min"] <= m.price <= DEFAULT_FILTERS["price_max"]]
    return (priced or [m.symbol for m in movers])[:20]

def sample(data_client, tickers: list) -> dict:
    """Return one round: each ticker's IEX trade age and price, and its 15-minute-delayed SIP price"""
    now = datetime.now(timezone.utc)
    iex = get_latest_trades(data_client, tickers, "iex")
    try:
        delayed = get_latest_trades(data_client, tickers, "delayed_sip")
    except PriceUnavailable:
        delayed = {}
    return {"at": now.isoformat(), "tickers": {
        ticker: {"iex_age": (now - iex[ticker].at).total_seconds() if ticker in iex else None,
                 "iex_price": float(iex[ticker].price) if ticker in iex else None,
                 "delayed_price": float(delayed[ticker].price) if ticker in delayed else None}
        for ticker in tickers}}

def report(rounds: list, tickers: list) -> list:
    """Return the summary lines: per ticker, then how many buys would pass at each candidate N"""
    lines = [f"{'ticker':8} {'samples':>7} {'no trade':>8} {'median age':>10} {'max age':>8} {'|move| vs 15 min':>16}"]
    all_ages, moves, fresh_moves = [], [], []
    max_age = MARKET_DATA_PROFILES["delayed"]["max_price_age_seconds"]
    for ticker in tickers:
        rows = [r["tickers"][ticker] for r in rounds]
        ages = [row["iex_age"] for row in rows if row["iex_age"] is not None]
        ticker_moves = [abs(row["iex_price"] / row["delayed_price"] - 1) for row in rows
                        if row["iex_price"] and row["delayed_price"]]
        all_ages += [row["iex_age"] for row in rows]
        moves += ticker_moves
        fresh_moves += [abs(row["iex_price"] / row["delayed_price"] - 1) for row in rows
                        if row["iex_price"] and row["delayed_price"] and row["iex_age"] is not None
                        and row["iex_age"] <= max_age]
        median_move = f"{statistics.median(ticker_moves):.1%}" if ticker_moves else "-"
        lines.append(f"{ticker:8} {len(rows):>7} {len(rows) - len(ages):>8} "
                     f"{(f'{statistics.median(ages):.0f} s' if ages else '-'):>10} "
                     f"{(f'{max(ages):.0f} s' if ages else '-'):>8} {median_move:>16}")
    lines += ["", "Share of buys that would pass the freshness check (every ticker x round):"]
    for limit in CANDIDATE_AGES:
        fresh = sum(1 for age in all_ages if age is not None and age <= limit)
        lines.append(f"  N = {limit:>3} s: {fresh / len(all_ages):.0%}")
    if fresh_moves:
        moved = sum(1 for move in fresh_moves if move > TYPICAL_LIMIT)
        placed = len(fresh_moves) - moved
        lines += ["", f"price_moved preview (2% stop, 1% limit, IEX now vs SIP 15 min ago, fresh at N = {max_age} s): "
                      f"{moved / len(fresh_moves):.0%} of {len(fresh_moves)} fresh samples would be skipped",
                  f"Both checks at N = {max_age} s: {placed / len(all_ages):.0%} of {len(all_ages)} buys would be placed"]
    else:
        lines += ["", "price_moved preview: no delayed SIP prices (feed refused or no trades)"]
    return lines

def facts_lines(trading_client, data_client, tickers: list) -> list:
    """Build one real OrderFacts and return what it holds"""
    now = datetime.now(timezone.utc)
    today = now.date()
    calendar = get_calendar(trading_client, today - timedelta(days=7), today + timedelta(days=7))
    conn = get_connection()
    try:
        facts = build_order_facts(conn, data_client, now, calendar, tickers, MARKET_DATA_PROFILES["delayed"])
    finally:
        conn.close()
    session = f"{facts.session_open:%H:%M}-{facts.session_close:%H:%M} UTC" if facts.session_open else "closed today"
    return ["", "One real OrderFacts (delayed profile):",
            f"  session {session}, market open: {facts.market_open()}, minutes to close: {facts.minutes_to_close()}",
            f"  open orders: {len(facts.open_orders)}, inactive tickers: {len(facts.inactive_tickers)}, "
            f"prices: {len(facts.latest_trades)} of {len(tickers)} (available: {facts.prices_available})"]

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--every", type=int, default=30, help="seconds between rounds")
    parser.add_argument("--tickers", help="comma-separated tickers instead of today's gainers")
    parser.add_argument("--dry-run", action="store_true", help="one round, market open or not")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    if not args.dry_run and not trading_client.get_clock().is_open:
        sys.exit("The market is closed. Run this in market hours, or use --dry-run.")
    tickers = args.tickers.split(",") if args.tickers else gainers()
    rounds_wanted = 1 if args.dry_run else args.rounds
    print(f"Sampling {len(tickers)} tickers, {rounds_wanted} rounds {args.every} s apart: {', '.join(tickers)}")

    rounds = []
    for number in range(rounds_wanted):
        if number:
            time.sleep(args.every)
        rounds.append(sample(data_client, tickers))
        print(f"  round {number + 1}/{rounds_wanted} done")

    lines = report(rounds, tickers)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_DIR / f"iex_freshness_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps({"tickers": tickers, "rounds": rounds, "summary": lines}, indent=2), encoding="utf-8")
    facts_failed = False
    try:
        lines += facts_lines(trading_client, data_client, tickers)
    except Exception as error:
        facts_failed = True
        lines += ["", f"OrderFacts failed: {type(error).__name__}: {error}"]
    print("\n" + "\n".join(lines))
    print(f"\nSaved {path.relative_to(REPO_DIR)}. Nothing was written to the database or Alpaca.")
    sys.exit(1 if facts_failed else 0)

if __name__ == "__main__":
    main()
