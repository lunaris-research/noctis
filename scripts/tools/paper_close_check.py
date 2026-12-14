"""
paper_close_check.py
Paper check for closing positions: real paper closes through close_position and run_exits; prints PASS / FAIL

Run from the repo root with the venv active, while the market is open (one command, hands-off, ~2 minutes):
    python scripts/tools/paper_close_check.py
    python scripts/tools/paper_close_check.py --dry-run     # setup only, no orders
    python scripts/tools/paper_close_check.py --cleanup     # cancel open SPY orders and sell any SPY

Part 1 buys 1 SPY as a bracket, cancels only the target to see whether Alpaca also cancels the stop (its OCO
partner), then closes the position with close_position (exit_reason signal). Part 2 buys again and runs one
run_exits sweep with today's close set 10 minutes from now, so the end-of-day close is due (exit_reason
end_of_day), then a second sweep that must send nothing. The fill stream listens the whole time and books the
fills. Every cancel is timed from the request to its final status, to check CANCEL_WAIT_SECONDS. The report goes
to scripts/reports/.
"""

#Standard Library
import argparse
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

#Third Party Libraries
import pandas as pd

#Local Imports
from paper_helpers import (TICKER, Report, connect_paper, flatten, latest_price, open_spy_orders, spy_shares,
                           start_listener, strategy_id, wait_for_fill, wait_for_rows, wait_until)
from config.constants import CANCEL_WAIT_SECONDS
from execution import AlpacaBroker, OrderRequest, place_order
from execution.orders import round_to_tick
from exits import ExitWatch, close_position, run_exits
from storage.connections import get_connection
from storage.exits import get_open_position
from storage.fills import FINAL_STATUSES
from storage.watchlist import get_or_create_ticker

PARTNER_WAIT_SECONDS = 5

class TimingBroker:
    """Wraps AlpacaBroker and times each cancel from the request until get_order first shows a final status"""

    def __init__(self, broker):
        self.broker = broker
        self.started = {}
        self.seconds = {}

    def cancel_order(self, alpaca_order_id):
        self.started[alpaca_order_id] = time.monotonic()
        return self.broker.cancel_order(alpaca_order_id)

    def get_order(self, alpaca_order_id):
        answer = self.broker.get_order(alpaca_order_id)
        if (answer is not None and answer.status in FINAL_STATUSES and alpaca_order_id in self.started
                and alpaca_order_id not in self.seconds):
            self.seconds[alpaca_order_id] = time.monotonic() - self.started[alpaca_order_id]
        return answer

    def __getattr__(self, name):
        return getattr(self.broker, name)

def buy(conn, broker, base, report, part):
    """Place a 1-share bracket buy, wait for the fill and for the stream to book the position; return its id"""
    price = base["price"]
    stop, target = round_to_tick(price * Decimal("0.98")), round_to_tick(price * Decimal("1.04"))
    result = place_order(OrderRequest(side="buy", quantity=1, stop_price=stop, target_price=target, **base),
                         conn, broker)
    filled = wait_for_fill(broker, result.client_order_id) if result.alpaca_order_id else None
    report.check(part, "bracket buy filled at Alpaca", filled is not None and filled.status == "filled",
                 f"{result.client_order_id} @ {filled.filled_price if filled else ''}")
    legs = wait_for_rows(conn, "SELECT order_id FROM orders WHERE parent_order_id = ? AND position_id IS NOT NULL",
                         result.order_id, 2)
    position_id = conn.execute("SELECT position_id FROM orders WHERE order_id = ?", result.order_id).fetchone()[0]
    report.check(part, "stream booked the position and linked both legs", position_id is not None and len(legs) == 2,
                 f"position {position_id}, {len(legs)} legs linked")
    return position_id

def check_closed(conn, trading_client, report, part, position_id, exit_reason):
    """Check Alpaca is flat and the stream closed the position with the exit reason"""
    wait_until(lambda: not spy_shares(trading_client))
    report.check(part, f"{TICKER} sold at Alpaca", not spy_shares(trading_client))
    closed = wait_for_rows(conn, "SELECT exit_reason, realized_pnl FROM positions WHERE position_id = ? "
                                 "AND [status] = 'closed'", position_id, 1)
    report.check(part, f"position closed with exit_reason {exit_reason}",
                 bool(closed) and closed[0].exit_reason == exit_reason,
                 f"{closed[0].exit_reason} {closed[0].realized_pnl:+}" if closed else "still open")

def partner_test(conn, broker, report, position_id):
    """Cancel only the target and report whether Alpaca cancels the stop with it (either answer is fine)"""
    legs = {row.order_type: row.alpaca_order_id for row in conn.execute(
        "SELECT order_type, alpaca_order_id FROM orders WHERE position_id = ? AND parent_order_id IS NOT NULL",
        position_id).fetchall()}
    broker.cancel_order(legs["limit"])
    wait_until(lambda: broker.get_order(legs["limit"]).status in FINAL_STATUSES)
    deadline = time.monotonic() + PARTNER_WAIT_SECONDS
    stop = broker.get_order(legs["stop"])
    while stop.status not in FINAL_STATUSES and time.monotonic() < deadline:
        time.sleep(1)
        stop = broker.get_order(legs["stop"])
    report.note(f"NOTE  1  cancelling the target {'also cancelled' if stop.status in FINAL_STATUSES else 'left'} the "
                f"stop (stop is {stop.status} after {PARTNER_WAIT_SECONDS} s)")

