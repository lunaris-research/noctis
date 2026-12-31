"""
paper_audit_check.py
Paper check for the end-of-day audit, against the paper account and noctis_dev; prints PASS / FAIL

Two parts, made to run unattended (no prompts; exit code 0 = every check passed, 1 = a check failed, 2 = wrong time
or setup, nothing done):

trades: market hours, at least 10 minutes before the close, with the fill stream process NOT running. Buys and sells
        1 SPY outside the bot, so both fills are missing from the database, as if the stream and its catch-up had
        both missed them.
audit:  at least AUDIT_MINUTES_AFTER_CLOSE minutes after a trading day's close. Runs the catch-up audit (today and
        any day still needing one), then checks the day's SPY fills were recorded once each, today passed, and a
        second run saves nothing twice. Prints the cash difference (Alpaca minus expected) to set CASH_TOLERANCE,
        never the balances.

Run from the repo root with the venv:
    python scripts/tools/paper_audit_check.py --part trades     (e.g. 15:30 New York)
    python scripts/tools/paper_audit_check.py --part audit      (e.g. 16:20 New York)
    python scripts/tools/paper_audit_check.py --dry-run         (any time: what the audit would do; writes nothing)
    python scripts/tools/paper_audit_check.py --cleanup         (cancel open SPY orders, sell any SPY)

Only touches SPY, only on the paper account, only with noctis_dev. Alerts and audit-channel messages are collected,
not sent; the report counts them without their text (the problem list can hold cash amounts). Reports go to scripts/reports/.
"""

#Standard Library
import argparse
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

#Third Party Libraries
from alpaca.trading.enums import OrderSide

#Local Imports
from paper_helpers import (TICKER, Report, connect_paper, exit_after_cleanup, flatten, manual_order, open_spy_orders,
                           seconds_to_close, spy_shares, wait_until)
from audit import AuditWatch, catch_up_audits, days_to_audit, run_audit
from config.constants import AUDIT_MINUTES_AFTER_CLOSE, CASH_TOLERANCE
from data.market_calendar import NEW_YORK, get_calendar, session_times
from execution import AlpacaBroker, SettleWatch, settle_stuck_orders, unsettled_orders
from notifications import et_day
from storage.connections import get_connection

TRADES_NEED_SECONDS = 10 * 60
CALENDAR_DAYS_BACK = 90
CALENDAR_DAYS_AHEAD = 35
WRONG_TIME = 2

def utc_now():
    return datetime.now(timezone.utc)

def new_york_today() -> date:
    return utc_now().astimezone(ZoneInfo(NEW_YORK)).date()

def calendar_for(trading_client) -> dict:
    today = new_york_today()
    return get_calendar(trading_client, today - timedelta(days=CALENDAR_DAYS_BACK),
                        today + timedelta(days=CALENDAR_DAYS_AHEAD))

def trades_in_db(conn, fill_ids) -> dict:
    """Return how many trades rows each fill ID has"""
    conn.commit()
    return {fill_id: conn.execute("SELECT COUNT(*) FROM trades WHERE alpaca_fill_id = ?", fill_id).fetchone()[0]
            for fill_id in fill_ids}

def todays_spy_fill_ids(conn, today: date) -> list:
    """Return the execution IDs of today's SPY fills that the audit saved from Alpaca's activities"""
    conn.commit()
    rows = conn.execute("SELECT alpaca_activity_id FROM account_activities WHERE activity_type = 'FILL' "
                        "AND ticker = ? AND CAST(activity_at AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' "
                        "AS DATE) = ?", (TICKER, today)).fetchall()
    return [row.alpaca_activity_id.split("::")[-1] for row in rows]

def latest_run(conn, today: date):
    conn.commit()
    return conn.execute("SELECT TOP 1 * FROM audit_log WHERE audit_date = ? ORDER BY run_at DESC, audit_id DESC",
                        today).fetchone()

