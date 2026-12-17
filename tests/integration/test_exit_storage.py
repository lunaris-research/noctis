"""
test_exit_storage.py
Integration tests for storage/exits.py on noctis_test
"""

#Standard Library
from datetime import timedelta

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from exit_samples import OPEN, add_strategy, bracket_position, strategy_id, ticker_id
from risk_samples import add_signal
from storage.exits import (get_closing_positions, get_open_buys, get_open_position, get_position_orders,
                           get_positions_by_holding_type, get_unfinished_cancels, save_close_start)
from storage.orders import insert_order

def add_sell(conn, sample, number, exit_reason, status="rejected"):
    """Save a non-leg sell for a sample position"""
    position = sample["position"]
    insert_order(conn, client_order_id=f"sell-{number}", side="sell", quantity=10, order_type="market",
                 time_in_force="day", submitted_at=OPEN + timedelta(hours=1), status=status,
                 strategy_id=position["strategy_id"], ticker_id=position["ticker_id"],
                 position_id=position["position_id"], exit_reason=exit_reason)

def test_positions_by_holding_type_returns_only_that_type(bot_conn):
    """Return day positions and leave swing ones out"""
    day = bracket_position(bot_conn, add_strategy(bot_conn), number=1)
    bracket_position(bot_conn, add_strategy(bot_conn, "swinger", "swing"), number=2, holding_type="swing")

    rows = get_positions_by_holding_type(bot_conn, ["day"])

    assert [row["position_id"] for row in rows] == [day["position"]["position_id"]]
    assert rows[0]["shares_held"] == 10

def test_positions_by_holding_type_empty_list_returns_nothing(bot_conn):
    """Return nothing (and run no query) for no holding types"""

    assert get_positions_by_holding_type(bot_conn, []) == []

def test_open_position_is_none_once_closed(bot_conn):
    """Return None for a position that isn't open"""

    assert get_open_position(bot_conn, 999999) is None

def test_position_orders_are_the_buy_and_both_legs(bot_conn):
    """Return the buy, the stop and the target linked to the position"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))

    rows = get_position_orders(bot_conn, sample["position"]["position_id"])

    assert [(row["side"], row["order_type"]) for row in rows] == [("buy", "market"), ("sell", "stop"),
                                                                 ("sell", "limit")]

def test_closing_positions_need_a_bot_sell(bot_conn):
    """Find a position with a rejected signal sell, with that sell's reason"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    add_sell(bot_conn, sample, 1, "signal")

    rows = get_closing_positions(bot_conn)

    assert [(row["position_id"], row["last_exit_reason"]) for row in rows] == [
        (sample["position"]["position_id"], "signal")]

@pytest.mark.parametrize("exit_reason", ["manual", None])
def test_closing_positions_ignore_manual_sells_and_legs(bot_conn, exit_reason):
    """Leave out a position whose only sells are its legs or a manual sell"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    if exit_reason:
        add_sell(bot_conn, sample, 1, exit_reason)

    assert get_closing_positions(bot_conn) == []

def test_closing_positions_use_the_latest_reason(bot_conn):
    """Use the newest sell's reason when there were several tries"""
    sample = bracket_position(bot_conn, add_strategy(bot_conn))
    add_sell(bot_conn, sample, 1, "signal")
    add_sell(bot_conn, sample, 2, "end_of_day")

    (row,) = get_closing_positions(bot_conn)

    assert row["last_exit_reason"] == "end_of_day"

def started(conn, position_id) -> tuple:
    """Return the saved start of a position's close: (time, reason, signal_id)"""
    return tuple(conn.execute("SELECT closing_started_at, closing_reason, closing_signal_id FROM positions "
                              "WHERE position_id = ?", position_id).fetchone())

def test_started_close_is_found_before_any_sell_was_saved(bot_conn):
    """Find a position whose close started, with its time, reason and signal, though it has no sell row"""
    strategy = add_strategy(bot_conn)
    position_id = bracket_position(bot_conn, strategy)["position"]["position_id"]
    signal_id = add_signal(bot_conn, strategy, OPEN)

    saved = save_close_start(bot_conn, position_id, OPEN, "signal", signal_id)

    assert saved
    (row,) = get_closing_positions(bot_conn)
    assert (row["position_id"], row["closing_started_at"], row["closing_reason"], row["closing_signal_id"]) == (
        position_id, OPEN, "signal", signal_id)
    assert (row["last_exit_reason"], row["last_signal_id"]) == (None, None)

def test_later_start_keeps_the_first_time_and_reason_and_takes_the_newer_signal(bot_conn):
    """Keep when and why a close first started, and the newest signal that asked for it"""
    strategy = add_strategy(bot_conn)
    position_id = bracket_position(bot_conn, strategy)["position"]["position_id"]
    first, newer = add_signal(bot_conn, strategy, OPEN), add_signal(bot_conn, strategy, OPEN + timedelta(minutes=15))
    save_close_start(bot_conn, position_id, OPEN, "signal", first)

    save_close_start(bot_conn, position_id, OPEN + timedelta(minutes=15), "end_of_day", newer)
    save_close_start(bot_conn, position_id, OPEN + timedelta(minutes=16), "end_of_day", None)

    assert started(bot_conn, position_id) == (OPEN, "signal", newer)

def closed(conn, position_id):
    """Mark a position closed, as its last fill would"""
    conn.execute("UPDATE positions SET [status] = 'closed', closed_at = ?, exit_reason = 'stop_loss' "
                 "WHERE position_id = ?", OPEN + timedelta(hours=1), position_id)

