"""
test_predeploy_check.py
Unit tests for the pre-deploy check's exit codes and what it prints, with a fake environment, database and strategies
"""

#Standard Library
from dataclasses import replace
import importlib
from pathlib import Path

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
import credentials
from app import Environment, IdentityError, configured, secrets_for
from storage.connections import DatabaseNotConfigured
from strategies import Strategy, check_classes

TOOLS = Path(__file__).resolve().parents[2] / "scripts" / "tools"

class GoodStrategy(Strategy):
    """Fake strategy that passes every check"""
    NAME = "good_test"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 20
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return None

class BrokenStrategy(GoodStrategy):
    """Fake strategy that fails check_settings"""
    NAME = "broken_test"
    VERSION = "1.0"

class UnbuildableStrategy(GoodStrategy):
    """Fake strategy whose constructor raises"""
    NAME = "unbuildable_test"

    def __init__(self):
        raise KeyError("window")

class FakeConnection:
    """A database connection that only remembers whether it was closed"""

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

ROW = {"strategy_id": 7, "time_frame": "15Min", "default_holding_type": "day", "budget": 1234, "mode": "live"}

SECRETS = {name: f"made-up-{name}" for name in secrets_for("dev", "paper")}

def environment(name, problems=()):
    """Return a loaded paper environment"""
    return Environment(name=name, trading_mode="paper", settings_file=f".env.{name}", problems=tuple(problems))

def database_down():
    """Fail like a database that can't be reached"""
    raise pyodbc.OperationalError("08001", "server not found")

@pytest.fixture
def script(monkeypatch):
    """Return the script's module, imported without running it"""
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module("predeploy_check")

@pytest.fixture
def run(script, use_secrets):
    """Return a function that runs the check on one good new strategy with every secret set, unless told otherwise"""
    use_secrets(SECRETS)
    def start(env="dev", **changes):
        outside = {"load": environment, "connect": FakeConnection, "classes": [GoodStrategy], "raw": configured(),
                   "check": lambda conn, strategies, profile: check_classes(strategies, profile),
                   "missing": lambda conn: []}
        return script.main(["--env", env], **{**outside, **changes})
    return start

def found(**changes):
    """Return a check that finds one strategy's row with these changes"""
    def check(conn, strategies, profile):
        return [replace(check_classes(strategies, profile)[0], row_name="good_test", row=ROW, **changes)]
    return check

def test_everything_fine_exits_0(run, capsys):
    """Exit 0 when everything passes, saying what it doesn't check"""
    code = run()

    assert code == 0
    assert ("Result: settings, secrets and strategies passed (the Alpaca and Discord connections aren't checked)"
            in capsys.readouterr().out)

def test_new_strategy_passes_with_a_note(run, capsys):
    """Pass a strategy with no row, saying startup will register it"""
    run()

    assert "OK       good_test  15Min  new: will be registered in shadow mode" in capsys.readouterr().out

def test_strategy_with_a_row_shows_its_mode_and_never_its_budget(run, capsys):
    """Print a strategy's mode and time frame, not the money in its row"""
    code = run(check=found())

    output = capsys.readouterr().out
    assert code == 0
    assert "OK       good_test  15Min  live" in output
    assert "1234" not in output

def test_skipped_strategy_exits_1_with_its_reason(run, capsys):
    """Exit 1 and print why when startup would skip a strategy"""
    code = run(classes=[GoodStrategy, BrokenStrategy])

    output = capsys.readouterr().out
    assert code == 1
    assert "PROBLEM  broken_test" in output and "VERSION '1.0' is invalid" in output
    assert "OK       good_test" in output

def test_skipped_strategy_holding_positions_says_so(run, capsys):
    """Print a skipped strategy's open positions and working buys: its sells wouldn't run"""
    code = run(check=found(reason="bad settings", open_positions=2, working_buys=1))

    assert code == 1
    assert "bad settings (2 open position(s), 1 working buy(s): its sells won't run)" in capsys.readouterr().out

def test_strategy_that_cannot_be_built_exits_1(run, capsys):
    """Exit 1 when a class's constructor raises, and still check the others"""
    code = run(classes=[UnbuildableStrategy, GoodStrategy])

    output = capsys.readouterr().out
    assert code == 1
    assert "UnbuildableStrategy couldn't be built" in output and "OK       good_test" in output

def test_bad_app_setting_exits_1(run, capsys):
    """Exit 1 for a bad app setting, since the bot would run on its fallback"""
    code = run(raw={**configured(), "MARKET_DATA_PLAN": "delyaed"})

    assert code == 1
    assert "PROBLEM  MARKET_DATA_PLAN 'delyaed'" in capsys.readouterr().out

def test_settings_file_problem_exits_1(run, capsys):
    """Exit 1 for a problem in the environment's settings file"""
    code = run(load=lambda name: environment(name, ["DB_NAME is missing"]))

    assert code == 1
    assert "PROBLEM  DB_NAME is missing" in capsys.readouterr().out

@pytest.mark.parametrize("error", [pyodbc.OperationalError("08001", "server not found"),
                                   credentials.MissingSecret("DB_PASSWORD isn't in the keyring"),
                                   DatabaseNotConfigured("DB_NAME is missing")])
def test_database_down_exits_3_after_checking_the_classes(run, capsys, error):
    """Exit 3 when the rows can't be read, with the classes still checked and none called new"""
    def connect():
        raise error

    code = run(connect=connect)

    output = capsys.readouterr().out
    assert code == 3
    assert "CLASS OK good_test  15Min  row not checked" in output
    assert "will be registered" not in output
    assert "Result: not fully checked" in output

def test_problem_wins_over_a_database_that_is_down(run):
    """Exit 1, not 3, when a class is broken and the rows can't be read"""
    code = run(connect=database_down, classes=[BrokenStrategy])

    assert code == 1

