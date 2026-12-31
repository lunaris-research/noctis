"""
test_paper_checks.py
Unit tests for the paper checks' own safety steps, with a fake account, broker and database: refusing to run beside the
bot, cleaning up after a failed trade, selling from the right position and saying when a part wasn't tested
"""

#Standard Library
from datetime import date
import importlib
from pathlib import Path
from types import SimpleNamespace

#Third Party Libraries
import psutil
import pytest

#Local Imports
from app import check_app_settings, configured
from audit.matching import Failure
from audit.messages import result_line
from audit.reconciliation import _mismatch_message, _resolved_message
from audit.shares import ShareCounts

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "tools"

@pytest.fixture
def load(monkeypatch):
    """Return a function that imports one script from scripts/tools without running it"""
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module

class FakeProcess:
    """One running process as psutil lists it; an error in place of its command line is raised"""

    def __init__(self, cmdline, cwd=ROOT):
        self.command = cmdline
        self.folder = cwd

    def cmdline(self):
        if isinstance(self.command, Exception):
            raise self.command
        return self.command

    def cwd(self):
        return str(self.folder)

@pytest.mark.parametrize("command, folder, found", [
    (["python.exe", str(ROOT / "src" / "main.py"), "--env", "dev"], ROOT, True),
    (["python.exe", "src/main.py"], ROOT, True),
    (["python.exe", "main.py"], ROOT / "src", True),
    (["python.exe", "main.py"], ROOT, False),
    (["python.exe", "src/fill_stream.py"], ROOT, False),
    ([], ROOT, False),
    (psutil.AccessDenied(1), ROOT, False),
])
def test_bot_is_running_finds_this_repositorys_bot(load, monkeypatch, command, folder, found):
    """Find src/main.py however it was started, and nothing else, ignoring a process that can't be read"""
    helpers = load("paper_helpers")
    monkeypatch.setattr(helpers.psutil, "process_iter", lambda: [FakeProcess(command, folder)])

    assert helpers.bot_is_running() is found

def test_a_paper_check_refuses_to_run_beside_the_bot(load, monkeypatch):
    """Exit before connecting when the bot is running, since both would trade the same paper account"""
    helpers = load("paper_helpers")
    monkeypatch.setattr(helpers, "bot_is_running", lambda: True)
    monkeypatch.setattr(helpers, "load_dev", lambda: pytest.fail("connected beside the bot"))

    with pytest.raises(SystemExit, match="bot is running"):
        helpers.connect_paper()

def test_a_paper_check_takes_the_bots_trading_share_and_the_plans_data_limit(load, monkeypatch):
    """Build the paper clients with the bot's share and the plan's data limit; a check never runs beside the bot"""
    helpers = load("paper_helpers")
    settings, _ = check_app_settings(configured(), environment="dev")
    built = []
    monkeypatch.setattr(helpers, "bot_is_running", lambda: False)
    monkeypatch.setattr(helpers, "load_dev", lambda: None)
    monkeypatch.setattr(helpers.credentials, "require", lambda name: f"fake-{name}")
    monkeypatch.setattr(helpers, "create_alpaca_trading_client", lambda **options: built.append(options["max_calls"]))
    monkeypatch.setattr(helpers, "create_alpaca_shd_client", lambda **options: built.append(options["max_calls"]))

    helpers.connect_paper()

    assert built == [settings.trading_max_calls("bot", "paper"), settings.data_max_calls]

class FakeAccount:
    """A paper account holding SPY: each manual order goes through unless it's queued to fail or not fill"""

    def __init__(self, *, unfilled=(), fails=()):
        self.shares = 0
        self.orders = []
        self.unfilled = unfilled
        self.fails = fails
        self.flattened = 0

    def order(self, client, side):
        self.orders.append(side.value)
        if side.value in self.fails:
            raise ConnectionError("Alpaca didn't answer")
        if side.value not in self.unfilled:
            self.shares += 1 if side.value == "buy" else -1
        return f"order-{len(self.orders)}"

    def flatten(self, *args):
        self.flattened += 1
        self.shares = 0
        return 0, 0

class FakeConnection:
    """A database where no order is recorded yet"""

    def execute(self, *args):
        return self

    def fetchone(self):
        return (0,)

    def commit(self):
        pass

    def close(self):
        pass

def run_trades(load, monkeypatch, account: FakeAccount):
    """Run the audit check's trades part against a fake account; return its report"""
    check = load("paper_audit_check")
    monkeypatch.setattr(check, "manual_order", account.order)
    monkeypatch.setattr(check, "flatten", account.flatten)
    monkeypatch.setattr(check, "spy_shares", lambda client: account.shares)
    monkeypatch.setattr(check, "open_spy_orders", lambda client: [])
    monkeypatch.setattr(check, "seconds_to_close", lambda client: 3600)
    monkeypatch.setattr(check, "wait_until", lambda condition: None)
    monkeypatch.setattr(check, "get_connection", FakeConnection)
    monkeypatch.setattr(check, "AlpacaBroker", lambda client: "broker")
    monkeypatch.setattr(check.time, "sleep", lambda seconds: None)
    report = check.Report()
    check.trades_part("client", report)
    return report