def test_position_closed_meanwhile_gets_no_start(bot_conn):
    """Change nothing, and raise nothing, when the stop's fill closed the position first"""
    position_id = bracket_position(bot_conn, add_strategy(bot_conn))["position"]["position_id"]
    closed(bot_conn, position_id)

    saved = save_close_start(bot_conn, position_id, OPEN, "signal", None)

    assert (saved, started(bot_conn, position_id)) == (False, (None, None, None))

def set_status(conn, client_order_id, status):
    """Change one order's status"""
    conn.execute("UPDATE orders SET [status] = ? WHERE client_order_id = ?", status, client_order_id)

def test_started_close_is_unfinished_until_every_cancelled_order_is_final(bot_conn):
    """Return the legs of a started close that aren't final yet, and nothing once they all are"""
    position_id = bracket_position(bot_conn, add_strategy(bot_conn))["position"]["position_id"]
    save_close_start(bot_conn, position_id, OPEN, "end_of_day", None)

    both = get_unfinished_cancels(bot_conn)
    set_status(bot_conn, "exit-1-stop", "canceled")
    one = get_unfinished_cancels(bot_conn)
    set_status(bot_conn, "exit-1-target", "filled")

    assert (both, one, get_unfinished_cancels(bot_conn)) == (["exit-1-stop", "exit-1-target"], ["exit-1-target"], [])

def test_rest_of_a_partly_filled_buy_counts_as_an_unfinished_cancel(bot_conn):
    """Return a started close's own buy while it isn't final: the close cancels it too"""
    position_id = bracket_position(bot_conn, add_strategy(bot_conn))["position"]["position_id"]
    save_close_start(bot_conn, position_id, OPEN, "end_of_day", None)
    for client_order_id, status in (("exit-1-buy", "partially_filled"), ("exit-1-stop", "canceled"),
                                    ("exit-1-target", "canceled")):
        set_status(bot_conn, client_order_id, status)

    assert get_unfinished_cancels(bot_conn) == ["exit-1-buy"]

def test_leg_booked_to_another_position_belongs_to_its_buys_close(bot_conn):
    """Return a started close's leg booked elsewhere, and never blame the close of the position it's booked to"""
    strategy = add_strategy(bot_conn)
    own, other = (bracket_position(bot_conn, strategy, number=n)["position"]["position_id"] for n in (1, 2))
    bot_conn.execute("UPDATE orders SET position_id = ? WHERE client_order_id = 'exit-1-target'", other)
    for client_order_id in ("exit-1-stop", "exit-2-stop", "exit-2-target"):
        set_status(bot_conn, client_order_id, "canceled")

    save_close_start(bot_conn, other, OPEN, "signal", None)
    of_the_other = get_unfinished_cancels(bot_conn)
    save_close_start(bot_conn, own, OPEN, "signal", None)

    assert (of_the_other, get_unfinished_cancels(bot_conn)) == ([], ["exit-1-target"])

def test_only_open_positions_with_a_started_close_have_unfinished_cancels(bot_conn):
    """Return nothing for a position that isn't being closed, one that's closed, or the close's own sell"""
    strategy = add_strategy(bot_conn)
    waiting, done, selling = (bracket_position(bot_conn, strategy, number=n) for n in (1, 2, 3))
    for sample in (done, selling):
        save_close_start(bot_conn, sample["position"]["position_id"], OPEN, "signal", None)
    closed(bot_conn, done["position"]["position_id"])
    set_status(bot_conn, "exit-3-stop", "canceled")
    set_status(bot_conn, "exit-3-target", "canceled")
    add_sell(bot_conn, selling, 3, "signal", status="accepted")

    assert get_unfinished_cancels(bot_conn) == []

def add_buy(conn, number, strategy, status):
    """Insert an AAPL buy order for a strategy with a status"""
    insert_order(conn, client_order_id=f"buy-{number}", alpaca_order_id=f"alpaca-buy-{number}", side="buy", quantity=5,
                 order_type="market", time_in_force="day", submitted_at=OPEN, status=status, strategy_id=strategy,
                 ticker_id=ticker_id(conn, "AAPL"))

def test_open_buys_are_unfinished_day_buys_of_day_strategies(bot_conn):
    """Return a waiting day buy; leave out filled buys and manual buys"""
    momentum = add_strategy(bot_conn)
    add_buy(bot_conn, 1, momentum, "accepted")
    add_buy(bot_conn, 2, momentum, "filled")
    add_buy(bot_conn, 3, strategy_id(bot_conn, "manual"), "accepted")

    rows = get_open_buys(bot_conn, ["day"])

    assert [row["client_order_id"] for row in rows] == ["buy-1"]

def test_close_signal_without_a_start_is_refused(bot_conn):
    """Refuse a closing signal on a position whose close never started"""
    strategy = add_strategy(bot_conn)
    position_id = bracket_position(bot_conn, strategy)["position"]["position_id"]
    signal_id = add_signal(bot_conn, strategy, OPEN)

    with pytest.raises(pyodbc.IntegrityError, match="ck_positions_closing"):
        bot_conn.execute("UPDATE positions SET closing_signal_id = ? WHERE position_id = ?", signal_id, position_id)

@pytest.mark.parametrize("columns", ["closing_reason = 'signal'", "closing_started_at = opened_at",
                                     "closing_started_at = opened_at, closing_reason = 'bored'"])
def test_half_saved_or_unknown_close_start_is_refused(bot_conn, columns):
    """Refuse a start without its reason, a reason without its start, and a reason that isn't an exit reason"""
    position_id = bracket_position(bot_conn, add_strategy(bot_conn))["position"]["position_id"]

    with pytest.raises(pyodbc.IntegrityError, match="ck_positions_closing"):
        bot_conn.execute(f"UPDATE positions SET {columns} WHERE position_id = ?", position_id)
