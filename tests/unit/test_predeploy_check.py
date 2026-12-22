"""
test_predeploy_check.py
Unit tests for the pre-deploy check's exit codes and what it prints, with a fake environment, database and strategies
"""

#Standard Library
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

#Third Party Libraries
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import AccountStatus
import pandas as pd
import pyodbc
import pytest
import requests

#Local Imports
import credentials
from app import Environment, IdentityError, check_app_settings, configured, secrets_for
from config.constants import DISCORD_ROUTES
from data import get_candles, get_latest_trades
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

NOW = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
ACCOUNT = SimpleNamespace(status="ACTIVE", trading_blocked=False, account_blocked=False, account_number="PA1234567",
                          equity="98765.43", buying_power="55555.55", cash="44444.44")
CALENDAR = {day: {"open": pd.Timestamp(f"{day} 14:30", tz="UTC"), "close": pd.Timestamp(f"{day} 21:00", tz="UTC")}
            for day in (date(2026, 12, 1) + timedelta(days=n) for n in range(40)) if day.weekday() < 5}

def alpaca_error(status, message="refused"):
    """Return the error alpaca-py raises for an HTTP status"""
    return APIError(json.dumps({"code": 40010000, "message": message}),
                    SimpleNamespace(response=SimpleNamespace(status_code=status)))

class FakeTrading:
    """An Alpaca trading client that answers get_account with its account, or raises it"""
    def __init__(self, account=ACCOUNT):
        self.account = account

    def get_account(self):
        if isinstance(self.account, Exception):
            raise self.account
        return self.account

class FakeData:
    """An Alpaca data client that raises one error for every request"""
    def __init__(self, error):
        self.error = error

    def get_stock_bars(self, request):
        raise self.error

    def get_stock_latest_trade(self, request):
        raise self.error

class Recorder:
    """Return one answer (or raise it) and record the arguments of every call"""
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

def discord(answers=None):
    """Return a fake requests.get for Discord: 200 for every URL unless its last part is in answers"""
    def get(url, headers=None, timeout=None):
        answer = (answers or {}).get(url.rsplit("/", 1)[-1], 200)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(status_code=answer, ok=answer == 200)
    return get

@pytest.fixture
def outside():
    """Return the fake Alpaca and Discord, all answering well, as check_connections' keyword arguments"""
    return {"now": NOW, "build_trading": Recorder(FakeTrading()), "build_data": Recorder(object()),
            "calendar": Recorder(CALENDAR), "candles": Recorder({"SPY": [1]}), "latest": Recorder({"SPY": 1}),
            "http_get": discord()}

@pytest.fixture
def script(monkeypatch):
    """Return the script's module, imported without running it"""
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module("predeploy_check")

@pytest.fixture
def run(script, use_secrets, outside):
    """Return a function that runs the check with every secret set; check_connections' keywords change the fakes"""
    use_secrets(SECRETS)
    def start(env="dev", **changes):
        fakes = {**outside, **{key: value for key, value in changes.items() if key in outside}}
        given = {key: value for key, value in changes.items() if key not in outside}
        defaults = {"load": environment, "connect": FakeConnection, "classes": [GoodStrategy], "raw": configured(),
                    "check": lambda conn, strategies, profile, environment: check_classes(strategies, profile, environment),
                    "missing": lambda conn: [],
                    "connections": lambda env, settings: script.check_connections(env, settings, **fakes)}
        return script.main(["--env", env], **{**defaults, **given})
    return start

def found(**changes):
    """Return a check that finds one strategy's row with these changes"""
    def check(conn, strategies, profile, environment):
        return [replace(check_classes(strategies, profile, environment)[0], row_name="good_test", row=ROW, **changes)]
    return check

def test_everything_fine_exits_0(run, capsys):
    """Exit 0 when everything passes, saying what it doesn't check"""
    code = run()

    assert code == 0
    assert ("Result: settings, secrets, strategies and connections passed (not checked: the FMP key, and whether "
            "the bot may post in its Discord channels)" in capsys.readouterr().out)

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

class DevOnlyStrategy(GoodStrategy):
    """Fake strategy limited to dev"""
    ENVIRONMENTS = ("dev",)

