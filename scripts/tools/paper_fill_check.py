"""
paper_fill_check.py
Paper check for recording fills: real paper fills from the bot's own orders go through the fill stream into trades
and positions; prints PASS / FAIL

Part 1: the stream listens (in this process) while 1 SPY is bought as a bracket and sold through place_order; checks
the buy's trade, position and legs, the sell's trade, and that the position closed with P/L = sell - buy.
Part 2: the listener stops, as in a restart; a buy and a sell happen while nothing listens, then one catch-up each
must find the missed fill and record it the same way.

Run from the repo root with the venv active, while the market is open and src/fill_stream.py is NOT running:
    python scripts/tools/paper_fill_check.py
    python scripts/tools/paper_fill_check.py --dry-run     # database, stream and catch-up start; no orders
    python scripts/tools/paper_fill_check.py --cleanup     # cancel open SPY orders and sell any SPY

Only touches SPY, only on the paper account, only with noctis_dev. The report goes to scripts/reports/.
"""

#Standard Library
import argparse
import sys
from datetime import date, datetime, timezone
from decimal import Decimal

#Local Imports
from paper_helpers import (TICKER, Report, cancel_spy_orders, connect_paper, flatten, latest_price, open_spy_orders,
                           spy_shares, start_listener, strategy_id, wait_for_fill, wait_for_rows, wait_until)
from execution import AlpacaBroker, OrderRequest, place_order
from execution.orders import round_to_tick
from fills.catch_up import catch_up_start
from fills.stream import FillStream
from storage.connections import get_connection
from storage.watchlist import get_or_create_ticker

STOP_WAIT_SECONDS = 15

def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)

def buy(conn, trading_client, broker, base, report, part):
    """Place a 1-share bracket buy, wait for the fill and cancel its legs; return the OrderResult"""
    price = base["price"]
    stop, target = round_to_tick(price * Decimal("0.98")), round_to_tick(price * Decimal("1.04"))
    result = place_order(OrderRequest(side="buy", quantity=1, stop_price=stop, target_price=target, **base),
                         conn, broker)
    filled = wait_for_fill(broker, result.client_order_id) if result.alpaca_order_id else None
    report.check(part, "bracket buy filled at Alpaca", filled is not None and filled.status == "filled",
                 f"{result.client_order_id} @ {filled.filled_price if filled else ''}")
    cancel_spy_orders(trading_client, broker, report)
    return result

def sell(conn, trading_client, broker, base, report, part, position_id):
    """Sell what's held through place_order, as the exits module does; return the OrderResult"""
    result = place_order(OrderRequest(side="sell", quantity=1, exit_reason="signal", position_id=position_id,
                                      **base), conn, broker)
    wait_until(lambda: not spy_shares(trading_client))
    report.check(part, "sell filled at Alpaca", not spy_shares(trading_client), result.client_order_id)
    return result

def check_order_price(conn, report, part, order, trades):
    """Check the order row shows the same price as its trade"""
    saved = conn.execute("SELECT filled_price FROM orders WHERE order_id = ?", order.order_id).fetchone()[0]
    report.check(part, "orders.filled_price matches the trade", bool(trades) and saved == trades[0].fill_price,
                 f"{saved}")

def check_buy(conn, report, part, order):
    """Check the buy's trade, position and legs; return the position_id"""
    trades = wait_for_rows(conn, "SELECT * FROM trades WHERE order_id = ?", order.order_id, 1)
    report.check(part, "buy fill saved as one trade", len(trades) == 1,
                 f"{trades[0].quantity} @ {trades[0].fill_price}, fill ID {trades[0].alpaca_fill_id}" if trades else "none")
    check_order_price(conn, report, part, order, trades)
    position_id = conn.execute("SELECT position_id FROM orders WHERE order_id = ?", order.order_id).fetchone()[0]
    position = conn.execute("SELECT * FROM positions WHERE position_id = ?", position_id).fetchone() \
        if position_id else None
    report.check(part, "position opened for paper_check", position is not None and position.entry_quantity == 1,
                 f"position {position_id}, {position.entry_quantity} @ {position.avg_entry_price}" if position else "")
    legs = wait_for_rows(conn, "SELECT order_type, exit_reason, position_id, [status] FROM orders "
                               "WHERE parent_order_id = ? AND [status] = 'canceled'", order.order_id, 2)
    report.check(part, "both legs linked, with their exit_reason, and saved as canceled",
                 len(legs) == 2 and all(leg.position_id == position_id for leg in legs)
                 and sorted(leg.exit_reason for leg in legs) == ["stop_loss", "take_profit"],
                 ", ".join(f"{leg.order_type} {leg.exit_reason} → {leg.position_id} ({leg.status})" for leg in legs))
    return position_id