def test_database_failing_mid_check_exits_3_and_closes_the_connection(run):
    """Exit 3 when a read fails after connecting, with the connection closed"""
    conn = FakeConnection()

    code = run(connect=lambda: conn, check=lambda *_: database_down())

    assert code == 3
    assert conn.closed

def test_database_refusing_a_read_exits_1(run, capsys):
    """Exit 1 for a missing grant or table: no strategy would load, and waiting won't fix it"""
    def refused(*_):
        raise pyodbc.ProgrammingError("42000", "SELECT permission was denied on v_open_positions")

    code = run(check=refused)

    output = capsys.readouterr().out
    assert code == 1
    assert "PROBLEM  the database refused a read" in output and "permission was denied" in output
    assert "CLASS OK good_test" in output

def test_database_behind_the_code_exits_1(run, capsys):
    """Exit 1 naming what the database lacks: a migration wasn't run, so the bot's saves would fail"""
    code = run(missing=lambda conn: ["fill_catch_up", "positions.closing_reason"])

    assert code == 1
    assert ("PROBLEM  the database is missing (or the bot isn't allowed to see) fill_catch_up, "
            "positions.closing_reason: run the new files in sql/migrations, then sql/views.sql"
            ) in capsys.readouterr().out

@pytest.mark.parametrize("error", [pyodbc.ProgrammingError("42000", "permission denied on INFORMATION_SCHEMA"),
                                   ValueError("schema.sql lists no tables")])
def test_schema_that_cannot_be_compared_exits_3_and_still_checks_the_strategies(run, capsys, error):
    """Say the tables weren't compared, not that no strategy would load, and still read the strategies' rows"""
    def broken(conn):
        raise error

    code = run(missing=broken, check=found())

    output = capsys.readouterr().out
    assert code == 3
    assert "MISSING  the tables and views weren't compared" in output and str(error) in output
    assert "OK       good_test  15Min  live" in output and "no strategy would load" not in output

def test_connection_that_fails_to_close_keeps_the_result(run, capsys):
    """Keep the rows already read when closing the connection fails"""
    conn = FakeConnection()
    conn.close = database_down

    code = run(connect=lambda: conn, check=found())

    assert code == 0
    assert "OK       good_test  15Min  live" in capsys.readouterr().out

def test_missing_secret_exits_1(run, use_secrets, capsys):
    """Exit 1 when a secret the bot needs isn't in the store: without its Alpaca keys it would only wait"""
    use_secrets({name: value for name, value in SECRETS.items() if name != "ALPACA_API_KEY_PAPER"})

    code = run()

    assert code == 1
    assert "PROBLEM  ALPACA_API_KEY_PAPER isn't in" in capsys.readouterr().out

def test_secret_both_processes_miss_is_printed_once(run, use_secrets, capsys):
    """Print a missing secret the bot and the fill stream share once"""
    use_secrets({name: value for name, value in SECRETS.items() if name != "DISCORD_BOT_TOKEN"})

    run()

    assert capsys.readouterr().out.count("DISCORD_BOT_TOKEN isn't in") == 1

def test_output_hides_secrets(run, capsys):
    """Hide a secret's value wherever it turns up in a problem"""
    secret = SECRETS["DB_PASSWORD"]

    run(load=lambda name: environment(name, [f"DB_NAME {secret} is wrong"]))

    output = capsys.readouterr().out
    assert "DB_NAME ******** is wrong" in output
    assert secret not in output

def test_crash_exits_3_with_a_masked_message(run, capsys):
    """Exit 3 and name the error, masked, when the check itself breaks: nothing was proved either way"""
    def crash(*_):
        raise KeyError(SECRETS["DB_PASSWORD"])

    code = run(check=crash)

    output = capsys.readouterr().out
    assert code == 3
    assert "the check itself failed (KeyError" in output and "Result: not fully checked" in output
    assert SECRETS["DB_PASSWORD"] not in output

def test_strategies_are_checked_against_the_fallback_plan(run, capsys):
    """Check the strategies even after a bad data plan, against the plan the bot would fall back to"""
    fast = type("FastStrategy", (GoodStrategy,), {"NAME": "fast_test", "TIME_FRAME": "1Min"})

    run(raw={**configured(), "MARKET_DATA_PLAN": "delyaed"}, classes=[GoodStrategy, fast])

    output = capsys.readouterr().out
    assert "OK       good_test" in output
    assert "PROBLEM  fast_test" in output and "minimum of 15 minutes" in output

def test_connection_is_closed_after_the_check(run):
    """Close the connection once the strategies are checked"""
    conn = FakeConnection()

    run(connect=lambda: conn)

    assert conn.closed

def test_no_strategies_exits_3(run, capsys):
    """Exit 3 when there are no strategy classes: an empty check isn't a pass"""
    code = run(classes=[])

    assert code == 3
    assert "strategies.ALL is empty" in capsys.readouterr().out

def test_environment_that_does_not_load_exits_78(run, capsys):
    """Exit 78 on an identity problem, before connecting to anything"""
    def refuse(name):
        raise IdentityError("TRADING_MODE is missing")

    code = run(load=refuse, connect=lambda: pytest.fail("connected after a refusal"))

    assert code == 78
    assert "TRADING_MODE is missing" in capsys.readouterr().out

@pytest.mark.parametrize("env", ["dev", "test", "prod"])
def test_loads_the_environment_it_was_asked_for(run, env):
    """Load the environment named by --env and no other"""
    loaded = []

    run(env=env, load=lambda name: loaded.append(name) or environment(name))

    assert loaded == [env]

def test_environment_must_be_named(script):
    """Refuse to guess the environment when --env is left out"""
    with pytest.raises(SystemExit, match="2"):
        script.main([])