class BrokenDevOnlyStrategy(DevOnlyStrategy):
    """Fake dev-only strategy that would also fail its settings check"""
    NAME = "broken_dev_test"
    VERSION = "1.0"

def test_strategy_limited_to_another_environment_passes_as_blocked(run, capsys):
    """Show a strategy whose ENVIRONMENTS leaves this one out as blocked, not as a problem"""
    code = run(env="test", classes=[DevOnlyStrategy])

    assert code == 0
    assert ("BLOCKED  good_test  15Min  no row: ENVIRONMENTS lets it run only in dev, not in test"
            in capsys.readouterr().out)

@pytest.mark.parametrize("holdings", [{"open_positions": 1}, {"working_buys": 1}])
def test_blocked_strategy_holding_anything_is_a_problem(run, capsys, holdings):
    """Exit 1 for a blocked strategy with an open position or a working buy: its sells wouldn't run here"""
    code = run(env="test", classes=[DevOnlyStrategy], check=found(**holdings))

    output = capsys.readouterr().out
    assert code == 1
    assert "PROBLEM  good_test  15Min  live: ENVIRONMENTS lets it run only in dev, not in test (" in output

def test_blocked_strategy_is_reported_before_its_settings_problems(run, capsys):
    """Report only the block for a strategy that can't run here anyway, so a dev-only bug never fails prod's check"""
    code = run(env="test", classes=[GoodStrategy, BrokenDevOnlyStrategy])

    assert code == 0
    assert "BLOCKED  broken_dev_test" in capsys.readouterr().out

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

def test_connections_print_one_line_each(run, capsys):
    """Print the account, the data plan's candles and latest trade, and the Discord token, each on its own line"""
    run()

    output = capsys.readouterr().out
    assert "\nConnections\n" in output
    assert "OK       Alpaca paper keys: account active, trading allowed" in output
    assert "OK       Alpaca data (delayed plan): SPY 15Min candles on sip, 1 candle" in output
    assert "OK       Alpaca data (delayed plan): SPY latest trade on iex, found" in output
    assert "OK       Discord token (dev): accepted" in output

def test_account_number_and_money_are_never_printed(run, capsys):
    """Keep the account number, equity, buying power and cash off the screen"""
    run()

    output = capsys.readouterr().out
    assert all(value not in output for value in ("PA1234567", "98765", "55555", "44444"))

def test_clients_are_built_with_the_bot_share_and_the_environments_data_share(run, outside):
    """Build the paper clients with the bot's share of the trading limit and dev's share of the plan's data limit"""
    settings, _ = check_app_settings(configured(), environment="dev")

    run()

    args, kwargs = outside["build_trading"].calls[0]
    assert (args, kwargs) == ((), {"api_key": SECRETS["ALPACA_API_KEY_PAPER"],
                                   "secret_key": SECRETS["ALPACA_SECRET_KEY_PAPER"], "paper": True,
                                   "max_calls": settings.trading_max_calls("bot", "paper")})
    assert outside["build_data"].calls[0][1] == {"api_key": SECRETS["ALPACA_API_KEY_PAPER"],
                                                 "secret_key": SECRETS["ALPACA_SECRET_KEY_PAPER"],
                                                 "max_calls": settings.data_max_calls}

def test_live_environment_uses_the_live_keys_and_client(run, use_secrets, outside):
    """Check a live environment with its live keys on a live client"""
    live = {name: f"made-up-{name}" for name in secrets_for("prod", "live")}
    use_secrets(live, environment="prod")
    settings, _ = check_app_settings(configured(), environment="prod")

    run(env="prod", load=lambda name: replace(environment(name), trading_mode="live"))

    kwargs = outside["build_trading"].calls[0][1]
    assert kwargs["api_key"] == live["ALPACA_API_KEY_LIVE"] and kwargs["paper"] is False
    assert kwargs["max_calls"] == settings.trading_max_calls("bot", "live")
    assert outside["build_data"].calls[0][1]["max_calls"] == settings.data_max_calls

