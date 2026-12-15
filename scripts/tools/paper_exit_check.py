"""
paper_exit_check.py
Paper check for the fill stream, on the real process (src/fill_stream.py) against noctis_dev; prints PASS / FAIL

restart: kill the process, buy while it's down, restart it, check the startup catch-up finds the fill.
exits: real take-profit and stop-loss legs fill at Alpaca (tight legs on SPY, so it can take a few minutes).
manual: buy and sell outside the bot, check both are recorded under "manual" after the 3 minute wait (about 9 minutes).
A part that can't finish before the close is skipped. The manual part sends 2 real Discord trade messages.
Exit code 0 = everything asked for passed, 1 = a check failed, 3 = none failed but a part wasn't tested (too close to
the close, or no take-profit or stop-loss leg filled in time).

Run from the repo root with the venv active, while the market is open:
    python scripts/tools/paper_exit_check.py [--part all|restart|exits|manual]
    python scripts/tools/paper_exit_check.py --dry-run     # start the process only; no orders
    python scripts/tools/paper_exit_check.py --cleanup     # cancel open SPY orders and sell any SPY
"""

#Standard Library
import argparse
import sys
from datetime import date, datetime, timezone
from decimal import Decimal

#Third Party Libraries
from alpaca.trading.enums import OrderSide

#Local Imports
from paper_helpers import (OUTPUT_DIR, TICKER, Process, Report, cancel_spy_orders, connect_paper, exit_after_cleanup,
                           exit_with, flatten, latest_price, manual_order, open_spy_orders, seconds_to_close,
                           spy_shares, strategy_id, wait_for_fill, wait_rows, wait_until)
from execution import AlpacaBroker, OrderRequest, place_order
from execution.orders import round_to_tick
from storage.connections import get_connection
from storage.watchlist import get_or_create_ticker

CLOSE_MARGIN_SECONDS = 60
EXIT_WAIT_SECONDS = 300
MANUAL_WAIT_SECONDS = 270
RESTART_NEEDS_SECONDS = 180
EXITS_NEED_SECONDS = 120
MANUAL_NEEDS_SECONDS = 600
MAX_EXIT_ROUNDS = 4
TIGHT = Decimal("0.25")
WIDE = Decimal("2.00")
EXIT_REASONS = ("take_profit", "stop_loss")

def place_bracket(conn, broker, base, stop, target, report, part):
    """Place a 1-share bracket buy and wait for Alpaca to fill it; return the OrderResult, None if it didn't fill"""
    result = place_order(OrderRequest(side="buy", quantity=1, stop_price=round_to_tick(stop),
                                      target_price=round_to_tick(target), **base), conn, broker)
    conn.commit()
    filled = wait_for_fill(broker, result.client_order_id) if result.alpaca_order_id else None
    report.check(part, "bracket buy filled at Alpaca", filled is not None and filled.status == "filled",
                 f"{result.client_order_id} @ {filled.filled_price if filled else result.reject_reason}, "
                 f"stop {round_to_tick(stop)}, target {round_to_tick(target)}")
    return result if filled is not None and filled.status == "filled" else None

def check_order_price(conn, report, part, order_id, trade):
    saved = conn.execute("SELECT filled_price FROM orders WHERE order_id = ?", order_id).fetchone()[0]
    report.check(part, "orders.filled_price matches the trade", saved == trade.fill_price,
                 f"{saved} vs {trade.fill_price}")

def check_entry(conn, report, part, order_id):
    """Check the buy's one trade, its position and its linked legs; return the position_id, None if it's missing"""
    trades = wait_rows(conn, "SELECT * FROM trades WHERE order_id = ?", order_id)
    report.check(part, "buy fill saved as one trade", len(trades) == 1,
                 f"{trades[0].quantity} @ {trades[0].fill_price}" if trades else "none")
    if not trades:
        return None
    check_order_price(conn, report, part, order_id, trades[0])
    position_id = trades[0].position_id
    legs = wait_rows(conn, "SELECT exit_reason FROM orders WHERE parent_order_id = ? AND position_id = ?",
                     (order_id, position_id), count=2)
    report.check(part, "position opened and both legs linked to it",
                 sorted(leg.exit_reason for leg in legs) == sorted(EXIT_REASONS), f"position {position_id}")
    return position_id

