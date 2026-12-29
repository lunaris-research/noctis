"""
test_fill_handler.py
Integration tests for fills.handler: how each Alpaca update changes orders, trades and positions
"""

#Standard Library
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from fill_samples import (FILLED_AT, NOW, CommitCounter, StatementLog, add_bracket, add_legs, add_sell, add_strategy,
                          fill, leg_ids, order, positions, status_event, trades)
from fills.handler import handle_update, process_update
from storage.exits import save_close_start
from storage.orders import save_rejection

@pytest.fixture
def strategy_id(bot_conn):
    """Return a new strategy's id"""
    return add_strategy(bot_conn)

def open_position(conn, strategy_id, quantity=10, price="5.00"):
    """Fill a bracket buy completely and return (order ids, position_id)"""
    ids = add_bracket(conn, strategy_id, quantity=quantity)
    handle_update(conn, fill("alpaca-buy-1", quantity, Decimal(price), "exec-buy-1", quantity=quantity), NOW)
    return ids, order(conn, ids["buy"]).position_id

def test_buy_fill_opens_a_position_for_its_strategy(bot_conn, strategy_id):
    """Open one position owned by the order's strategy, sized and priced by the fill"""
    add_bracket(bot_conn, strategy_id)

    result = handle_update(bot_conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    position, = positions(bot_conn)
    assert result.outcome == "handled"
    assert (position.strategy_id, position.status, position.entry_quantity, position.avg_entry_price) == \
           (strategy_id, "open", 10, Decimal("5.01"))
    assert (position.time_frame, position.holding_type, position.opened_at) == ("15Min", "day", FILLED_AT)

def test_buy_fill_saves_one_trade(bot_conn, strategy_id):
    """Save the fill as a buy trade with Alpaca's fill ID, linked to the order and position"""
    ids = add_bracket(bot_conn, strategy_id)

    handle_update(bot_conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    trade, = trades(bot_conn)
    assert (trade.alpaca_fill_id, trade.side, trade.quantity, trade.fill_price, trade.exit_reason) == \
           ("exec-buy-1", "buy", 10, Decimal("5.01"), None)
    assert (trade.order_id, trade.position_id, trade.filled_at) == (ids["buy"], positions(bot_conn)[0].position_id,
                                                                    FILLED_AT)

def test_buy_fill_updates_the_order_and_links_it_and_its_legs(bot_conn, strategy_id):
    """Mark the buy filled and link the buy and both legs to the new position"""
    ids = add_bracket(bot_conn, strategy_id)

    handle_update(bot_conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    position_id = positions(bot_conn)[0].position_id
    buy = order(bot_conn, ids["buy"])
    assert (buy.status, buy.filled_quantity, buy.filled_price) == ("filled", 10, Decimal("5.01"))
    assert [order(bot_conn, ids[key]).position_id for key in ("buy", "target", "stop")] == [position_id] * 3

def test_partial_fills_build_one_position_with_a_weighted_average(bot_conn, strategy_id):
    """Add a second partial fill to the same position: 4 @ 5.00 + 6 @ 5.10 = 10 @ 5.06"""
    add_bracket(bot_conn, strategy_id)

    handle_update(bot_conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-1", filled=4), NOW)
    handle_update(bot_conn, fill("alpaca-buy-1", 6, Decimal("5.10"), "exec-2", filled=10, average="5.06"), NOW)

    position, = positions(bot_conn)
    assert (position.entry_quantity, position.avg_entry_price) == (10, Decimal("5.06"))
    assert [t.quantity for t in trades(bot_conn)] == [4, 6]

def test_buy_matched_by_client_order_id_before_its_alpaca_id_is_saved(bot_conn, strategy_id):
    """Find the buy by client_order_id when Alpaca's ID isn't saved yet, and save it"""
    ids = add_bracket(bot_conn, strategy_id, legs=False)
    bot_conn.execute("UPDATE orders SET alpaca_order_id = NULL, [status] = 'submitting' WHERE order_id = ?",
                     ids["buy"])

    handle_update(bot_conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1",
                                 client_order_id="momentum-AAPL-buy-1"), NOW)

    assert (order(bot_conn, ids["buy"]).alpaca_order_id, order(bot_conn, ids["buy"]).status) == \
           ("alpaca-buy-1", "filled")

def test_leg_saved_after_the_buy_filled_copies_the_position_on_its_next_event(bot_conn, strategy_id):
    """Link a leg saved after the fill when the leg's own event arrives"""
    ids = add_bracket(bot_conn, strategy_id, legs=False)
    handle_update(bot_conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)
    add_legs(bot_conn, strategy_id, ids["buy"])
    target = leg_ids(bot_conn, ids["buy"])["target"]

    handle_update(bot_conn, status_event("new", "alpaca-limit-1", order_type="limit"), NOW)

    assert order(bot_conn, target).position_id == order(bot_conn, ids["buy"]).position_id

def test_stop_fill_closes_the_position_with_its_reason_and_pnl(bot_conn, strategy_id):
    """Close the position when the stop leg sells every share: 10 x (4.90 - 5.00) = -1.00"""
    ids, position_id = open_position(bot_conn, strategy_id)

    result = handle_update(bot_conn, fill("alpaca-stop-1", 10, Decimal("4.90"), "exec-stop-1", side="sell",
                                          order_type="stop"), NOW)

    position, = positions(bot_conn)
    assert result.outcome == "handled"
    assert (position.status, position.closed_at, position.exit_reason, position.realized_pnl) == \
           ("closed", FILLED_AT, "stop_loss", Decimal("-1.0000"))
    assert (trades(bot_conn)[-1].side, trades(bot_conn)[-1].exit_reason) == ("sell", "stop_loss")

def test_target_fill_is_a_take_profit(bot_conn, strategy_id):
    """Use the target leg's saved reason, take_profit"""
    open_position(bot_conn, strategy_id)

    handle_update(bot_conn, fill("alpaca-limit-1", 10, Decimal("5.20"), "exec-target-1", side="sell",
                                 order_type="limit"), NOW)

    assert (positions(bot_conn)[0].exit_reason, positions(bot_conn)[0].realized_pnl) == \
           ("take_profit", Decimal("2.0000"))

def test_partial_sell_leaves_the_position_open(bot_conn, strategy_id):
    """Keep the position open while shares are left"""
    _, position_id = open_position(bot_conn, strategy_id)
    add_sell(bot_conn, strategy_id, position_id, exit_reason="signal")

    handle_update(bot_conn, fill("alpaca-sell-1", 4, Decimal("5.10"), "exec-sell-1", filled=4, side="sell"), NOW)

    position, = positions(bot_conn)
    assert (position.status, position.exit_reason, position.realized_pnl) == ("open", None, None)

def sell_before_the_last_buy_fill(conn, strategy_id, sold):
    """Fill 4 of a buy of 10, sell this many, then handle the buy's other 6; return the late fill's result"""
    ids = add_bracket(conn, strategy_id)
    handle_update(conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-buy-1", filled=4), NOW)
    add_sell(conn, strategy_id, order(conn, ids["buy"]).position_id, quantity=sold, exit_reason="signal")
    handle_update(conn, fill("alpaca-sell-1", sold, Decimal("5.10"), "exec-sell-1", side="sell", quantity=sold), NOW)
    return handle_update(conn, fill("alpaca-buy-1", 6, Decimal("5.00"), "exec-buy-2", filled=10), NOW)

def test_buy_fill_handled_after_the_sell_of_its_shares_closes_the_position(bot_conn, strategy_id):
    """Close the position when the buy fill that arrives last brings it to 0 shares: 10 x (5.10 - 5.00) = 1.00"""
    sell_before_the_last_buy_fill(bot_conn, strategy_id, sold=10)

    position, = positions(bot_conn)
    assert (position.status, position.exit_reason, position.closed_at, position.realized_pnl) == \
           ("closed", "signal", FILLED_AT, Decimal("1.0000"))

def test_late_buy_fill_reopens_the_position_its_shares_belong_to(bot_conn, strategy_id):
    """Open a closed position again when a late buy fill leaves it holding shares, and say so"""
    result = sell_before_the_last_buy_fill(bot_conn, strategy_id, sold=4)

    position, = positions(bot_conn)
    assert (position.status, position.closed_at, position.exit_reason, position.realized_pnl, position.entry_quantity) \
           == ("open", None, None, None, 10)
    (kind, message, _), = result.alerts
    assert kind == "critical" and "open again with 6 shares" in message
    assert "sells them when it next closes the position" in message

def test_reopened_position_with_a_started_close_says_the_bot_sells_it_next(bot_conn, strategy_id):
    """Start the saved close's clock again when its position reopens, and say the next cycle sells the rest"""
    ids = add_bracket(bot_conn, strategy_id)
    handle_update(bot_conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-buy-1", filled=4), NOW)
    position_id = order(bot_conn, ids["buy"]).position_id
    save_close_start(bot_conn, position_id, FILLED_AT, "signal", None)
    add_sell(bot_conn, strategy_id, position_id, quantity=4, exit_reason="signal")
    handle_update(bot_conn, fill("alpaca-sell-1", 4, Decimal("5.10"), "exec-sell-1", side="sell", quantity=4), NOW)

    result = handle_update(bot_conn, fill("alpaca-buy-1", 6, Decimal("5.00"), "exec-buy-2", filled=10), NOW)

    position, = positions(bot_conn)
    assert (position.status, position.closing_started_at, position.closing_reason) == ("open", NOW, "signal")
    assert "sells them in its next cycle while the market is open" in result.alerts[0].message

def test_position_is_locked_before_its_sell_is_saved(bot_conn, strategy_id):
    """Lock the position row before the sell's trade, so a buy fill handled at the same moment is counted too"""
    _, position_id = open_position(bot_conn, strategy_id)
    add_sell(bot_conn, strategy_id, position_id)
    log = StatementLog(bot_conn)

    handle_update(log, fill("alpaca-sell-1", 10, Decimal("5.05"), "exec-sell-1", side="sell"), NOW)

    locked = next(i for i, sql in enumerate(log.statements) if "FROM positions WITH (UPDLOCK" in sql)
    saved = next(i for i, sql in enumerate(log.statements) if sql.startswith("INSERT INTO trades"))
    assert locked < saved

def test_position_is_locked_before_a_later_buy_fill_is_saved(bot_conn, strategy_id):
    """Update the position row before a later buy fill's trade, so a sell handled at the same moment waits for it"""
    add_bracket(bot_conn, strategy_id)
    handle_update(bot_conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-1", filled=4), NOW)
    log = StatementLog(bot_conn)

    handle_update(log, fill("alpaca-buy-1", 6, Decimal("5.00"), "exec-2", filled=10), NOW)

    changed = next(i for i, sql in enumerate(log.statements) if sql.startswith("UPDATE positions"))
    saved = next(i for i, sql in enumerate(log.statements) if sql.startswith("INSERT INTO trades"))
    assert changed < saved

def test_manual_dollar_order_records_every_fill(bot_conn):
    """Record each fill of an order made in dollars, which has no share quantity: 2 + 3 = 5 shares"""
    conn = CommitCounter(bot_conn)
    first = replace(fill("alpaca-dashboard-1", 2, Decimal("5.00"), "exec-1", filled=2), requested_quantity=None)
    second = replace(fill("alpaca-dashboard-1", 3, Decimal("5.00"), "exec-2", filled=5), requested_quantity=None)

    results = [process_update(conn, update, NOW) for update in (first, second)]

    saved = conn.execute("SELECT requested_quantity, filled_quantity FROM orders").fetchone()
    assert ([result.outcome for result in results], tuple(saved)) == (["handled", "handled"], (5, 5))
    assert (positions(conn)[0].entry_quantity, len(trades(conn))) == (5, 2)

def test_manual_order_first_seen_at_its_last_fill_is_saved_whole(bot_conn):
    """Save a manual order whose first fill to arrive already counts shares of an earlier one"""
    update = replace(fill("alpaca-dashboard-1", 2, Decimal("5.00"), "exec-2", filled=5), requested_quantity=None)

    result = process_update(CommitCounter(bot_conn), update, NOW)

    saved = bot_conn.execute("SELECT requested_quantity, filled_quantity FROM orders").fetchone()
    assert (result.outcome, tuple(saved)) == ("handled", (5, 5))

def test_bot_order_keeps_the_quantity_it_asked_for(bot_conn, strategy_id):
    """Refuse more filled shares than a bot order asked for, loudly, instead of changing what was asked"""
    ids = add_bracket(bot_conn, strategy_id)

    with pytest.raises(pyodbc.IntegrityError, match="ck_orders_filled_quantity"):
        handle_update(bot_conn, fill("alpaca-buy-1", 11, Decimal("5.00"), "exec-1", quantity=11), NOW)

    assert ids["buy"]

def test_fractional_fill_records_its_whole_shares_and_alerts(bot_conn):
    """Record 1 of a 1.5-share fill made by hand and say what was cut"""
    update = fill("alpaca-dashboard-1", Decimal("1.5"), Decimal("5.00"), "exec-1", quantity=Decimal("1.5"))

    result = process_update(CommitCounter(bot_conn), update, NOW)

    assert (result.outcome, trades(bot_conn)[0].quantity) == ("handled", 1)
    assert [a.kind for a in result.alerts if "A buy fill of 1.5 AAPL is recorded as 1 " in a.message] == ["critical"]

@pytest.mark.parametrize("side", ["buy", "sell"])
def test_part_shares_of_one_order_add_up_to_whole_ones(bot_conn, strategy_id, side):
    """Record 1 share when an order's two fills of 0.75 reach 1.5, keeping the first raw"""
    if side == "sell":
        open_position(bot_conn, strategy_id)
    conn, before = CommitCounter(bot_conn), len(trades(bot_conn))
    halves = [fill("alpaca-dashboard-1", Decimal("0.75"), Decimal("5.00"), f"exec-{number}", side=side,
                   quantity=Decimal("1.5"), filled=filled)
              for number, filled in ((1, Decimal("0.75")), (2, Decimal("1.5")))]

    results = [process_update(conn, update, NOW) for update in halves]

    (saved,) = trades(conn)[before:]
    assert ([result.outcome for result in results], saved.quantity, saved.side) == (["untracked", "handled"], 1, side)
    assert [a for a in results[1].alerts if f"A {side} fill of 0.75 AAPL is recorded as 1 " in a.message]

def test_fill_below_one_share_is_kept_raw_only_and_alerted_once(bot_conn):
    """Keep half a share raw, with its ticker, instead of failing on it every minute"""
    conn = CommitCounter(bot_conn)
    update = fill("alpaca-dashboard-1", Decimal("0.5"), Decimal("5.00"), "exec-1", quantity=Decimal("0.5"))

    first, again = process_update(conn, update, NOW), process_update(conn, update, NOW)

    assert (first.outcome, trades(conn), raw_events(conn)[0]) == \
           ("untracked", [], ("untracked_fill", "AAPL", "alpaca-dashboard-1"))
    assert "0.5 AAPL" in first.alerts[0].message and "whole shares" in first.alerts[0].message
    assert again.alerts == []

def test_exit_sell_uses_the_orders_exit_reason(bot_conn, strategy_id):
    """Close with the reason exits saved on the sell order"""
    _, position_id = open_position(bot_conn, strategy_id)
    add_sell(bot_conn, strategy_id, position_id, exit_reason="end_of_day")

    handle_update(bot_conn, fill("alpaca-sell-1", 10, Decimal("5.05"), "exec-sell-1", side="sell"), NOW)

    assert (positions(bot_conn)[0].exit_reason, positions(bot_conn)[0].realized_pnl) == \
           ("end_of_day", Decimal("0.5000"))

def test_same_fill_twice_is_saved_once(bot_conn, strategy_id):
    """Treat a fill already saved as a duplicate: no second trade, no extra shares"""
    add_bracket(bot_conn, strategy_id)
    first = fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1")
    handle_update(bot_conn, first, NOW)

    result = handle_update(bot_conn, first, NOW)

    assert result.outcome == "duplicate"
    assert (len(trades(bot_conn)), positions(bot_conn)[0].entry_quantity) == (1, 10)

def test_fill_for_an_unknown_order_waits_at_first(bot_conn):
    """Wait for the order row to be saved instead of calling it manual right away"""
    recent = FILLED_AT + timedelta(seconds=30)

    result = handle_update(bot_conn, fill("alpaca-not-saved-yet", 10, Decimal("5.01"), "exec-1"), recent)

    assert (result.outcome, trades(bot_conn), positions(bot_conn)) == ("waiting", [], [])

def test_non_fill_event_for_an_unknown_order_changes_nothing(bot_conn):
    """Ignore a status event for an order the bot has no row for"""

    result = handle_update(bot_conn, status_event("new", "alpaca-unknown"), NOW)

    assert result.outcome == "no_order"

def test_old_unknown_fill_is_recorded_as_a_manual_trade(bot_conn):
    """Record a fill nobody claimed after the wait under the manual strategy, with its own position"""

    result = handle_update(bot_conn, fill("alpaca-dashboard-1", 3, Decimal("5.01"), "exec-manual-1",
                                          quantity=3), NOW)

    position, = positions(bot_conn)
    manual_order = bot_conn.execute("SELECT o.*, s.strategy FROM orders o JOIN strategies s "
                                    "ON s.strategy_id = o.strategy_id WHERE alpaca_order_id = ?",
                                    "alpaca-dashboard-1").fetchone()
    assert (result.outcome, manual_order.strategy, manual_order.status, manual_order.position_id) == \
           ("handled", "manual", "filled", position.position_id)
    assert (position.entry_quantity, position.holding_type, position.time_frame) == (3, "swing", "none")
    assert result.alerts == [("trades", "Manual trade recorded: buy 3 AAPL @ 5.01 (alpaca-dashboard-1)", "swing")]

def test_manual_sell_closes_the_oldest_bot_position_as_manual(bot_conn, strategy_id):
    """Take a dashboard 'Close position' from the bot's oldest open position, with exit_reason manual"""
    open_position(bot_conn, strategy_id)

    handle_update(bot_conn, fill("alpaca-dashboard-sell", 10, Decimal("5.03"), "exec-manual-sell", side="sell"),
                  NOW)

    position, = positions(bot_conn)
    assert (position.status, position.exit_reason, position.realized_pnl) == ("closed", "manual", Decimal("0.3000"))

def test_ticker_positions_are_locked_before_a_manual_sell_picks_one(bot_conn, strategy_id):
    """Lock the ticker's open positions before counting their shares, so a fill another process is saving is counted"""
    open_position(bot_conn, strategy_id)
    log = StatementLog(bot_conn)

    handle_update(log, fill("alpaca-dashboard-sell", 10, Decimal("5.03"), "exec-manual-sell", side="sell"), NOW)

    locked = next(i for i, sql in enumerate(log.statements)
                  if sql.startswith("SELECT p.position_id FROM positions p WITH (UPDLOCK"))
    counted = next(i for i, sql in enumerate(log.statements) if sql.startswith("SELECT p.position_id, s.strategy"))
    assert locked < counted

def test_manual_sell_spanning_two_positions_is_not_recorded(bot_conn, strategy_id):
    """Alert instead of guessing when one manual sell is bigger than the position it would come from"""
    open_position(bot_conn, strategy_id, quantity=5)

    result = handle_update(bot_conn, fill("alpaca-dashboard-sell", 8, Decimal("5.03"), "exec-manual-sell",
                                          side="sell", quantity=8), NOW)

    assert result.outcome == "unresolved"
    assert [t.side for t in trades(bot_conn)] == ["buy"]
    assert any(channel == "critical" and text.endswith("spans positions. Not recorded as a trade; fix by hand. Buys "
                                                       "stay blocked until the share counts match.")
               for channel, text, _ in result.alerts)

def test_bot_sell_without_an_exit_reason_is_not_recorded(bot_conn, strategy_id):
    """Alert instead of closing a position with no reason (a sell saved before migration 007)"""
    _, position_id = open_position(bot_conn, strategy_id)
    sell_id = add_sell(bot_conn, strategy_id, position_id)
    bot_conn.execute("UPDATE orders SET exit_reason = NULL WHERE order_id = ?", sell_id)

    result = handle_update(bot_conn, fill("alpaca-sell-1", 10, Decimal("5.05"), "exec-sell-1", side="sell"), NOW)

    assert (result.outcome, positions(bot_conn)[0].status) == ("unresolved", "open")
    assert "no exit_reason" in result.alerts[0][1]

def test_final_status_is_never_moved_back(bot_conn, strategy_id):
    """Keep a filled order filled when an older 'new' event arrives late"""
    ids, _ = open_position(bot_conn, strategy_id)

    handle_update(bot_conn, status_event("new", "alpaca-buy-1", side="buy", order_type="market"), NOW)

    buy = order(bot_conn, ids["buy"])
    assert (buy.status, buy.filled_quantity, buy.filled_price) == ("filled", 10, Decimal("5.00"))

def test_sibling_cancel_is_saved_without_an_alert(bot_conn, strategy_id):
    """Save the target leg's cancel after the stop filled, quietly"""
    ids, _ = open_position(bot_conn, strategy_id)

    result = handle_update(bot_conn, status_event("canceled", "alpaca-limit-1", order_type="limit"), NOW)

    assert (order(bot_conn, ids["target"]).status, result.alerts) == ("canceled", [])

def test_leg_expiring_on_an_open_position_alerts(bot_conn, strategy_id):
    """Alert when a stop expires while its position is still open (no stop overnight)"""
    open_position(bot_conn, strategy_id)

    result = handle_update(bot_conn, status_event("expired", "alpaca-stop-1"), NOW)

    assert result.alerts[0][0] == "critical" and "no stop" in result.alerts[0][1]

def test_target_leg_expiring_on_an_open_position_says_the_target_is_gone(bot_conn, strategy_id):
    """Say the target is gone, not the stop, when the expired leg is the target"""
    open_position(bot_conn, strategy_id)

    result = handle_update(bot_conn, status_event("expired", "alpaca-limit-1", order_type="limit"), NOW)

    assert result.alerts[0][1].endswith("expired while the position is still open: it has no target at Alpaca now.")

def test_stop_limit_leg_expiring_on_an_open_position_says_the_stop_is_gone(bot_conn, strategy_id):
    """Say the stop is gone for any leg that isn't the limit target, such as a stop-limit"""
    ids, _ = open_position(bot_conn, strategy_id)
    bot_conn.execute("UPDATE orders SET order_type = 'stop_limit' WHERE order_id = ?", ids["stop"])

    result = handle_update(bot_conn, status_event("expired", "alpaca-stop-1", order_type="stop_limit"), NOW)

    assert result.alerts[0][1].endswith("expired while the position is still open: it has no stop at Alpaca now.")

def test_late_rejection_saves_a_reason_and_alerts(bot_conn, strategy_id):
    """Mark an accepted order rejected with a reason and alert"""
    ids = add_bracket(bot_conn, strategy_id)

    result = handle_update(bot_conn, status_event("rejected", "alpaca-buy-1", side="buy", order_type="market"), NOW)

    assert (order(bot_conn, ids["buy"]).status, bool(order(bot_conn, ids["buy"]).reject_reason)) == ("rejected", True)
    assert result.alerts[0][0] == "critical"

def test_late_rejection_never_replaces_the_real_reason(bot_conn, strategy_id):
    """Keep Alpaca's own reason and stay quiet when the stream reports a rejection already saved and alerted"""
    ids = add_bracket(bot_conn, strategy_id)
    bot_conn.execute("UPDATE orders SET [status] = 'submitting' WHERE order_id = ?", ids["buy"])
    save_rejection(bot_conn, ids["buy"], "insufficient buying power")

    result = handle_update(bot_conn, status_event("rejected", "alpaca-buy-1", side="buy", order_type="market"), NOW)

    assert (order(bot_conn, ids["buy"]).reject_reason, result.alerts) == ("insufficient buying power", [])

def test_late_rejection_of_a_finished_order_is_never_alerted(bot_conn, strategy_id):
    """Say nothing about a rejection of an order that already filled: nothing changed"""
    ids, _ = open_position(bot_conn, strategy_id)

    result = handle_update(bot_conn, status_event("rejected", "alpaca-buy-1", side="buy", order_type="market"), NOW)

    assert (order(bot_conn, ids["buy"]).status, order(bot_conn, ids["buy"]).reject_reason, result.alerts) == (
        "filled", None, [])

def test_older_status_never_replaces_a_partly_filled_one(bot_conn, strategy_id):
    """Keep partially_filled when an "accepted" from before the fill arrives late, and still take a cancel"""
    ids = add_bracket(bot_conn, strategy_id)
    handle_update(bot_conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-1", filled=4), NOW)

    handle_update(bot_conn, status_event("new", "alpaca-buy-1", side="buy", order_type="market"), NOW)
    late = order(bot_conn, ids["buy"]).status
    handle_update(bot_conn, status_event("canceled", "alpaca-buy-1", side="buy", order_type="market"), NOW)

    row = order(bot_conn, ids["buy"])
    assert (late, row.status, row.filled_quantity) == ("partially_filled", "canceled", 4)

def test_process_saves_the_raw_event_before_handling(bot_conn, strategy_id):
    """Commit the broker_events row first, then the handled rows"""
    add_bracket(bot_conn, strategy_id)
    conn = CommitCounter(bot_conn)

    process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    event = bot_conn.execute("SELECT * FROM broker_events WHERE execution_id = 'exec-buy-1'").fetchone()
    assert (event.event_type, event.alpaca_order_id, event.ticker, event.event_at) == \
           ("fill", "alpaca-buy-1", "AAPL", FILLED_AT)
    assert conn.commits == 2

def test_fill_saved_by_another_thread_at_the_same_time_is_a_quiet_duplicate(bot_conn, strategy_id, monkeypatch):
    """Treat losing the race on the UNIQUE fill ID as a duplicate, with no alert"""
    add_bracket(bot_conn, strategy_id)
    conn = CommitCounter(bot_conn)

    def lost_race(*args, **kwargs):
        raise pyodbc.IntegrityError("23000", "Cannot insert duplicate key row in object 'dbo.trades' "
                                             "with unique index 'uq_trades_alpaca_fill_id'. (2601)")

    monkeypatch.setattr("fills.handler.handle_update", lost_race)

    result = process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    assert (result.outcome, result.alerts, conn.rollbacks) == ("duplicate", [], 1)

def test_failed_handling_logs_the_error_type(bot_conn, strategy_id, monkeypatch, caplog):
    """Name the exception type in the log line when handling a saved update fails"""
    add_bracket(bot_conn, strategy_id)

    def broken(*args, **kwargs):
        raise ValueError("bad quantity")

    monkeypatch.setattr("fills.handler.handle_update", broken)

    result = process_update(CommitCounter(bot_conn), fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    assert result.outcome == "failed"
    assert "ValueError: bad quantity" in caplog.text

def test_second_fill_read_before_the_first_committed_adds_to_its_position(bot_conn, strategy_id, monkeypatch):
    """Add a second partial fill to the first's position even when its order was read before that was saved"""
    add_bracket(bot_conn, strategy_id)
    import fills.handler
    real_find = fills.handler.find_order_row
    stale = real_find(bot_conn, "alpaca-buy-1", None)
    handle_update(bot_conn, fill("alpaca-buy-1", 4, Decimal("5.00"), "exec-1", filled=4), NOW)
    reads = [dict(stale)]
    monkeypatch.setattr("fills.handler.find_order_row", lambda *args: reads.pop() if reads else real_find(*args))

    handle_update(bot_conn, fill("alpaca-buy-1", 6, Decimal("5.10"), "exec-2", filled=10, average="5.06"), NOW)

    position, = positions(bot_conn)
    assert position.entry_quantity == 10

def test_other_unique_violation_is_a_failure_not_a_duplicate(bot_conn, strategy_id, monkeypatch):
    """Report a unique violation on anything but the fill ID as failed, never as a duplicate"""
    add_bracket(bot_conn, strategy_id)
    conn = CommitCounter(bot_conn)

    def other_index(*args, **kwargs):
        raise pyodbc.IntegrityError("23000", "Cannot insert duplicate key row in object 'dbo.positions' "
                                             "with unique index 'uq_positions_signal_id'. (2601)")

    monkeypatch.setattr("fills.handler.handle_update", other_index)

    result = process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    assert (result.outcome, len(result.alerts)) == ("failed", 1)

def test_failed_handling_rolls_back_alerts_and_keeps_the_raw_event(bot_conn, strategy_id, monkeypatch):
    """Roll back a failed handling, keep the raw row and return a critical alert instead of raising"""
    add_bracket(bot_conn, strategy_id)
    conn = CommitCounter(bot_conn)

    def broken(*args, **kwargs):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr("fills.handler.handle_update", broken)

    result = process_update(conn, fill("alpaca-buy-1", 10, Decimal("5.01"), "exec-buy-1"), NOW)

    assert (result.outcome, conn.commits, conn.rollbacks) == ("failed", 1, 1)
    assert "database hiccup" in result.alerts[0][1]
    assert bot_conn.execute("SELECT COUNT(*) FROM broker_events WHERE execution_id = 'exec-buy-1'").fetchone()[0] == 1

OPTION = "AAPL261120C00150000"

def raw_events(conn):
    """Return every broker_events row as (event_type, ticker, alpaca_order_id), oldest first"""
    return [tuple(row) for row in conn.execute(
        "SELECT event_type, ticker, alpaca_order_id FROM broker_events ORDER BY broker_event_id").fetchall()]

def option_fill(execution_id="exec-opt", alpaca_order_id="alpaca-opt-1", **kwargs):
    """Return a full fill of 1 contract of OPTION at 1.25"""
    return fill(alpaca_order_id, 1, Decimal("1.25"), execution_id, quantity=1, ticker=OPTION, **kwargs)

def test_option_fill_is_saved_raw_as_untracked_and_alerted_once(bot_conn):
    """Keep a fill with a symbol too long for the ticker column raw and committed as untracked_fill, alerted once"""
    conn = CommitCounter(bot_conn)

    result = process_update(conn, option_fill(), NOW)

    assert result.outcome == "untracked"
    assert (raw_events(conn), conn.commits) == ([("untracked_fill", None, "alpaca-opt-1")], 1)
    assert (trades(conn), positions(conn)) == ([], [])
    (kind, message, asset), = result.alerts
    assert (kind, asset) == ("critical", None)
    assert all(part in message for part in (OPTION, "alpaca-opt-1", "exec-opt"))

def test_two_fills_of_the_same_option_alert_with_different_text(bot_conn):
    """Give each option fill its own alert text, so the stream's once-per-text guard can't swallow a later fill"""
    conn = CommitCounter(bot_conn)

    first = process_update(conn, option_fill("exec-opt-1"), NOW)
    second = process_update(conn, option_fill("exec-opt-2", "alpaca-opt-2"), NOW)

    assert first.alerts[0][1] != second.alerts[0][1]

def test_option_fill_seen_again_is_kept_raw_without_a_second_alert(bot_conn):
    """Save a redelivered option fill raw again but don't alert it twice"""
    conn = CommitCounter(bot_conn)
    process_update(conn, option_fill(), NOW)

    again = process_update(conn, option_fill(), NOW)

    assert (again.outcome, again.alerts, len(raw_events(conn))) == ("untracked", [], 2)

def test_partial_option_fill_keeps_its_source_in_the_type(bot_conn):
    """Save a partial option fill as untracked_partial_fill, so the row says which message shape it holds"""
    update = fill("alpaca-opt-1", 1, Decimal("1.25"), "exec-opt", quantity=2, filled=1, ticker=OPTION)

    process_update(CommitCounter(bot_conn), update, NOW)

    assert raw_events(bot_conn) == [("untracked_partial_fill", None, "alpaca-opt-1")]

def test_option_fill_handled_again_writes_no_row(bot_conn):
    """Write nothing when an option fill is handled again from its saved row (save_raw False)"""
    result = process_update(CommitCounter(bot_conn), option_fill(), NOW, save_raw=False)

    assert (result.outcome, raw_events(bot_conn)) == ("untracked", [])

@pytest.mark.parametrize("ticker, untracked", [("ABCDEFGHIJ", False), ("ABCDEFGHIJK", True), ("", True)])
def test_only_symbols_that_dont_fit_or_are_empty_are_untracked(bot_conn, ticker, untracked):
    """Keep handling a symbol of exactly 10 characters; keep an 11-character or empty one raw only"""
    update = fill("alpaca-x-1", 10, Decimal("5.00"), "exec-x", ticker=ticker)

    result = process_update(CommitCounter(bot_conn), update, NOW, wait_seconds=10 ** 6)

    assert (result.outcome == "untracked") is untracked

def test_update_with_no_symbol_takes_the_normal_path(bot_conn):
    """Handle an update whose symbol is missing (None) as before, saved raw under its own type"""
    result = process_update(CommitCounter(bot_conn), fill("alpaca-x-1", 10, Decimal("5.00"), "exec-x", ticker=None),
                            NOW, wait_seconds=10 ** 6)

    assert result.outcome != "untracked" and raw_events(bot_conn)[0][0] == "fill"

def test_option_order_event_is_saved_raw_without_an_alert(bot_conn):
    """Keep a non-fill event of an option order (new, canceled) raw, with no ticker and no alert"""
    result = process_update(CommitCounter(bot_conn), status_event("new", "alpaca-opt-1", ticker=OPTION), NOW)

    assert (result.outcome, result.alerts) == ("untracked", [])
    assert raw_events(bot_conn) == [("new", None, "alpaca-opt-1")]