def test_audit_trades_leaves_a_flat_account_alone(load, monkeypatch):
    """Buy, sell and clean up nothing when both trades fill"""
    account = FakeAccount()

    report = run_trades(load, monkeypatch, account)

    assert (account.orders, account.flattened, report.failures) == (["buy", "sell"], 0, 0)

def test_audit_trades_sells_what_a_failed_sell_left(load, monkeypatch):
    """Clean up and fail when the sell raises, so no share is left held without a stop"""
    account = FakeAccount(fails=("sell",))

    report = run_trades(load, monkeypatch, account)

    assert (account.shares, account.flattened) == (0, 1)
    assert report.failures > 0

def test_audit_trades_never_sells_what_it_didnt_buy(load, monkeypatch):
    """Skip the sell and cancel the order when the buy doesn't fill, so it can't open a short position"""
    account = FakeAccount(unfilled=("buy",))

    report = run_trades(load, monkeypatch, account)

    assert (account.orders, account.flattened) == (["buy"], 1)
    assert report.failures > 0

@pytest.mark.parametrize("failures, passed", [([], True), ([Failure("cash", None, None, {})], False)])
def test_audit_check_finds_the_days_result_message(load, failures, passed):
    """Count only the day's own result, as the audit words it, and tell a pass from a failure"""
    day, sent = date(2026, 12, 30), load("paper_audit_check").Collected()
    result = result_line(day, failures, {"fills_at_alpaca": 2}, shares_checked=True, cash_checked=True)
    sent.notify("audit", result_line(date(2026, 12, 29), [], {"fills_at_alpaca": 0}, shares_checked=True,
                                     cash_checked=True))
    sent.notify("audit", "Fixed from the Wed Dec 30 audit:\n- the cash doesn't match Alpaca")
    sent.notify("audit", result)

    assert (sent.results(day), sent.passed(day)) == ([result], passed)

def test_reconcile_check_knows_the_alerts_it_waits_for(load):
    """Match reconciliation's own alerts: a mismatch with both counts, then the shares matching again"""
    check = load("paper_reconcile_check")

    mismatch = _mismatch_message("SPY", ShareCounts(alpaca=1, database=0))
    resolved = _resolved_message("SPY", ShareCounts(alpaca=1, database=1))

    assert (check.MISMATCH in mismatch, check.MATCH in mismatch) == (True, False)
    assert (check.MISMATCH in resolved, check.MATCH in resolved) == (False, True)

def run_sell(load, monkeypatch, position_id):
    """Run the order check's sell with the buy's position as given; return (the orders sent, its report)"""
    check = load("paper_order_check")
    sent = []
    monkeypatch.setattr(check, "cancel_spy_orders", lambda *args: None)
    monkeypatch.setattr(check, "spy_shares", lambda client: 1)
    monkeypatch.setattr(check, "wait_until", lambda condition: None)
    monkeypatch.setattr(check, "recorded_position", lambda conn, broker, order_id: position_id)
    monkeypatch.setattr(check, "position_status", lambda conn, broker, position_id: "closed")
    def place_order(request, conn, broker):
        sent.append(request)
        return SimpleNamespace(status="filled", reject_reason=None)
    monkeypatch.setattr(check, "place_order", place_order)
    base = {"strategy": "paper_check", "strategy_id": 1, "ticker": "SPY", "ticker_id": 2, "holding_type": "day",
            "price": 500}
    report = check.Report()
    check.sell_through_place_order("conn", "client", "broker", base, report, order_id=9)
    return sent, report

def test_order_check_sells_from_the_position_it_opened(load, monkeypatch):
    """Send the sell with the buy's position, so its fill closes that position instead of leaving it open"""
    sent, report = run_sell(load, monkeypatch, position_id=41)

    assert [request.position_id for request in sent] == [41]
    assert report.failures == 0

def test_order_check_doesnt_sell_without_a_position(load, monkeypatch):
    """Fail and leave the sell to the cleanup when the buy has no position yet"""
    sent, report = run_sell(load, monkeypatch, position_id=None)

    assert sent == []
    assert report.failures == 1

@pytest.mark.parametrize("failures, not_tested, code", [(0, (), 0), (2, (), 1), (2, ["manual"], 1),
                                                        (0, ["manual"], 3)])
def test_exit_with_tells_a_failure_from_a_part_not_tested(load, failures, not_tested, code):
    """Exit 0 only when everything asked for was tested and passed: 1 for a failure, 3 for a part never tested"""
    with pytest.raises(SystemExit) as stopped:
        load("paper_helpers").exit_with(failures, not_tested)

    assert stopped.value.code == code

@pytest.mark.parametrize("left, code, words", [((0, 0), 0, "account flat"), ((1, 0), 1, "SPY shares 1"),
                                               ((0, 2), 1, "open orders 2")])
def test_exit_after_cleanup_fails_when_anything_is_left(load, monkeypatch, capsys, left, code, words):
    """Print what's left on the account and exit 1 unless it's flat"""
    helpers = load("paper_helpers")
    monkeypatch.setattr(helpers, "AlpacaBroker", lambda client: "broker")
    monkeypatch.setattr(helpers, "flatten", lambda client, broker, report: left)

    with pytest.raises(SystemExit) as stopped:
        helpers.exit_after_cleanup("client")

    assert stopped.value.code == code
    assert words in capsys.readouterr().out