class Collected:
    """Collects the audit's messages instead of sending them: critical alerts, and the rest by kind"""

    def __init__(self):
        self.alerts = []
        self.notes = []

    def alert(self, message):
        self.alerts.append(message)

    def notify(self, kind, message, asset=None):
        self.notes.append((kind, message))

    def results(self, day: date) -> list:
        """Return the audit channel's result messages for one day, passed or failed"""
        return [message for kind, message in self.notes
                if kind == "audit" and message.startswith((f"{et_day(day)} passed:", f"{et_day(day)} failed:"))]

    def passed(self, day: date) -> bool:
        """Return True when the day has one result message and it's a pass"""
        results = self.results(day)
        return len(results) == 1 and results[0].startswith(f"{et_day(day)} passed:")

def buy_and_sell(trading_client, report) -> list:
    """Buy and sell 1 SPY by hand, the sell only once the buy has filled (else it could open a short position);
    return the order IDs"""
    order_ids = []
    for side, held in ((OrderSide.BUY, 1), (OrderSide.SELL, 0)):
        order_ids.append(manual_order(trading_client, side))
        wait_until(lambda: spy_shares(trading_client) == held)
        filled = spy_shares(trading_client) == held
        report.check("trades", f"manual {side.value} of 1 {TICKER} filled at Alpaca", filled, order_ids[-1])
        if not filled:
            break
    return order_ids

def trades_part(trading_client, report) -> int:
    if seconds_to_close(trading_client) < TRADES_NEED_SECONDS:
        report.note(f"Needs the market open with at least {TRADES_NEED_SECONDS // 60} minutes before the close.")
        return WRONG_TIME
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        report.note(f"The account already holds {TICKER} or has open {TICKER} orders. Run with --cleanup first.")
        return WRONG_TIME

    try:
        order_ids = buy_and_sell(trading_client, report)
    except Exception as error:
        report.check("trades", "the manual trades went through", False, f"{type(error).__name__}: {error}")
        order_ids = []
    if len(order_ids) < 2 or spy_shares(trading_client) or open_spy_orders(trading_client):
        shares, orders = flatten(trading_client, AlpacaBroker(trading_client), report)
        report.check("trades", "account flat after the cleanup", not shares and not orders,
                     f"{shares} shares, {orders} open orders")
        return 1

    conn = get_connection()
    try:
        time.sleep(5)
        conn.commit()
        recorded = conn.execute("SELECT COUNT(*) FROM orders WHERE alpaca_order_id IN (?, ?)",
                                tuple(order_ids)).fetchone()[0]
        report.check("trades", "neither fill is in the database yet (fill stream off)", recorded == 0,
                     f"{recorded} of 2 orders already recorded: stop the fill stream before this part")
        report.note(f"Alpaca order IDs: {', '.join(order_ids)}. Run --part audit after the close.")
    finally:
        conn.close()
    return 0