def test_data_is_asked_for_the_plan_smallest_time_frame_of_the_market_ticker(run, outside):
    """Ask for one closed candle of the market ticker at the plan's smallest time frame, and its latest trade"""
    run()

    args, _ = outside["candles"].calls[0]
    assert args[1:4] == (["SPY"], "15Min", 1) and args[5] == NOW and args[6] == CALENDAR
    assert outside["latest"].calls[0][0][1:] == (["SPY"], "iex")

@pytest.mark.parametrize("status", [401, 403])
def test_refused_keys_exit_1_and_skip_the_data(run, outside, capsys, status):
    """Exit 1 when Alpaca refuses the keys, and don't ask for data with the same keys"""
    code = run(build_trading=Recorder(FakeTrading(alpaca_error(status, "forbidden"))))

    output = capsys.readouterr().out
    assert code == 1
    assert f"PROBLEM  Alpaca paper keys: refused ({status}" in output
    assert "MISSING  Alpaca data: not checked, the keys were refused" in output
    assert outside["calendar"].calls == [] and outside["candles"].calls == []
    assert "OK       Discord token (dev): accepted" in output

@pytest.mark.parametrize("error", [alpaca_error(503), alpaca_error(429), requests.ConnectionError("reset")])
def test_alpaca_not_answering_exits_3_and_still_tries_the_data(run, outside, capsys, error):
    """Exit 3, not 1, when Alpaca doesn't answer, and still check the data"""
    code = run(build_trading=Recorder(FakeTrading(error)))

    output = capsys.readouterr().out
    assert code == 3
    assert "MISSING  Alpaca paper keys: didn't answer" in output
    assert len(outside["candles"].calls) == 1

@pytest.mark.parametrize("changes, said", [({"status": "ACCOUNT_UPDATED"}, "account status ACCOUNT_UPDATED"),
                                           ({"trading_blocked": True}, "trading is blocked"),
                                           ({"account_blocked": True}, "the account is blocked")])
def test_account_that_cannot_trade_exits_1(run, capsys, changes, said):
    """Exit 1 for an account that isn't active or is blocked, and still check the data"""
    account = SimpleNamespace(**{**vars(ACCOUNT), **changes})

    code = run(build_trading=Recorder(FakeTrading(account)))

    output = capsys.readouterr().out
    assert code == 1
    assert f"PROBLEM  Alpaca paper keys: accepted, but {said}" in output
    assert "OK       Alpaca data (delayed plan): SPY 15Min candles" in output

def test_account_that_cannot_be_read_exits_3(run, capsys):
    """Exit 3 when the account's answer is missing a field: nothing was proved either way"""
    code = run(build_trading=Recorder(FakeTrading(SimpleNamespace(status="ACTIVE"))))

    assert code == 3
    assert "MISSING  Alpaca paper keys: the account's answer couldn't be read" in capsys.readouterr().out

def test_data_plan_the_subscription_refuses_exits_1(run, capsys):
    """Exit 1 when Alpaca refuses the plan's feed, through the bot's own candle and price code"""
    data = FakeData(alpaca_error(403, "subscription does not permit querying recent SIP data"))

    code = run(build_data=Recorder(data), candles=get_candles, latest=get_latest_trades)

    output = capsys.readouterr().out
    assert code == 1
    assert "PROBLEM  Alpaca data (delayed plan): SPY 15Min candles on sip: refused (403" in output
    assert "PROBLEM  Alpaca data (delayed plan): SPY latest trade on iex: refused (403" in output
    assert "subscription does not permit" in output

def test_data_not_answering_exits_3(run, capsys):
    """Exit 3 when the data API times out, through the bot's own candle and price code"""
    data = FakeData(requests.Timeout("read timed out"))

    code = run(build_data=Recorder(data), candles=get_candles, latest=get_latest_trades)

    output = capsys.readouterr().out
    assert code == 3
    assert "MISSING  Alpaca data (delayed plan): SPY 15Min candles on sip: didn't answer" in output
    assert "MISSING  Alpaca data (delayed plan): SPY latest trade on iex: didn't answer" in output

