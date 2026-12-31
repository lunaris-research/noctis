"""
paper_reconcile_check.py
Paper check for reconciliation against the paper account and noctis_dev; prints PASS / FAIL

stream: the real fill stream process runs; a manual buy and sell of 1 SPY each block SPY quietly until the fill
        stream records them (up to 4 minutes) and clear on their own: no mismatch row, no alert.
real: the process is stopped; a manual buy makes a real mismatch, recorded with one alert after 5 minutes; the
      process restarts, its catch-up records the buy and the mismatch is resolved; then a manual sell.

Takes about 20 minutes in market hours. Reconciliation's alerts are printed, not sent; the fill stream sends its own
"manual trade recorded" Discord messages (4). Needs the account to reconcile before it starts.

Run from the repo root with the venv active, while the market is open:
    python scripts/tools/paper_reconcile_check.py [--part all|stream|real]
    python scripts/tools/paper_reconcile_check.py --dry-run     # one snapshot + reconcile; no orders
    python scripts/tools/paper_reconcile_check.py --cleanup     # cancel open SPY orders and sell any SPY
"""

#Standard Library
import argparse
import sys
import time
from datetime import datetime, timezone

#Third Party Libraries
from alpaca.trading.enums import OrderSide

#Local Imports
from paper_helpers import (OUTPUT_DIR, TICKER, Process, Report, connect_paper, exit_after_cleanup, exit_with, flatten,
                           manual_order, open_spy_orders, seconds_to_close, spy_shares, wait_until)
from audit import ReconciliationWatch, reconcile
from config.constants import RECONCILIATION_WAIT_SECONDS
from execution import AlpacaBroker
from risk import build_context
from storage.connections import get_connection

CYCLE_SECONDS = 15
SETTLE_SECONDS = 330
RESOLVE_SECONDS = 120
NEEDS_SECONDS = 25 * 60
MISMATCH = f"{TICKER} shares don't match: Alpaca has 1, the bot has 0"
MATCH = f"{TICKER} shares match again"
"""What reconciliation's alerts say (audit/reconciliation.py)"""

def utc_now():
    return datetime.now(timezone.utc)

class Cycles:
    """Runs the bot's per-cycle steps (snapshot, then reconcile) and keeps what each one reported"""

    def __init__(self, conn, broker):
        self.conn = conn
        self.broker = broker
        self.watch = ReconciliationWatch()
        self.alerts = []

    def run_once(self):
        self.conn.commit()
        context = build_context(self.conn, self.broker, utc_now(), "PAPER", failed_writes=frozenset())
        return reconcile(self.conn, context, self.watch, self.alerts.append)

    def run_until(self, done, seconds, since):
        """Run a cycle every CYCLE_SECONDS until done(report) or seconds pass; return [(seconds since, report)]"""
        history = []
        while True:
            report = self.run_once()
            elapsed = time.monotonic() - since
            history.append((elapsed, report))
            if done(report) or elapsed >= seconds:
                return history
            time.sleep(CYCLE_SECONDS)

def rows(conn, event_type, since):
    """Return the reconciliation rows for SPY saved since a time"""
    conn.commit()
    return conn.execute("SELECT occurred_at, details FROM bot_events WHERE event_type = ? AND occurred_at >= ? "
                        "AND JSON_VALUE(details, '$.ticker') = ?", (event_type, since, TICKER)).fetchall()

def naive(moment):
    return moment.astimezone(timezone.utc).replace(tzinfo=None)

def first_clear(history):
    """Return the seconds when SPY was first no longer blocked, None if it never cleared"""
    return next((round(elapsed) for elapsed, report in history if TICKER not in report.blocked), None)

def quiet_trade(conn, trading_client, cycles, side, report, part):
    """Trade 1 SPY outside the bot with the process running; check SPY is blocked, then clears with no row or alert"""
    started = naive(utc_now())
    order_id = manual_order(trading_client, side)
    held = 1 if side == OrderSide.BUY else 0
    wait_until(lambda: spy_shares(trading_client) == held)
    filled = time.monotonic()
    report.check(part, f"manual {side.value} filled at Alpaca", spy_shares(trading_client) == held, order_id)

    history = cycles.run_until(lambda r: TICKER not in r.blocked, SETTLE_SECONDS, filled)
    report.check(part, "SPY's buys blocked right after the fill", TICKER in history[0][1].blocked,
                 f"first cycle {round(history[0][0])} s after the fill")
    cleared = first_clear(history)
    report.check(part, "block lifted on its own once the fill stream recorded the trade", cleared is not None,
                 f"after {cleared} s" if cleared is not None else f"still blocked after {SETTLE_SECONDS} s")
    report.check(part, "no mismatch row and no alert", not rows(conn, "reconciliation_mismatch", started)
                 and not cycles.alerts, "; ".join(cycles.alerts))

def stream_part(conn, trading_client, broker, process, report):
    report.note("\nStream: the fill stream runs, so manual trades only block SPY until they're recorded")
    process.start("stream")
    cycles = Cycles(conn, broker)
    quiet_trade(conn, trading_client, cycles, OrderSide.BUY, report, "stream")
    quiet_trade(conn, trading_client, cycles, OrderSide.SELL, report, "stream")

