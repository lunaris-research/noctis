"""
paper_cycle_check.py
Paper check for the engine cycle: runs the real cycle on paper with a test-only strategy in shadow, prints PASS / FAIL

Run from the repo root with the venv active, while the market is open (at least 50 minutes before the close):
    python scripts/tools/paper_cycle_check.py [--minutes 50]

Only on the paper account, only with noctis_dev (the dev environment: .env.dev and the noctis-dev keyring).
Registers the strategy "paper_cycle_check" in shadow mode (budget 0) and refuses to run if that row is live, so
nothing is ever bought: every buy is reviewed and saved skipped with "shadow". The strategy buys every watchlist
ticker on each new 15Min candle. Like a restart, the first run skips the candle that's current when it starts, so
the delayed plan gives at least two due ticks in 50 minutes. Notifications aren't configured here, so alerts are
logged, never posted.
"""

#Standard Library
import argparse
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

#Local Imports
from paper_helpers import REPO_DIR, Report, connect_paper
from config.constants import CYCLE_SECONDS, MARKET_DATA_PLAN, MARKET_DATA_PROFILES
from config.settings import get_market_data_profile
from data import get_calendar
from engine import CycleInputs, CycleState, run_cycle
from execution import AlpacaBroker
from storage.connections import get_connection
from strategies import Strategy, load_strategies
from watchlist import Watchlist

STRATEGY = "paper_cycle_check"
WATCHLIST = Watchlist.of(["SPY", "AAPL", "MSFT"], hits=[])
CALENDAR_DAYS = 40

class PaperCycleCheck(Strategy):
    """Test-only strategy: buys every ticker at its last close on every new candle (shadow only)"""
    NAME = STRATEGY
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 3
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return self.make_signal(ticker=ticker, side="buy", reason="paper cycle check",
                                entry_price=float(candles["close"].iloc[-1]), features={})

def git_commit() -> str:
    """Return the checked-out commit, as the bot's startup does"""
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_DIR, capture_output=True, text=True,
                          check=True).stdout.strip()

def mode_of(conn) -> str | None:
    row = conn.execute("SELECT mode FROM strategies WHERE strategy = ?", (STRATEGY,)).fetchone()
    return None if row is None else row.mode

def saved_since(conn, since: datetime) -> list:
    """Every signal the check's strategy saved since a time, with its skip code and its saved rows"""
    return conn.execute(
        "SELECT s.signal_id, s.taken, s.quantity, r.code, s.git_commit, s.market_data_plan, "
        "(SELECT COUNT(d.risk_decision_id) FROM risk_decisions d WHERE d.signal_id = s.signal_id) AS decisions, "
        "(SELECT COUNT(o.signal_id) FROM order_reviews o WHERE o.signal_id = s.signal_id) AS reviews, "
        "(SELECT COUNT(x.order_id) FROM orders x WHERE x.signal_id = s.signal_id) AS orders "
        "FROM signals s JOIN strategies st ON st.strategy_id = s.strategy_id "
        "LEFT JOIN skip_reasons r ON r.skip_reason_id = s.primary_skip_reason_id "
        "WHERE st.strategy = ? AND s.generated_at >= ?", (STRATEGY, since)).fetchall()

def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[2])
    parser.add_argument("--minutes", type=int, default=50, help="how long to run cycles")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    report = Report("paper_cycle_check")
    profile = get_market_data_profile(MARKET_DATA_PLAN, MARKET_DATA_PROFILES)
    commit = git_commit()
    started = datetime.now(timezone.utc)
    today = started.date()
    calendar = get_calendar(trading_client, today - timedelta(days=CALENDAR_DAYS), today)
    report.note(f"Paper cycle check, {started:%Y-%m-%d %H:%M:%S} UTC, plan {MARKET_DATA_PLAN}, "
                f"commit {commit[:10]}, {args.minutes} minutes, watchlist {list(WATCHLIST.tickers)}")

    conn = get_connection()
    try:
        if mode_of(conn) == "live":
            sys.exit(f"{STRATEGY} is live in noctis_dev. Set it back to shadow first; this check never trades.")
        runnable, skipped = load_strategies(conn, [PaperCycleCheck()], profile, "dev")
        conn.commit()
        mode = mode_of(conn)
    finally:
        conn.close()
    report.check("setup", "strategy loaded and in shadow", STRATEGY in runnable and mode == "shadow",
                 f"mode {mode}, skipped {skipped}")
    if STRATEGY not in runnable or mode != "shadow":
        report.save()
        sys.exit(1)

    state, reports = CycleState(), []
    broker = AlpacaBroker(trading_client)
    deadline = time.monotonic() + args.minutes * 60
    while time.monotonic() < deadline:
        tick = time.monotonic()
        inputs = CycleInputs(trading_client=trading_client, data_client=data_client, broker=broker,
                             calendar=calendar, watchlist=WATCHLIST, runnable=runnable,
                             now=datetime.now(timezone.utc), git_commit=commit, profile=profile, trading_mode="PAPER")
        cycle = run_cycle(inputs, state)
        reports.append(cycle)
        report.note(f"{inputs.now:%H:%M:%S} UTC  {cycle.seconds:6.2f} s  checked {cycle.tickers_checked}  "
                    f"bad {cycle.tickers_bad}  errors {cycle.errors}  api calls {cycle.api_calls}  "
                    f"last candle {state.last_candle.get(STRATEGY)}")
        time.sleep(max(0.0, CYCLE_SECONDS - (time.monotonic() - tick)))

    conn = get_connection()
    try:
        rows = saved_since(conn, started.replace(tzinfo=None))
    finally:
        conn.close()
    due_ticks = sum(1 for cycle in reports if cycle.tickers_checked)
    report.note("")
    report.check("cycle", "every cycle ran without errors", all(cycle.errors == 0 for cycle in reports),
                 f"errors per cycle {[cycle.errors for cycle in reports]}")
    report.check("cycle", "the strategy was due at least twice", due_ticks >= 2, f"{due_ticks} due ticks")
    report.check("cycle", "each due tick checked every watchlist ticker",
                 all(cycle.tickers_checked in (0, len(WATCHLIST.tickers)) for cycle in reports))
    report.check("signals", "signals saved for every due tick", len(rows) >= due_ticks * len(WATCHLIST.tickers) > 0,
                 f"{len(rows)} signals")
    report.check("signals", "every signal skipped as shadow with quantity 0",
                 all(not row.taken and row.quantity == 0 and row.code == "shadow" for row in rows))
    report.check("signals", "each saved with its risk decision and price check",
                 all(row.decisions == 1 and row.reviews == 1 for row in rows))
    report.check("signals", "stamped with this commit and plan",
                 all(row.git_commit == commit and row.market_data_plan == MARKET_DATA_PLAN for row in rows))
    report.check("orders", "no order was saved or sent", all(row.orders == 0 for row in rows))
    report.check("state", "no failed saves", not state.failed_writes, f"{sorted(state.failed_writes)}")
    report.note(f"\n{report.failures} failure(s)")
    report.save()
    sys.exit(1 if report.failures else 0)

if __name__ == "__main__":
    main()
