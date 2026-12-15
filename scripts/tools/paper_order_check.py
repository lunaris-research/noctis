"""
paper_order_check.py
Paper check for placing orders: real paper orders through execution.place_order; prints PASS / FAIL

Run from the repo root with the venv active, while the market is open:
    python scripts/tools/paper_order_check.py
    python scripts/tools/paper_order_check.py --dry-run     # setup only, no orders
    python scripts/tools/paper_order_check.py --cleanup     # cancel open SPY orders and sell any SPY

Only touches SPY, only on the paper account, only with noctis_dev (the dev environment: .env.dev and the noctis-dev
keyring). Rows go to noctis_dev under the strategy "paper_check" (mode off, so the registry ignores it). The rejection
test sends one real Discord critical alert. The report goes to scripts/reports/.
"""

#Standard Library
import argparse
import sys
from datetime import date, datetime, timezone
from decimal import Decimal

#Local Imports
from paper_helpers import (STRATEGY, TICKER, Report, cancel_spy_orders, connect_paper, exit_after_cleanup, exit_with,
                           flatten, latest_price, open_spy_orders, spy_shares, strategy_id, wait_for_fill, wait_until)
from config.constants import DEV_DATABASE
from execution import AlpacaBroker, OrderRequest, place_order
from execution.broker import BrokerError, DuplicateOrder
from execution.orders import round_to_tick
from fills.stream import FillStream
from storage.connections import get_connection
from storage.watchlist import get_or_create_ticker

def order_rows(conn, order_id):
    """Return an order's row and its leg rows"""
    parent = conn.execute("SELECT * FROM orders WHERE order_id = ?", order_id).fetchone()
    legs = conn.execute("SELECT * FROM orders WHERE parent_order_id = ? ORDER BY order_type", order_id).fetchall()
    return parent, legs

def catch_up_until(conn, broker, query, params, done):
    """Record missed fills, as the fill stream does every minute, until done accepts the query's first value or
    FILL_WAIT_SECONDS pass; return that value (None when there's no row)"""
    found = []
    def check():
        FillStream(broker, process="fill_stream").catch_up_once()
        conn.commit()
        row = conn.execute(query, params).fetchone()
        found[:] = [row[0] if row else None]
        return done(found[0])
    wait_until(check)
    return found[0] if found else None

def recorded_position(conn, broker, order_id):
    """Record the buy's fill and return the position it opened, None if there's none yet"""
    return catch_up_until(conn, broker, "SELECT position_id FROM orders WHERE order_id = ?", order_id,
                          lambda position_id: position_id is not None)

def position_status(conn, broker, position_id):
    """Record the sell's fill and return the position's status"""
    return catch_up_until(conn, broker, "SELECT [status] FROM positions WHERE position_id = ?", position_id,
                          lambda status: status == "closed")

def sell_through_place_order(conn, trading_client, broker, base, report, *, order_id):
    """Test 5: cancel the legs, then sell what's held through place_order from the buy's position, the way the exits
    module does, and check the position closed"""
    cancel_spy_orders(trading_client, broker, report)
    shares = spy_shares(trading_client)
    if not shares:
        report.note("      test 5 skipped: no SPY held to sell")
        return
    position_id = recorded_position(conn, broker, order_id)
    if position_id is None:
        report.check(5, "buy's fill recorded with its position", False, "not sold here; the cleanup sells it")
        return
    sell = place_order(OrderRequest(side="sell", quantity=shares, exit_reason="manual", position_id=position_id,
                                    **base), conn, broker)
    report.check(5, "market sell through place_order accepted", sell.status not in ("rejected", "unknown"),
                 f"{shares} shares, status {sell.status} {sell.reject_reason or ''}")
    wait_until(lambda: not spy_shares(trading_client))
    status = position_status(conn, broker, position_id)
    report.check(5, "the sell's fill closed the position", status == "closed", f"position {position_id} {status}")

def dry_run(trading_client, data_client):
    """Check everything the real run needs, without placing orders"""
    clock = trading_client.get_clock()
    account = trading_client.get_account()
    print(f"Alpaca paper ok: buying power ${account.buying_power}")
    print(f"Market open: {clock.is_open} (next open {clock.next_open}, next close {clock.next_close})")
    print(f"{TICKER} latest price: ${latest_price(data_client, TICKER)}")
    print(f"{TICKER} held now: {spy_shares(trading_client)} shares, {len(open_spy_orders(trading_client))} open orders "
          "(both must be 0 for the real run; use --cleanup otherwise)")
    with get_connection() as conn:
        has_column = conn.execute("SELECT COL_LENGTH('orders', 'parent_order_id')").fetchone()[0] is not None
        has_code = conn.execute("SELECT 1 FROM skip_reasons WHERE code = 'invalid_exit_prices'").fetchone()
        print(f"Database {DEV_DATABASE} ok; migration 006 run: {has_column and has_code is not None}")
        print(f"Strategy {STRATEGY} id: {strategy_id(conn)}")
    print("Dry run done. Nothing was ordered.")