def check_sell(conn, report, part, order, position_id):
    """Check the sell's trade and that the position closed with the right profit or loss"""
    trades = wait_for_rows(conn, "SELECT * FROM trades WHERE order_id = ?", order.order_id, 1)
    report.check(part, "sell fill saved with exit_reason signal", len(trades) == 1 and trades[0].exit_reason == "signal",
                 f"{trades[0].quantity} @ {trades[0].fill_price}" if trades else "none")
    check_order_price(conn, report, part, order, trades)
    closed = wait_for_rows(conn, "SELECT * FROM positions WHERE position_id = ? AND [status] = 'closed'",
                           position_id, 1)
    fills = conn.execute("SELECT side, fill_price FROM trades WHERE position_id = ?", position_id).fetchall()
    expected = sum(f.fill_price if f.side == "sell" else -f.fill_price for f in fills)
    report.check(part, "position closed with exit_reason signal, P/L = sell - buy",
                 bool(closed) and closed[0].realized_pnl == expected and closed[0].exit_reason == "signal",
                 f"{closed[0].exit_reason} {closed[0].realized_pnl} vs {expected}" if closed else "still open")

def catch_up_found(conn, broker, report, since, what):
    """Run one catch-up, as the process does every minute, and check it saved the missed fill"""
    FillStream(broker).catch_up_once()
    conn.commit()
    caught = conn.execute("SELECT COUNT(*) FROM broker_events WHERE event_type = 'catch_up_fill' "
                          "AND received_at >= ?", since).fetchone()[0]
    report.check(2, f"catch-up found the missed {what} fill", caught == 1, f"{caught} catch_up_fill rows")

def full_run(trading_client, data_client):
    report = Report("paper_fill_check")
    broker = AlpacaBroker(trading_client)
    report.note(f"Paper fill check, {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC, {TICKER}")
    if not trading_client.get_clock().is_open:
        sys.exit("The market is closed. Run this while it's open.")
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        sys.exit(f"The account already holds {TICKER} or has open {TICKER} orders. Run with --cleanup first.")

    listener = start_listener(broker)
    report.check(1, "trade-updates stream connected", listener.stream._running)
    conn = get_connection()
    try:
        price = latest_price(data_client, TICKER)
        base = {"strategy": "paper_check", "strategy_id": strategy_id(conn), "ticker": TICKER,
                "ticker_id": get_or_create_ticker(conn, TICKER, date.today()), "holding_type": "day", "price": price}
        conn.commit()

        report.note("\nPart 1: the stream is listening")
        bought = buy(conn, trading_client, broker, base, report, 1)
        position_id = check_buy(conn, report, 1, bought)
        sold = sell(conn, trading_client, broker, base, report, 1, position_id)
        check_sell(conn, report, 1, sold, position_id)

        report.note("\nPart 2: nothing is listening (a restart)")
        listener.stream.stop()
        listener.thread.join(timeout=STOP_WAIT_SECONDS)
        report.check(2, "listener stopped", not listener.thread.is_alive())
        down_since = utc_now()
        report.note(f"      the catch-up asks Alpaca for fills since {catch_up_start(conn, down_since)} UTC")
        bought = buy(conn, trading_client, broker, base, report, 2)
        conn.commit()
        seen = conn.execute("SELECT COUNT(*) FROM broker_events WHERE received_at >= ?", down_since).fetchone()[0]
        report.check(2, "nothing was recorded while not listening", seen == 0, f"{seen} events")
        catch_up_found(conn, broker, report, down_since, "buy")
        position_id = check_buy(conn, report, 2, bought)

        sell_since = utc_now()
        sold = sell(conn, trading_client, broker, base, report, 2, position_id)
        catch_up_found(conn, broker, report, sell_since, "sell")
        check_sell(conn, report, 2, sold, position_id)
        logged = conn.execute("SELECT COUNT(*) FROM bot_events WHERE event_type = 'fill_catch_up' "
                              "AND occurred_at >= ?", down_since).fetchone()[0]
        report.check(2, "each catch-up logged in bot_events", logged == 2, f"{logged} rows")
    except Exception as error:
        report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
    finally:
        conn.close()
        shares, orders = flatten(trading_client, broker, report)
        report.check("end", f"account flat ({TICKER} shares 0, open orders 0)", shares == 0 and orders == 0,
                     f"{shares} shares, {orders} open orders")
        report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks passed")
        report.save()

def dry_run(trading_client):
    """Check the database, the stream and the activities endpoint without placing orders"""
    broker = AlpacaBroker(trading_client)
    conn = get_connection()
    try:
        has_007 = conn.execute("SELECT COL_LENGTH('orders', 'exit_reason')").fetchone()[0] is not None
        print(f"Database noctis_dev ok; migration 007 run: {has_007}")
        since = catch_up_start(conn, utc_now())
        print(f"Catch-up would start from {since} UTC; Alpaca has {len(broker.get_fill_activities(since))} "
              "fills since then")
    finally:
        conn.close()
    listener = start_listener(broker)
    print(f"Trade-updates stream connected: {listener.stream._running}")
    listener.stream.stop()
    print(f"Open SPY orders: {len(open_spy_orders(trading_client))}, SPY held: {spy_shares(trading_client)} "
          "(both must be 0 for the real run)")
    print("Dry run done. Nothing was ordered or written.")

def main():
    parser = argparse.ArgumentParser(description="Paper fill check (SPY only)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="check setup only; no orders")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    if args.dry_run:
        dry_run(trading_client)
    elif args.cleanup:
        shares, orders = flatten(trading_client, AlpacaBroker(trading_client), Report())
        print(f"{TICKER} shares {shares}, open orders {orders}" + ("" if shares or orders else ": account flat"))
    else:
        full_run(trading_client, data_client)

if __name__ == "__main__":
    main()
