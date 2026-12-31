"""
test_app_budget_fit.py
Integration tests for the job that warns when the live budgets stop fitting the account
"""

#Standard Library
from dataclasses import replace
import re

#Third Party Libraries
import pyodbc

#Local Imports
from app.jobs import tick
from app_samples import AppBroker, Connector, at, bot_state, criticals, services, warnings
from conftest import TEST_BOT_USER
from cycle_samples import Notes
from execution.broker import BrokerUnavailable

def set_strategy(conn, mode: str, budget: float):
    """Set the buyer's mode and budget the way the owner does: as the admin, then back to the bot"""
    conn.execute("REVERT;")
    conn.execute("UPDATE strategies SET mode = ?, budget = ? WHERE strategy = 'buyer'", (mode, budget))
    conn.execute(f"EXECUTE AS USER = '{TEST_BOT_USER}';")

def budget_messages(notes: Notes) -> list:
    """Every critical message about the live budgets"""
    return [message for message in criticals(notes) if "budget" in message]

def first_tick(conn, notes: Notes, broker=None):
    """Load the buyer (registered in shadow) with a first tick, returning its state and services"""
    state, run = bot_state(), services(conn, notes=notes, broker=broker or AppBroker())
    tick(state, run, at("09:00"))
    return state, run

def test_budget_raised_past_the_paper_cap_warns_once_with_the_scale(bot_conn):
    """Warn critical once, right after the change, with the paper cap and the scale the open will use"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)

    for minute in ("19:50", "19:51", "19:52"):
        tick(state, run, at(minute))

    assert budget_messages(notes) == [
        "The live budgets add up to more than the account allows, so each is scaled down to 80%. Lower a budget to "
        "stop it."]

def test_switch_to_live_that_overfills_the_account_warns(bot_conn):
    """Warn when a mode change, not a budget change, puts the live budgets over the account"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "shadow", 2000)
    tick(state, run, at("09:01"))

    set_strategy(bot_conn, "live", 2000)
    tick(state, run, at("09:02"))

    assert len(budget_messages(notes)) == 1 and "50%" in budget_messages(notes)[0]

def test_lowered_budget_says_once_that_they_fit_again(bot_conn, caplog):
    """Say once on critical that the budgets fit again when the owner lowers the budget under the account"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)
    tick(state, run, at("09:01"))

    set_strategy(bot_conn, "live", 750)
    for minute in ("09:02", "09:03"):
        tick(state, run, at(minute))

    assert budget_messages(notes)[1:] == [
        "The live budgets fit the account again and are back to full size."]
    assert "Live budgets add up to $750.00, within the $1,000.00 the account allows" in caplog.text

def test_live_budgets_that_fit_say_nothing(bot_conn):
    """Send no budget message at startup or after a change while the live budgets fit"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 400)
    tick(state, run, at("09:01"))

    set_strategy(bot_conn, "live", 1000)
    tick(state, run, at("09:02"))

    assert budget_messages(notes) == []

def test_each_start_warns_once_while_the_budgets_dont_fit(bot_conn):
    """Warn on every start while the live budgets are too big, since a restart forgets the last warning"""
    notes = Notes()
    first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)

    for minute in ("09:01", "09:02"):
        tick(bot_state(), services(bot_conn, notes=notes, broker=AppBroker()), at(minute))

    assert len(budget_messages(notes)) == 2

def test_account_is_asked_only_when_the_live_budgets_change(bot_conn):
    """Ask Alpaca for the account at the first check and after a change, not every tick"""
    broker = AppBroker()
    state, run = first_tick(bot_conn, Notes(), broker)

    tick(state, run, at("09:01"))
    set_strategy(bot_conn, "live", 500)
    for minute in ("09:02", "09:03"):
        tick(state, run, at(minute))

    assert broker.account_calls == 2

def test_live_account_without_a_cap_uses_its_whole_equity(bot_conn):
    """Compare the live budgets with the whole equity on a live account, which has no cap"""
    notes = Notes()
    first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)
    run = replace(services(bot_conn, notes=notes, broker=AppBroker(equity=1500)), trading_mode="LIVE")

    tick(bot_state(), run, at("09:01"))

    assert budget_messages(notes) == []

def test_account_that_cant_be_read_alerts_health_and_warns_once_it_can(bot_conn):
    """Alert the failed check on health, send no budget message, then warn once when the account answers"""
    notes = Notes()
    first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)
    state = bot_state()
    run = services(bot_conn, notes=notes, broker=AppBroker(account_errors=[BrokerUnavailable("down")]))

    tick(state, run, at("09:01"))
    failed = (budget_messages(notes), any("live budgets" in message for message in warnings(notes)))
    for minute in ("09:02", "09:03"):
        tick(state, run, at(minute))

    assert failed == ([], True)
    assert len(budget_messages(notes)) == 1

def test_scale_just_under_full_says_99_not_100(bot_conn):
    """Round the scale down, so budgets a little over the account never read as scaled to 100%"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1004)

    tick(state, run, at("09:01"))

    assert "down to 99%." in budget_messages(notes)[0]

def test_last_live_strategy_switched_off_says_none_are_live(bot_conn):
    """Say there are no live budgets now, not that $0.00 fits, when the over strategy leaves live"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)
    tick(state, run, at("09:01"))

    set_strategy(bot_conn, "shadow", 1250)
    tick(state, run, at("09:02"))

    assert budget_messages(notes)[1:] == ["No strategy is live now, so no budget is scaled down."]

def test_budget_raised_while_already_over_warns_again_with_the_new_scale(bot_conn):
    """Warn again with the new scale when the owner changes a budget that's still over, so no message goes stale"""
    notes = Notes()
    state, run = first_tick(bot_conn, notes)
    set_strategy(bot_conn, "live", 1250)
    tick(state, run, at("09:01"))

    set_strategy(bot_conn, "live", 1500)
    for minute in ("09:02", "09:03"):
        tick(state, run, at(minute))

    assert [re.search(r"down to (\d+)%", message).group(1) for message in budget_messages(notes)] == ["80", "66"]

def test_every_database_outage_alerts_and_recovers_with_unchanged_budgets(bot_conn):
    """Alert a failed check once and its recovery once in each outage, though the live budgets never changed"""
    notes, connect = Notes(), Connector(bot_conn)
    state, run = bot_state(), services(bot_conn, notes=notes, connect=connect)
    tick(state, run, at("09:00"))

    for down, up in ((("09:01", "09:02"), "09:03"), (("09:04", "09:05"), "09:06")):
        connect.errors = [pyodbc.OperationalError("08S01", "down")] * 100
        for minute in down:
            tick(state, run, at(minute))
        connect.errors = []
        tick(state, run, at(up))

    checks = [message.split(":")[0] for message in warnings(notes) if "live budgets" in message]
    assert checks == ["Couldn't check whether the live budgets fit the account. The bot retries every minute.",
                      "The live budgets are checked against the account again."] * 2