def test_no_candle_or_trade_yet_is_not_a_problem(run, capsys):
    """Pass when Alpaca answers with nothing (a weekend or holiday): only a refusal is a problem"""
    code = run(candles=Recorder({}), latest=Recorder({}))

    output = capsys.readouterr().out
    assert code == 0
    assert "SPY 15Min candles on sip, none yet" in output and "SPY latest trade on iex, none yet" in output

@pytest.mark.parametrize("answer, code, status", [({}, 3, "MISSING"), (alpaca_error(403), 1, "PROBLEM")])
def test_calendar_that_does_not_load_skips_the_candles(run, outside, capsys, answer, code, status):
    """Report a calendar that didn't load and leave the candles unchecked, still asking for the latest trade"""
    result = run(calendar=Recorder(answer))

    output = capsys.readouterr().out
    assert result == code
    assert f"{status:<8} Alpaca calendar" in output
    assert "SPY 15Min candles on sip: not checked, no calendar" in output
    assert outside["candles"].calls == [] and len(outside["latest"].calls) == 1

def test_missing_alpaca_keys_are_not_checked(run, use_secrets, outside, capsys):
    """Ask Alpaca nothing without the keys, and say so: the missing secret is already a problem"""
    use_secrets({name: value for name, value in SECRETS.items() if name != "ALPACA_SECRET_KEY_PAPER"})

    code = run()

    output = capsys.readouterr().out
    assert code == 1
    assert "MISSING  Alpaca paper: not checked, its keys aren't set" in output
    assert outside["build_trading"].calls == []
    assert "OK       Discord token (dev): accepted" in output

def test_refused_discord_channel_exits_1(run, capsys):
    """Exit 1 when Discord refuses a channel set for the environment"""
    critical = DISCORD_ROUTES["dev"]["critical"]

    code = run(http_get=discord({critical: 404}))

    assert code == 1
    assert "wrong channel ID" in capsys.readouterr().out

def test_discord_not_answering_exits_3(run, capsys):
    """Exit 3 when Discord doesn't answer"""
    code = run(http_get=discord({"@me": requests.Timeout("read timed out")}))

    assert code == 3
    assert "MISSING  Discord token (dev): didn't answer" in capsys.readouterr().out

def test_discord_is_checked_after_alpaca_breaks(run, capsys):
    """Check Discord even when every Alpaca call fails"""
    run(build_trading=Recorder(FakeTrading(requests.ConnectionError("reset"))))

    assert "OK       Discord token (dev): accepted" in capsys.readouterr().out

def test_calendar_reaches_back_far_enough_for_one_candle_with_no_margin(run, outside):
    """Ask for a calendar holding the trading days one candle needs, even on a Saturday with no margin days"""
    saturday = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)

    run(raw={**configured(), "CALENDAR_MARGIN_DAYS": 0}, now=saturday)

    (trading, start, end), _ = outside["calendar"].calls[0]
    past_weekdays = [start + timedelta(days=n) for n in range((date(2026, 12, 19) - start).days + 1)]
    assert sum(day.weekday() < 5 for day in past_weekdays) >= 2
    assert end > date(2026, 12, 19)
    assert trading is outside["build_trading"].answer

def test_calendar_uses_the_new_york_date(run, outside):
    """Count the calendar from New York's date, not UTC's, late in the evening"""
    evening = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)

    run(raw={**configured(), "CALENDAR_MARGIN_DAYS": 0}, now=evening)

    (_, start, end), _ = outside["calendar"].calls[0]
    run(raw={**configured(), "CALENDAR_MARGIN_DAYS": 0}, now=evening + timedelta(hours=5))
    (_, next_start, next_end), _ = outside["calendar"].calls[1]
    assert (next_start - start, next_end - end) == (timedelta(days=1), timedelta(days=1))

@pytest.mark.parametrize("raw, code", [({}, 3), ({"MARKET_DATA_PLAN": "delyaed"}, 1)])
def test_unreadable_data_answer_keeps_the_other_lines_and_the_verdict(run, capsys, raw, code):
    """Report a candle call that raises a non-Alpaca error as not checked, keeping Discord and an earlier problem"""
    result = run(raw={**configured(), **raw}, candles=Recorder(ValueError("Calendar has 1 trading days")))

    output = capsys.readouterr().out
    assert result == code
    assert "candles on sip: answer couldn't be read (ValueError: Calendar has 1 trading days)" in output
    assert "OK       Discord token (dev): accepted" in output