def audit_part(trading_client, report) -> int:
    calendar = calendar_for(trading_client)
    now = utc_now()
    today = new_york_today()
    close_at = session_times(calendar, now)[1]
    if close_at is None or now < close_at + timedelta(minutes=AUDIT_MINUTES_AFTER_CLOSE):
        report.note(f"Needs a trading day, at least {AUDIT_MINUTES_AFTER_CLOSE} minutes after its close.")
        return WRONG_TIME

    broker = AlpacaBroker(trading_client)
    sent = Collected()
    conn = get_connection()
    try:
        watch = SettleWatch()
        settle_stuck_orders(conn, broker, now, watch=watch)
        stuck = unsettled_orders(conn, now, watch=watch)
        report.check("audit", "no bot order is left stuck before the audit (as the bot's AUDIT job requires)",
                     not stuck, f"{len(stuck)} still stuck")
        if stuck:
            return 1
        reports = catch_up_audits(conn, broker, now, calendar, AuditWatch(), alert=sent.alert, notify=sent.notify)
        report.note(f"Catch-up audited {len(reports)} day(s): "
                    + ", ".join(f"{r.audit_date} {r.status}" for r in reports))
        run = latest_run(conn, today)
        report.check("audit", "today has a run", run is not None)
        if run is None:
            return 1
        kinds = conn.execute("SELECT kind, ticker FROM audit_failures WHERE audit_id = ?", run.audit_id).fetchall()
        report.check("audit", "today's run passed", run.status == "pass",
                     "; ".join(f"{k.kind} {k.ticker or ''}".strip() for k in kinds) or run.status)
        report.check("audit", "today's result went to the audit channel once, with a pass", sent.passed(today),
                     f"{len(sent.results(today))} result(s) for today")
        report.note(f"      fills at Alpaca {run.fills_at_alpaca}, in the database {run.fills_in_db}, missing before "
                    f"the audit {run.missing_in_db}, recorded by the audit {run.audit_fills}, recorded by the "
                    f"stream's catch-up {run.catch_up_fills}")

        fill_ids = todays_spy_fill_ids(conn, today)
        counts = trades_in_db(conn, fill_ids)
        report.check("audit", f"each of today's {len(fill_ids)} {TICKER} fills is in trades exactly once",
                     bool(fill_ids) and all(count == 1 for count in counts.values()),
                     ", ".join(f"{fill_id}: {count}" for fill_id, count in counts.items()))
        report.check("audit", "the trades part's two fills were recorded by the audit", run.audit_fills >= 2,
                     f"{run.audit_fills} recorded by the audit; 0 means the fill stream was running or the trades "
                     "part didn't run")

        if run.alpaca_cash is not None:
            difference = run.alpaca_cash - run.expected_cash
            report.check("audit", f"cash difference within CASH_TOLERANCE ({CASH_TOLERANCE})",
                         abs(difference) <= Decimal(str(CASH_TOLERANCE)), f"Alpaca minus expected: {difference}")

        activities_before = conn.execute("SELECT COUNT(*) FROM account_activities").fetchone()[0]
        again = run_audit(conn, broker, today, utc_now(), calendar, alert=sent.alert, notify=sent.notify)
        conn.commit()
        activities_after = conn.execute("SELECT COUNT(*) FROM account_activities").fetchone()[0]
        report.check("audit", "a second run passes and saves no activity twice",
                     again.status == "pass" and activities_after == activities_before and again.audit_fills == 0,
                     f"{again.status}, {activities_after - activities_before} new activities")
        report.note(f"      {len(sent.alerts)} critical alert(s) and {len(sent.notes)} other message(s) collected "
                    "(not sent, text left out)")
    finally:
        conn.close()
    return 0

def dry_run(trading_client):
    """Print what the catch-up audit would do now, without writing anything"""
    calendar = calendar_for(trading_client)
    conn = get_connection()
    try:
        needed, too_old = days_to_audit(conn, utc_now(), calendar)
    finally:
        conn.close()
    print(f"Days the catch-up would audit now: {', '.join(map(str, needed)) or 'none'}")
    print(f"Days older than the cap: {len(too_old)}" + (f" (oldest {too_old[0]})" if too_old else ""))
    print(f"{TICKER} held: {spy_shares(trading_client)}, open {TICKER} orders: {len(open_spy_orders(trading_client))}. "
          f"Seconds to the close: {int(seconds_to_close(trading_client))}. Nothing was written or ordered.")

def main():
    parser = argparse.ArgumentParser(description="Paper audit check (SPY only)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--part", choices=["trades", "audit"], help="which part to run")
    group.add_argument("--dry-run", action="store_true", help="show what the audit would do; writes nothing")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    args = parser.parse_args()

    trading_client, _ = connect_paper()
    if args.dry_run:
        dry_run(trading_client)
        return
    if args.cleanup:
        exit_after_cleanup(trading_client)

    report = Report(f"paper_audit_check_{args.part}")
    report.note(f"Paper audit check, part {args.part}, {utc_now():%Y-%m-%d %H:%M:%S} UTC")
    try:
        code = trades_part(trading_client, report) if args.part == "trades" else audit_part(trading_client, report)
    except Exception as error:
        report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
        code = 1
    if code == 0 and report.failures:
        code = 1
    report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks that ran passed")
    report.save()
    sys.exit(code)

if __name__ == "__main__":
    main()