def check_closed(conn, report, part, position_id, reason):
    """Check the position closed for this reason with P/L = money from sells - money for buys"""
    closed = wait_rows(conn, "SELECT * FROM positions WHERE position_id = ? AND [status] = 'closed'", position_id)
    fills = conn.execute("SELECT side, quantity, fill_price FROM trades WHERE position_id = ?", position_id).fetchall()
    expected = sum(f.quantity * f.fill_price * (1 if f.side == "sell" else -1) for f in fills)
    report.check(part, f"position closed with exit_reason {reason}, P/L = sell - buy",
                 bool(closed) and closed[0].exit_reason == reason and closed[0].realized_pnl == expected,
                 f"{closed[0].exit_reason} {closed[0].realized_pnl} vs {expected}" if closed else "still open")

def sell_with_place_order(conn, trading_client, broker, base, position_id):
    """Cancel the legs and sell what's held, as the exits module does; return the OrderResult, None if a leg already sold it"""
    cancel_spy_orders(trading_client, broker, Report())
    if not spy_shares(trading_client):
        return None
    result = place_order(OrderRequest(side="sell", quantity=1, exit_reason="signal", position_id=position_id, **base),
                         conn, broker)
    conn.commit()
    wait_until(lambda: not spy_shares(trading_client))
    return result

def restart_part(conn, trading_client, broker, base, process, report):
    report.note("\nRestart: the process dies, a fill happens, the process comes back")
    process.kill()
    report.check("restart", "process killed", not process.alive())
    price = base["price"]
    bought = place_bracket(conn, broker, base, price * Decimal("0.98"), price * Decimal("1.04"), report, "restart")
    if bought is None:
        return
    conn.commit()
    missed = conn.execute("SELECT COUNT(*) FROM trades WHERE order_id = ?", bought.order_id).fetchone()[0]
    report.check("restart", "nothing recorded while the process was down", missed == 0, f"{missed} trades")

    process.start("restart")
    caught = wait_rows(conn, "SELECT 1 FROM broker_events WHERE event_type = 'catch_up_fill' AND alpaca_order_id = ?",
                       bought.alpaca_order_id, 30)
    report.check("restart", "startup catch-up found the missed fill", bool(caught))
    position_id = check_entry(conn, report, "restart", bought.order_id)
    if position_id is None:
        return

    sold = sell_with_place_order(conn, trading_client, broker, base, position_id)
    if sold is None:
        report.note("      a leg sold the shares first; the stream check on the sell was not run")
        return
    streamed = wait_rows(conn, "SELECT 1 FROM broker_events WHERE event_type = 'fill' AND alpaca_order_id = ?",
                         sold.alpaca_order_id, 30)
    report.check("restart", "the restarted process's stream saw the sell", bool(streamed))
    check_closed(conn, report, "restart", position_id, "signal")
    count = wait_rows(conn, "SELECT trade_id FROM trades WHERE position_id = ?", position_id, count=2)
    report.check("restart", "each fill saved once", len(count) == 2, f"{len(count)} trades")