def real_part(conn, trading_client, broker, process, report):
    report.note("\nReal: the fill stream is down, so a manual buy stays a mismatch until it restarts")
    process.kill()
    report.check("real", "process stopped", not process.alive())
    started = naive(utc_now())
    cycles = Cycles(conn, broker)
    order_id = manual_order(trading_client, OrderSide.BUY)
    wait_until(lambda: spy_shares(trading_client) == 1)
    filled = time.monotonic()
    report.check("real", "manual buy filled at Alpaca", spy_shares(trading_client) == 1, order_id)

    history = cycles.run_until(lambda r: TICKER in r.recorded, SETTLE_SECONDS + 60, filled)
    recorded_at = next((round(elapsed) for elapsed, r in history if TICKER in r.recorded), None)
    report.check("real", f"mismatch recorded once it lasted {RECONCILIATION_WAIT_SECONDS} s",
                 recorded_at is not None and recorded_at >= RECONCILIATION_WAIT_SECONDS,
                 f"recorded {recorded_at} s after the fill" if recorded_at is not None else "never recorded")
    saved = rows(conn, "reconciliation_mismatch", started)
    report.check("real", "one mismatch row with SPY's counts", len(saved) == 1,
                 saved[0].details if saved else "none")
    report.check("real", "one critical alert naming both counts",
                 len(cycles.alerts) == 1 and MISMATCH in cycles.alerts[0],
                 "; ".join(cycles.alerts))

    process.start("real")
    history = cycles.run_until(lambda r: TICKER in r.resolved, RESOLVE_SECONDS, time.monotonic())
    resolved = any(TICKER in r.resolved for _, r in history)
    report.check("real", "startup catch-up recorded the buy and the mismatch was resolved", resolved,
                 f"{round(history[-1][0])} s after the restart")
    report.check("real", "one resolved row and one resolved alert",
                 len(rows(conn, "reconciliation_resolved", started)) == 1
                 and sum(MATCH in alert for alert in cycles.alerts) == 1, "; ".join(cycles.alerts[1:]))

    cycles.alerts.clear()
    quiet_trade(conn, trading_client, cycles, OrderSide.SELL, report, "real")

def full_run(trading_client, part):
    report = Report("paper_reconcile_check")
    broker = AlpacaBroker(trading_client)
    report.note(f"Paper reconcile check, {utc_now():%Y-%m-%d %H:%M:%S} UTC, {TICKER}")
    if seconds_to_close(trading_client) < NEEDS_SECONDS:
        sys.exit(f"Needs the market open with at least {NEEDS_SECONDS // 60} minutes before the close.")
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        sys.exit(f"The account already holds {TICKER} or has open {TICKER} orders. Run with --cleanup first.")

    conn = get_connection()
    mismatches = build_context(conn, broker, utc_now(), "PAPER", failed_writes=frozenset()).share_mismatches
    if mismatches:
        conn.close()
        sys.exit(f"The account doesn't reconcile before the run: {mismatches}. Fix it first.")

    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / f"fill_stream_output_{datetime.now():%Y%m%d_%H%M%S}.txt"
    process = Process(conn, report, output_path)
    try:
        if part in ("all", "stream"):
            stream_part(conn, trading_client, broker, process, report)
        if part in ("all", "real"):
            real_part(conn, trading_client, broker, process, report)
    except Exception as error:
        report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
    finally:
        try:
            held = spy_shares(trading_client)
            if held:
                report.note(f"\n{held} SPY still held: selling it with the process running so the fill stream records "
                            f"the sell")
                if not process.alive():
                    process.start("cleanup")
                flatten(trading_client, broker, report)
                time.sleep(SETTLE_SECONDS - 60)
        finally:
            process.kill()
        final = build_context(conn, broker, utc_now(), "PAPER", failed_writes=frozenset()).share_mismatches
        report.check("end", "account flat and reconciled at the end", not spy_shares(trading_client) and not final,
                     f"mismatches {final}" if final else "")
        conn.close()
        report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks that ran passed")
        if report.failures:
            report.note(f"Process output: {output_path}")
        elif output_path.exists():
            output_path.unlink()
        report.save()
    return report.failures

def dry_run(trading_client):
    """Run one snapshot and reconcile on the real account without trading"""
    conn = get_connection()
    try:
        cycles = Cycles(conn, AlpacaBroker(trading_client))
        result = cycles.run_once()
    finally:
        conn.close()
    print(f"Reconcile: {result}")
    print(f"Alerts it would send: {cycles.alerts or 'none'}")
    print(f"SPY held: {spy_shares(trading_client)}, open SPY orders: {len(open_spy_orders(trading_client))} "
          f"(both must be 0). Seconds to the close: {int(seconds_to_close(trading_client))} "
          f"(needs {NEEDS_SECONDS}). Nothing was ordered.")

def main():
    parser = argparse.ArgumentParser(description="Paper reconcile check (SPY only)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="one snapshot + reconcile; no orders")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    parser.add_argument("--part", choices=["all", "stream", "real"], default="all", help="what to run")
    args = parser.parse_args()

    trading_client, _ = connect_paper()
    if args.dry_run:
        dry_run(trading_client)
    elif args.cleanup:
        exit_after_cleanup(trading_client)
    else:
        exit_with(full_run(trading_client, args.part))

if __name__ == "__main__":
    main()