def report_timings(report, broker):
    """Report every cancel's time to final and check each fits in CANCEL_WAIT_SECONDS"""
    times = broker.seconds.values()
    report.note("\nCancel times (request to final): " + ", ".join(f"{s:.1f} s" for s in times))
    report.check("end", f"every cancel final within CANCEL_WAIT_SECONDS ({CANCEL_WAIT_SECONDS} s)",
                 bool(times) and max(times) <= CANCEL_WAIT_SECONDS,
                 f"slowest {max(times):.1f} s" if times else "no cancels timed")

def due_calendar(now: datetime) -> dict:
    """Return a calendar whose today closes 10 minutes from now, so the end-of-day close is due"""
    return {now.date(): {"open": pd.Timestamp(now - timedelta(hours=1)),
                         "close": pd.Timestamp(now + timedelta(minutes=10))}}

def full_run(trading_client, data_client):
    report = Report("paper_close_check")
    broker = TimingBroker(AlpacaBroker(trading_client))
    report.note(f"Paper close check, {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC, {TICKER}")
    if not trading_client.get_clock().is_open:
        sys.exit("The market is closed. Run this while it's open.")
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        sys.exit(f"The account already holds {TICKER} or has open {TICKER} orders. Run with --cleanup first.")

    listener = start_listener(broker.broker)
    report.check(0, "trade-updates stream connected", listener.stream._running)
    conn = get_connection()
    try:
        price = latest_price(data_client, TICKER)
        base = {"strategy": "paper_check", "strategy_id": strategy_id(conn), "ticker": TICKER,
                "ticker_id": get_or_create_ticker(conn, TICKER, date.today()), "holding_type": "day", "price": price}
        conn.commit()

        report.note("\nPart 1: a signal close")
        position_id = buy(conn, broker, base, report, 1)
        partner_test(conn, broker, report, position_id)
        result = close_position(get_open_position(conn, position_id), "signal", conn, broker, price=price)
        report.check(1, "close_position sent a 1-share sell", (result.status, result.quantity) == ("sent", 1),
                     f"{result.status} {result.quantity} {result.detail}")
        check_closed(conn, trading_client, report, 1, position_id, "signal")

        report.note("\nPart 2: the end-of-day sweep")
        position_id = buy(conn, broker, base, report, 2)
        now = datetime.now(timezone.utc)
        watch = ExitWatch()
        sweep = run_exits(conn, broker, due_calendar(now), now, watch, prices={TICKER: price})
        statuses = [(r.position_id, r.status, r.quantity) for r in sweep.results]
        report.check(2, "the sweep closed the day position", statuses == [(position_id, "sent", 1)], f"{statuses}")
        check_closed(conn, trading_client, report, 2, position_id, "end_of_day")
        again = run_exits(conn, broker, due_calendar(datetime.now(timezone.utc)), datetime.now(timezone.utc), watch)
        report.check(2, "a second sweep sends nothing", again.results == (), f"{again.results}")
        report_timings(report, broker)
    except Exception as error:
        report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
    finally:
        conn.close()
        listener.stream.stop()
        shares, orders = flatten(trading_client, broker.broker, report)
        report.check("end", f"account flat ({TICKER} shares 0, open orders 0)", shares == 0 and orders == 0,
                     f"{shares} shares, {orders} open orders")
        report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks passed")
        report.save()

def dry_run(trading_client):
    """Check the database, the stream and the account without placing orders"""
    conn = get_connection()
    try:
        has_007 = conn.execute("SELECT COL_LENGTH('orders', 'exit_reason')").fetchone()[0] is not None
        print(f"Database noctis_dev ok; migration 007 run: {has_007}; paper_check strategy {strategy_id(conn)}")
    finally:
        conn.close()
    listener = start_listener(AlpacaBroker(trading_client))
    print(f"Trade-updates stream connected: {listener.stream._running}")
    listener.stream.stop()
    print(f"Open SPY orders: {len(open_spy_orders(trading_client))}, SPY held: {spy_shares(trading_client)} "
          "(both must be 0 for the real run)")
    print(f"Market open now: {trading_client.get_clock().is_open}. Dry run done. Nothing was ordered or written.")

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="check setup only; no orders")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    if args.dry_run:
        dry_run(trading_client)
    elif args.cleanup:
        report = Report("paper_close_cleanup")
        shares, orders = flatten(trading_client, AlpacaBroker(trading_client), report)
        print(f"{TICKER} shares: {shares}, open orders: {orders}")
    else:
        full_run(trading_client, data_client)

if __name__ == "__main__":
    main()