def exit_round(conn, trading_client, data_client, broker, base, aim, report):
    """Buy with tight legs, the other leg wide once only aim is missing; return the exit_reason of a leg that filled"""
    price = latest_price(data_client, TICKER)
    round_base = {**base, "price": price}
    if aim is None:
        stop, target = price - TIGHT, price + TIGHT
    else:
        stop, target = (price - WIDE, price + TIGHT) if aim == "take_profit" else (price - TIGHT, price + WIDE)
    bought = place_bracket(conn, broker, round_base, stop, target, report, "exits")
    if bought is None:
        return None
    position_id = check_entry(conn, report, "exits", bought.order_id)
    if position_id is None:
        return None

    wait = min(EXIT_WAIT_SECONDS, seconds_to_close(trading_client) - CLOSE_MARGIN_SECONDS)
    closed = wait_rows(conn, "SELECT exit_reason FROM positions WHERE position_id = ? AND [status] = 'closed'",
                       position_id, max(wait, 1))
    if not closed:
        sold = sell_with_place_order(conn, trading_client, broker, round_base, position_id)
        if sold is not None:
            report.note(f"      the price didn't reach a leg in {int(wait)} s; sold it instead")
            check_closed(conn, report, "exits", position_id, "signal")
            return None
        closed = wait_rows(conn, "SELECT exit_reason FROM positions WHERE position_id = ? AND [status] = 'closed'",
                           position_id)
        if not closed:
            report.check("exits", "position closed after a leg filled", False, f"position {position_id} still open")
            return None

    reason = closed[0].exit_reason
    leg_type = {"take_profit": "limit", "stop_loss": "stop"}.get(reason)
    report.check("exits", "the position closed through a leg", leg_type is not None, f"exit_reason {reason}")
    if leg_type is None:
        return None
    legs = wait_rows(conn, "SELECT order_id, order_type, [status], exit_reason FROM orders WHERE parent_order_id = ? "
                           "AND [status] IN ('filled', 'canceled')", bought.order_id, 30, count=2)
    by_type = {leg.order_type: leg for leg in legs}
    other = "stop" if leg_type == "limit" else "limit"
    report.check("exits", f"{reason} leg saved as filled, the other as canceled",
                 leg_type in by_type and by_type[leg_type].status == "filled"
                 and other in by_type and by_type[other].status == "canceled",
                 ", ".join(f"{leg.order_type} {leg.status}" for leg in legs))
    trades = conn.execute("SELECT * FROM trades WHERE position_id = ? AND side = 'sell'", position_id).fetchall()
    report.check("exits", f"one sell trade saved, on the leg, with exit_reason {reason}",
                 len(trades) == 1 and trades[0].exit_reason == reason and leg_type in by_type
                 and trades[0].order_id == by_type[leg_type].order_id,
                 f"{trades[0].quantity} @ {trades[0].fill_price}" if trades else "none")
    if trades and leg_type in by_type:
        check_order_price(conn, report, "exits", by_type[leg_type].order_id, trades[0])
    check_closed(conn, report, "exits", position_id, reason)
    return reason

def exits_part(conn, trading_client, data_client, broker, base, report):
    report.note("\nExits: real stop-loss and take-profit legs fill at Alpaca")
    seen = set()
    for _ in range(MAX_EXIT_ROUNDS):
        missing = [reason for reason in EXIT_REASONS if reason not in seen]
        if not missing or seconds_to_close(trading_client) < EXITS_NEED_SECONDS:
            break
        aim = missing[0] if len(missing) == 1 else None
        reason = exit_round(conn, trading_client, data_client, broker, base, aim, report)
        if reason in EXIT_REASONS:
            seen.add(reason)
    return [reason for reason in EXIT_REASONS if reason not in seen]

def manual_trade_rows(conn, alpaca_order_id, seconds):
    return wait_rows(conn, "SELECT t.*, s.strategy, o.exit_reason AS order_exit_reason FROM trades t "
                           "JOIN orders o ON o.order_id = t.order_id JOIN strategies s ON s.strategy_id = o.strategy_id "
                           "WHERE o.alpaca_order_id = ?", alpaca_order_id, seconds)

def manual_part(conn, trading_client, report):
    report.note("\nManual: buy and sell outside the bot (about 9 minutes)")
    bought = manual_order(trading_client, OrderSide.BUY)
    wait_until(lambda: spy_shares(trading_client) == 1)
    report.check("manual", "manual buy filled at Alpaca", spy_shares(trading_client) == 1, bought)
    raw = wait_rows(conn, "SELECT 1 FROM broker_events WHERE event_type = 'fill' AND alpaca_order_id = ?", bought, 15)
    early = manual_trade_rows(conn, bought, 1)
    report.check("manual", "fill saved raw and waiting, with no trade yet", bool(raw) and not early)

    trades = manual_trade_rows(conn, bought, MANUAL_WAIT_SECONDS)
    report.check("manual", "buy recorded under the manual strategy after the wait",
                 len(trades) == 1 and trades[0].strategy == "manual",
                 f"{trades[0].strategy}, {trades[0].quantity} @ {trades[0].fill_price}" if trades else "none")
    if not trades:
        return
    position_id = trades[0].position_id
    position = conn.execute("SELECT p.[status], s.strategy FROM positions p JOIN strategies s "
                            "ON s.strategy_id = p.strategy_id WHERE p.position_id = ?", position_id).fetchone()
    report.check("manual", "manual position opened", tuple(position) == ("open", "manual"), f"position {position_id}")

    sold = manual_order(trading_client, OrderSide.SELL)
    wait_until(lambda: not spy_shares(trading_client))
    report.check("manual", "manual sell filled at Alpaca", not spy_shares(trading_client), sold)
    trades = manual_trade_rows(conn, sold, MANUAL_WAIT_SECONDS)
    report.check("manual", "sell recorded against the manual position",
                 len(trades) == 1 and trades[0].position_id == position_id and trades[0].exit_reason == "manual",
                 f"position {trades[0].position_id}, {trades[0].exit_reason}" if trades else "none")
    check_closed(conn, report, "manual", position_id, "manual")

