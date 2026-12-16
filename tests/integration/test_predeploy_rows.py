"""
test_predeploy_rows.py
Integration tests for the pre-deploy check against noctis_test: it reads the real strategies table and writes nothing
"""

#Standard Library
import importlib
from pathlib import Path

#Third Party Libraries
import pytest

#Local Imports
from app import Environment, configured, secrets_for
from storage.strategies import get_strategy_rows, register_strategy
from strategies import Strategy

TOOLS = Path(__file__).resolve().parents[2] / "scripts" / "tools"

class GoodStrategy(Strategy):
    """Fake strategy that passes every check"""
    NAME = "predeploy_test"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 20
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return None

class OpenConnection:
    """The test's connection, kept open so the test can look at it and roll it back"""

    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def close(self):
        pass

@pytest.fixture
def run(monkeypatch, bot_conn, use_secrets):
    """Return a function that runs the check on GoodStrategy against noctis_test as the bot"""
    monkeypatch.syspath_prepend(str(TOOLS))
    script = importlib.import_module("predeploy_check")
    use_secrets({name: f"made-up-{name}" for name in secrets_for("test", "paper")}, environment="test")
    env = Environment(name="test", trading_mode="paper", settings_file=".env.test")
    return lambda: script.main(["--env", "test"], load=lambda name: env, connect=lambda: OpenConnection(bot_conn),
                               classes=[GoodStrategy], raw=configured())

def test_new_strategy_passes_and_is_not_registered(run, bot_conn):
    """Exit 0 for a strategy with no row and leave the tables as they were"""
    before = get_strategy_rows(bot_conn)

    code = run()

    assert code == 0
    assert get_strategy_rows(bot_conn) == before

def test_row_that_disagrees_exits_1(run, bot_conn, capsys):
    """Exit 1 with both values when a strategy's row has another time frame"""
    register_strategy(bot_conn, "predeploy_test", "30Min", "day")

    code = run()

    assert code == 1
    assert "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table" in capsys.readouterr().out

def test_row_without_a_class_exits_1(run, bot_conn, capsys):
    """Exit 1 for a shadow row whose strategy class is gone, with the row's own time frame and mode"""
    register_strategy(bot_conn, "deleted_test", "30Min", "day")

    code = run()

    assert code == 1
    assert ("PROBLEM  deleted_test  30Min  shadow: is in shadow mode in the strategies table but no strategy class has "
            "this name") in capsys.readouterr().out
