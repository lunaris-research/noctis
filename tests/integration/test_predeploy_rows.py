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
def script(monkeypatch):
    """Return the script's module, imported without running it"""
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module("predeploy_check")

@pytest.fixture
def run(script, bot_conn, use_secrets):
    """Return a function that runs the check on GoodStrategy against noctis_test as the bot"""
    use_secrets({name: f"made-up-{name}" for name in secrets_for("test", "paper")}, environment="test")
    env = Environment(name="test", trading_mode="paper", settings_file=".env.test")
    return lambda: script.main(["--env", "test"], load=lambda name: env, connect=lambda: OpenConnection(bot_conn),
                               classes=[GoodStrategy], raw=configured(), connections=lambda env, settings: [])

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

def test_column_the_database_lacks_is_named(run, bot_conn, tmp_path, monkeypatch, capsys):
    """Exit 1 when sql/schema.sql has a column or table no migration built here"""
    import predeploy_check
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE tickers\n(\n    ticker_id INT NOT NULL,\n    [brand_new] INT NULL,\n"
                      "    CONSTRAINT pk_tickers PRIMARY KEY (ticker_id)\n);\n"
                      "CREATE TABLE new_table\n(\n    new_id INT NOT NULL,\n    other INT NULL\n);\n", "utf-8")
    monkeypatch.setattr(predeploy_check, "SCHEMA_FILE", schema)

    code = run()

    assert code == 1
    assert "the database is missing (or the bot isn't allowed to see) new_table, tickers.brand_new:" in \
        capsys.readouterr().out

def test_view_and_skip_reason_the_database_lacks_are_named(bot_conn, script, tmp_path, monkeypatch):
    """Name a view of sql/views.sql and a skip reason of the code that this database doesn't have"""
    views = tmp_path / "views.sql"
    views.write_text("CREATE OR ALTER VIEW dbo.v_open_positions\nAS\nSELECT 1\nGO\n"
                     "CREATE OR ALTER VIEW dbo.v_brand_new\nAS\nSELECT 1\nGO\n", "utf-8")
    monkeypatch.setattr(script, "VIEWS_FILE", views)
    monkeypatch.setattr(script, "SKIP_PRIORITY", ("shadow", "brand_new_reason"))

    assert script.missing_parts(bot_conn) == ["skip reason brand_new_reason", "v_brand_new"]

def test_database_built_from_the_migrations_lacks_nothing(bot_conn, script):
    """Find nothing missing in a database built from every migration and view"""
    assert script.missing_parts(bot_conn) == []

@pytest.mark.parametrize("name", ["SCHEMA_FILE", "VIEWS_FILE"])
def test_sql_file_that_lists_nothing_is_an_error(bot_conn, script, tmp_path, monkeypatch, name):
    """Refuse to call the database complete when nothing could be read from a SQL file"""
    empty = tmp_path / "empty.sql"
    empty.write_text("-- nothing here\n", "utf-8")
    monkeypatch.setattr(script, name, empty)

    with pytest.raises(ValueError, match="empty.sql"):
        script.missing_parts(bot_conn)