def test_unreadable_latest_trade_says_so(run, capsys):
    """Say a latest trade that came back unreadable couldn't be read, not that Alpaca didn't answer"""
    data = SimpleNamespace(get_stock_latest_trade=lambda request: None)

    code = run(build_data=Recorder(data), latest=get_latest_trades)

    assert code == 3
    assert "SPY latest trade on iex: answer couldn't be read (AttributeError" in capsys.readouterr().out

def test_account_answer_that_cannot_be_parsed_is_not_checked(run, capsys):
    """Mark the keys not checked when alpaca-py can't parse the account it got back"""
    code = run(build_trading=Recorder(FakeTrading(ValueError("1 validation error for TradeAccount"))))

    assert code == 3
    assert "MISSING  Alpaca paper keys: answer couldn't be read (ValueError" in capsys.readouterr().out

@pytest.mark.parametrize("classes, code", [([GoodStrategy], 3), ([GoodStrategy, BrokenStrategy], 1)])
def test_alpaca_check_that_breaks_keeps_discord_and_the_verdict(run, capsys, classes, code):
    """Keep Discord's lines and an earlier problem's exit 1 when the Alpaca check itself breaks"""
    result = run(classes=classes, build_trading=Recorder(AttributeError("TradingClient has no _session")))

    output = capsys.readouterr().out
    assert result == code
    assert "MISSING  Alpaca: the check itself failed (AttributeError: TradingClient has no _session)" in output
    assert "OK       Discord token (dev): accepted" in output

def test_live_plan_asks_for_its_own_time_frame_and_feeds(run, outside, capsys):
    """Ask for one-minute candles and the latest trade on sip when the plan is live"""
    run(raw={**configured(), "MARKET_DATA_PLAN": "live"})

    output = capsys.readouterr().out
    assert outside["candles"].calls[0][0][2] == "1Min"
    assert outside["latest"].calls[0][0][2] == "sip"
    assert "Alpaca data (live plan): SPY 1Min candles on sip" in output
    assert "Alpaca data (live plan): SPY latest trade on sip" in output

def test_missing_discord_token_is_not_checked_and_alpaca_still_is(run, use_secrets, capsys):
    """Say Discord wasn't checked without its token, and still check Alpaca"""
    use_secrets({name: value for name, value in SECRETS.items() if name != "DISCORD_BOT_TOKEN"})

    code = run()

    output = capsys.readouterr().out
    assert code == 1
    assert "MISSING  Discord: not checked, DISCORD_BOT_TOKEN isn't set" in output
    assert "OK       Alpaca paper keys: account active, trading allowed" in output

@pytest.mark.parametrize("trading", [FakeTrading(SimpleNamespace(**{**vars(ACCOUNT), "trading_blocked": True})),
                                     FakeTrading(alpaca_error(401, f"bad key {SECRETS['ALPACA_API_KEY_PAPER']}")),
                                     FakeTrading(requests.ConnectionError(SECRETS["ALPACA_SECRET_KEY_PAPER"]))])
def test_keys_and_money_are_never_printed_on_a_failure(run, capsys, trading):
    """Keep the keys, the account number and the money off the screen when the account check fails"""
    run(build_trading=Recorder(trading))

    output = capsys.readouterr().out
    assert all(value not in output for value in ("PA1234567", "98765", "55555", "44444",
                                                 SECRETS["ALPACA_API_KEY_PAPER"], SECRETS["ALPACA_SECRET_KEY_PAPER"]))

def test_account_status_from_alpaca_is_named_by_its_value(run, capsys):
    """Name an inactive status by its value, as alpaca-py sends it, not as the enum's name"""
    account = SimpleNamespace(**{**vars(ACCOUNT), "status": AccountStatus.ACCOUNT_UPDATED})

    run(build_trading=Recorder(FakeTrading(account)))

    assert "accepted, but account status ACCOUNT_UPDATED" in capsys.readouterr().out