def full_run(trading_client, data_client):
    """Run tests 1-5, then flatten SPY"""
    report = Report("paper_order_check")
    broker = AlpacaBroker(trading_client)
    report.note(f"Paper order check, {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC, {TICKER}")

    if not trading_client.get_clock().is_open:
        sys.exit("The market is closed: a buy would wait until tomorrow's open. Run this while it's open.")
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        sys.exit(f"The account already holds {TICKER} or has open {TICKER} orders. "
                 "Run with --cleanup first so the checks start from zero.")

    with get_connection() as conn:
        price = latest_price(data_client, TICKER)
        base = {"strategy": STRATEGY, "strategy_id": strategy_id(conn), "ticker": TICKER,
                "ticker_id": get_or_create_ticker(conn, TICKER, date.today()), "holding_type": "day", "price": price}
        conn.commit()
        report.note(f"Price ${price}, stop ${round_to_tick(price * Decimal('0.98'))}, "
                    f"target ${round_to_tick(price * Decimal('1.04'))}\n")
        try:
            order_id = run_tests(conn, broker, base, price, report)
            sell_through_place_order(conn, trading_client, broker, base, report, order_id=order_id)
        except Exception as error:
            report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
        finally:
            shares, orders = flatten(trading_client, broker, report)
            report.check("end", f"account flat ({TICKER} shares 0, open orders 0)", shares == 0 and orders == 0,
                         f"{shares} shares, {orders} open orders")
            report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks passed")
            report.save()
    return report.failures

def run_tests(conn, broker, base, price, report):
    """Run tests 1-4 against the real paper account; return the buy's order_id"""
    stop, target = round_to_tick(price * Decimal("0.98")), round_to_tick(price * Decimal("1.04"))
    buy = OrderRequest(side="buy", quantity=1, stop_price=stop, target_price=target, **base)
    result = place_order(buy, conn, broker)
    parent, legs = order_rows(conn, result.order_id) if result.order_id else (None, [])
    report.check(1, "bracket buy accepted", result.status not in ("rejected", "unknown", "skipped"),
                 f"status {result.status} {result.reject_reason or ''}")
    report.check(1, "row saved with Alpaca's ID", parent is not None and parent.alpaca_order_id is not None
                 and parent.alpaca_order_id == result.alpaca_order_id,
                 f"{result.client_order_id} → {result.alpaca_order_id}")
    report.check(1, "2 legs saved with parent_order_id", len(legs) == 2,
                 ", ".join(f"{leg.order_type} @ {leg.request_price} ({leg.status})" for leg in legs))
    prices = sorted(leg.request_price for leg in legs)
    report.check(1, "leg prices = rounded stop and target", prices == [stop, target],
                 f"{prices} vs {[stop, target]}")
    if result.alpaca_order_id is None:
        report.note("      tests 3-4 need test 1's order; skipped")

    huge = OrderRequest(side="buy", quantity=1_000_000, stop_price=stop, target_price=target, **base)
    rejected = place_order(huge, conn, broker)
    row, _ = order_rows(conn, rejected.order_id)
    report.check(2, "oversized buy rejected, no crash", rejected.status == "rejected", rejected.reject_reason or "")
    report.check(2, "reject_reason saved", row is not None and bool(row.reject_reason), "check Discord for the alert")

    if result.alpaca_order_id is not None:
        try:
            broker.submit_bracket_buy(result.client_order_id, TICKER, 1, "day", stop, target)
            report.check(3, "Alpaca refuses a repeated client_order_id", False,
                         "a SECOND order was placed; cleanup will sell it")
        except DuplicateOrder as error:
            report.check(3, "Alpaca refuses a repeated client_order_id", True, str(error))
        except BrokerError as error:
            report.check(3, "Alpaca refuses a repeated client_order_id", False,
                         f"refused, but not recognised as a duplicate: {type(error).__name__}: {error}; "
                         "update DUPLICATE_MESSAGE in broker.py")
        found = broker.find_order(result.client_order_id)
        report.check(3, "lookup by client_order_id finds the original",
                     found is not None and found.alpaca_order_id == result.alpaca_order_id)

        filled = wait_for_fill(broker, result.client_order_id)
        report.check(4, "buy filled", filled is not None and filled.status == "filled",
                     f"{filled.status if filled else 'not found'} @ {filled.filled_price if filled else ''}")
        if filled is not None:
            statuses = {leg.order_type: leg.status for leg in filled.legs}
            report.check(4, "target leg live, stop leg held at Alpaca after the fill",
                         statuses.get("limit") in ("accepted", "new") and statuses.get("stop") == "held",
                         ", ".join(f"{leg.order_type} {leg.status}" for leg in filled.legs))
            report.check(4, "leg quantity = filled quantity",
                         all(leg.quantity == filled.filled_quantity for leg in filled.legs),
                         f"filled {filled.filled_quantity}, legs {[leg.quantity for leg in filled.legs]}")
    return result.order_id

def main():
    parser = argparse.ArgumentParser(description="Paper order check (SPY only)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="check setup only; no orders")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    if args.dry_run:
        dry_run(trading_client, data_client)
    elif args.cleanup:
        exit_after_cleanup(trading_client)
    else:
        exit_with(full_run(trading_client, data_client))

if __name__ == "__main__":
    main()