def full_run(trading_client, data_client, part):
    report = Report("paper_exit_check")
    broker = AlpacaBroker(trading_client)
    report.note(f"Paper exit check, {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC, {TICKER}")
    if not seconds_to_close(trading_client):
        sys.exit("The market is closed. Run this while it's open.")
    if spy_shares(trading_client) or open_spy_orders(trading_client):
        sys.exit(f"The account already holds {TICKER} or has open {TICKER} orders. Run with --cleanup first.")

    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / f"fill_stream_output_{datetime.now():%Y%m%d_%H%M%S}.txt"
    conn = get_connection()
    process = Process(conn, report, output_path)
    not_tested = []
    try:
        base = {"strategy": "paper_check", "strategy_id": strategy_id(conn), "ticker": TICKER,
                "ticker_id": get_or_create_ticker(conn, TICKER, date.today()), "holding_type": "day",
                "price": latest_price(data_client, TICKER)}
        conn.commit()
        process.start("start")

        if part in ("all", "restart"):
            if seconds_to_close(trading_client) >= RESTART_NEEDS_SECONDS:
                restart_part(conn, trading_client, broker, base, process, report)
            else:
                not_tested.append("restart")
        if part in ("all", "exits"):
            not_tested += exits_part(conn, trading_client, data_client, broker, base, report)
        if part in ("all", "manual"):
            if seconds_to_close(trading_client) >= MANUAL_NEEDS_SECONDS:
                manual_part(conn, trading_client, report)
            else:
                not_tested.append("manual")
        report.check("end", "the process stayed up through the run", process.alive())
    except Exception as error:
        report.check("!", "check crashed", False, f"{type(error).__name__}: {error}")
    finally:
        process.kill()
        shares, orders = flatten(trading_client, broker, report)
        report.check("end", f"account flat ({TICKER} shares 0, open orders 0)", shares == 0 and orders == 0,
                     f"{shares} shares, {orders} open orders")
        conn.commit()
        still_open = conn.execute("SELECT COUNT(*) FROM positions WHERE [status] = 'open'").fetchone()[0]
        report.check("end", "no open positions left in noctis_dev", still_open == 0, f"{still_open} open")
        conn.close()
        if not_tested:
            report.note(f"\nNot tested this run: {', '.join(not_tested)} (re-run with --part)")
        report.note(f"\n{report.failures} failed" if report.failures else "\nAll checks that ran passed")
        if report.failures:
            report.note(f"Process output: {output_path}")
        elif output_path.exists():
            output_path.unlink()
        report.save()
    return report.failures, not_tested

def dry_run(trading_client):
    """Start the real process for a few seconds without placing orders"""
    OUTPUT_DIR.mkdir(exist_ok=True)
    output_path = OUTPUT_DIR / f"fill_stream_output_{datetime.now():%Y%m%d_%H%M%S}.txt"
    report = Report("paper_exit_check")
    conn = get_connection()
    process = Process(conn, report, output_path)
    try:
        process.start("dry run")
    finally:
        process.kill()
        conn.close()
    print(output_path.read_text(encoding="utf-8")[-500:] or "The process printed nothing.")
    output_path.unlink()
    print(f"Open SPY orders: {len(open_spy_orders(trading_client))}, SPY held: {spy_shares(trading_client)} "
          f"(both must be 0 for the real run). Seconds to the close: {int(seconds_to_close(trading_client))}")
    print("Dry run done. Nothing was ordered. The process ran its startup catch-up on noctis_dev, so it may have "
          "recorded fills still waiting there.")

def main():
    parser = argparse.ArgumentParser(description="Paper exit check (SPY only)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="start the process only; no orders")
    group.add_argument("--cleanup", action="store_true", help="cancel open SPY orders and sell any SPY position")
    parser.add_argument("--part", choices=["all", "restart", "exits", "manual"], default="all", help="what to run")
    args = parser.parse_args()

    trading_client, data_client = connect_paper()
    if args.dry_run:
        dry_run(trading_client)
    elif args.cleanup:
        exit_after_cleanup(trading_client)
    else:
        exit_with(*full_run(trading_client, data_client, args.part))

if __name__ == "__main__":
    main()
