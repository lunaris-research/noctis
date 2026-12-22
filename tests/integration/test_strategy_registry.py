"""
test_strategy_registry.py
Integration tests for strategies/registry.py against noctis_test
"""

#Standard Library
from datetime import date, datetime

#Local Imports
from strategies.base import Strategy
from strategies.registry import check_strategies, load_strategies, save_loaded, skip_alert
from storage.orders import insert_order
from storage.strategies import get_strategy_rows, register_strategy
from storage.watchlist import get_or_create_ticker

DELAYED_PROFILE = {"feed": "sip", "lag_minutes": 15, "min_time_frame_minutes": 15}

class RsiStrategy(Strategy):
    """Fake valid day strategy"""
    NAME = "rsi_test"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 20
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return None

class EmaStrategy(RsiStrategy):
    """Fake second valid day strategy"""
    NAME = "ema_test"

class BrokenStrategy(RsiStrategy):
    """Fake strategy that fails check_settings"""
    NAME = "broken_test"
    TIME_FRAME = "5Min"

class CrashingCheckStrategy(RsiStrategy):
    """Fake strategy whose check_settings raises a bug, not a ValueError"""
    NAME = "crashing_test"

    def check_settings(self, profile):
        raise KeyError("lookback")

class SilentRefusalStrategy(RsiStrategy):
    """Fake strategy whose check_settings refuses without a message"""

    def check_settings(self, profile):
        raise ValueError

class NamelessStrategy(RsiStrategy):
    """Fake strategy with no NAME"""
    NAME = None

class CopiedNameStrategy(RsiStrategy):
    """Fake strategy that reuses RsiStrategy's NAME"""

class LongNameStrategy(RsiStrategy):
    """Fake strategy whose NAME is longer than its column"""
    NAME = "r" * 51

class LongestNameStrategy(RsiStrategy):
    """Fake strategy whose NAME just fits its column"""
    NAME = "r" * 50

class ListNameStrategy(RsiStrategy):
    """Fake strategy whose NAME is a list"""
    NAME = ["rsi_test"]

class CapitalNameStrategy(RsiStrategy):
    """Fake strategy whose NAME is RsiStrategy's in capitals"""
    NAME = "RSI_TEST"

def as_admin(conn, sql, params=()):
    """Run one statement as the admin (the bot has no UPDATE on strategies), then switch back"""
    conn.execute("REVERT;")
    conn.execute(sql, params)
    conn.execute("EXECUTE AS USER = 'test_bot';")

def skip_events(conn):
    """Return every strategy_skipped event"""
    return conn.execute("SELECT details, strategy_id FROM bot_events "
                        "WHERE event_type = 'strategy_skipped' ORDER BY bot_event_id").fetchall()

def loaded_events(conn):
    """Return (strategy_id, details) of every strategy_loaded event"""
    rows = conn.execute("SELECT strategy_id, details FROM bot_events "
                        "WHERE event_type = 'strategy_loaded' ORDER BY bot_event_id").fetchall()
    return [(row.strategy_id, row.details) for row in rows]

def test_new_strategy_is_registered_and_can_run(bot_conn):
    """Register a new strategy (shadow, budget 0) and include it in runnable"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    row = get_strategy_rows(bot_conn)["rsi_test"]

    assert list(runnable) == ["rsi_test"] and skipped == []
    assert row["mode"] == "shadow" and row["budget"] == 0

def test_matching_strategy_runs_without_registering_again(bot_conn):
    """Run a strategy whose class matches its row, without a second insert"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"] and skipped == []
    assert bot_conn.execute("SELECT COUNT(*) FROM strategies WHERE strategy = 'rsi_test'").fetchone()[0] == 1

def test_each_loaded_strategy_saves_its_version(bot_conn):
    """Save one strategy_loaded event per runnable strategy, a new one included, with its row and version"""
    register_strategy(bot_conn, "rsi_test", "15Min", "day")
    newer = type("NewerEma", (EmaStrategy,), {"VERSION": "1.2.0"})
    runnable, _ = load_strategies(bot_conn, [RsiStrategy(), newer()], DELAYED_PROFILE, "dev")

    missing = save_loaded(bot_conn, runnable)

    rows = get_strategy_rows(bot_conn)
    assert missing == []
    assert loaded_events(bot_conn) == [(rows["rsi_test"]["strategy_id"], "1.0.0"),
                                       (rows["ema_test"]["strategy_id"], "1.2.0")]

def test_off_strategy_is_loaded(bot_conn):
    """Save strategy_loaded for an off strategy too: it's loaded so its sells run"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'rsi_test'")
    runnable, _ = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    save_loaded(bot_conn, runnable)

    assert [details for _, details in loaded_events(bot_conn)] == ["1.0.0"]

def test_loading_saves_no_loaded_event(bot_conn):
    """Leave strategy_loaded to save_loaded, which the daily job calls"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert loaded_events(bot_conn) == []

def test_strategy_without_a_row_is_left_out_and_the_others_saved(bot_conn):
    """Return a runnable strategy whose row is gone instead of failing the rest"""
    runnable, _ = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    missing = save_loaded(bot_conn, {**runnable, "ema_test": EmaStrategy()})

    assert missing == ["ema_test"]
    assert loaded_events(bot_conn) == [(get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"], "1.0.0")]

def test_row_mismatch_skips_only_that_strategy(bot_conn):
    """Skip a strategy whose row has a different time frame and keep running the others"""
    load_strategies(bot_conn, [RsiStrategy(), EmaStrategy()], DELAYED_PROFILE, "dev")
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), EmaStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["ema_test"]
    assert skipped[0]["name"] == "rsi_test"
    assert skipped[0]["reason"] == "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table"

def test_every_row_difference_is_reported(bot_conn):
    """Report a time frame and a holding type difference together"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min', default_holding_type = 'swing' "
                       "WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert "TIME_FRAME is '15Min'" in skipped[0]["reason"]
    assert "DEFAULT_HOLDING_TYPE is 'day'" in skipped[0]["reason"]

def test_skip_saves_bot_event_with_strategy_id(bot_conn):
    """Save one strategy_skipped event pointing at the skipped strategy's row"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    events = skip_events(bot_conn)
    assert len(events) == 1
    assert events[0].strategy_id == get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    assert events[0].details.startswith("rsi_test: TIME_FRAME is '15Min'")

def test_failed_check_settings_skips_without_registering(bot_conn):
    """Skip a strategy that fails check_settings and don't give it a row"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), BrokenStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert skipped[0]["name"] == "broken_test"
    assert "TIME_FRAME '5Min' is shorter than the market data plan's minimum" in skipped[0]["reason"]
    assert "broken_test" not in get_strategy_rows(bot_conn)
    assert skip_events(bot_conn)[0].strategy_id is None

def test_shared_name_skips_both_classes(bot_conn):
    """Skip every class that shares a NAME, so two strategies never share one row"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), CopiedNameStrategy()], DELAYED_PROFILE, "dev")

    assert runnable == {}
    assert [skip["name"] for skip in skipped] == ["rsi_test", "rsi_test"]
    assert "used by more than one strategy class" in skipped[0]["reason"]

def test_shared_name_reason_lists_every_class(bot_conn):
    """Name every class that shares the NAME, so the alert says which classes to fix"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), CopiedNameStrategy()], DELAYED_PROFILE, "dev")

    assert skipped[0]["reason"] == "NAME 'rsi_test' is used by more than one strategy class (RsiStrategy, CopiedNameStrategy)"

def test_live_row_without_class_is_reported(bot_conn):
    """Report a live row that no strategy class uses"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'live' WHERE strategy = 'deleted_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert skipped[0]["name"] == "deleted_test"
    assert skipped[0]["reason"] == "is in live mode in the strategies table but no strategy class has this name"

def test_shadow_row_without_class_is_reported(bot_conn):
    """Report a shadow row that no strategy class uses"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert [skip["name"] for skip in skipped] == ["deleted_test"]
    assert skipped[0]["reason"].startswith("is in shadow mode")

def test_off_rows_without_class_are_ignored(bot_conn):
    """Leave off rows with no class alone (e.g. the manual and unknown seed rows)"""
    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert runnable == {} and skipped == []

def test_skip_counts_open_positions(bot_conn):
    """Count a skipped strategy's open positions so the alert can warn about them"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    ticker_id = get_or_create_ticker(bot_conn, "AAPL", date(2026, 10, 19))
    bot_conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, [status], entry_quantity, "
                     "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 10, 100, ?, ?)",
                     (datetime(2026, 10, 19, 14, 0), strategy_id, ticker_id))
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert skipped[0]["open_positions"] == 1

def held_position(conn, strategy_id: int):
    """Save one open day position of 10 AAPL for the strategy"""
    ticker_id = get_or_create_ticker(conn, "AAPL", date(2026, 10, 19))
    conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, [status], entry_quantity, "
                 "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 10, 100, ?, ?)",
                 (datetime(2026, 10, 19, 14, 0), strategy_id, ticker_id))

def test_skip_counts_working_buy_orders(bot_conn):
    """Count a skipped strategy's buys still working at Alpaca and not its finished ones"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    ticker_id = get_or_create_ticker(bot_conn, "AAPL", date(2026, 10, 19))
    for number, status in enumerate(("accepted", "filled", "canceled")):
        insert_order(bot_conn, client_order_id=f"buy-{number}", side="buy", quantity=5, order_type="market",
                     time_in_force="day", submitted_at=datetime(2026, 10, 19, 14, 0), status=status,
                     strategy_id=strategy_id, ticker_id=ticker_id)
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    _, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert skipped[0]["working_buys"] == 1

def test_off_row_without_class_holding_positions_is_skipped(bot_conn):
    """Skip and report an off row with no class while it holds positions"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")
    held_position(bot_conn, get_strategy_rows(bot_conn)["deleted_test"]["strategy_id"])

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert [(skip["name"], skip["reason"], skip["open_positions"]) for skip in skipped] == [
        ("deleted_test", "is in off mode in the strategies table but no strategy class has this name", 1)]

def working_order(conn, strategy_id: int, number: int, side="buy", parent_order_id=None) -> int:
    """Save one accepted order of the strategy (a bracket leg when parent_order_id is given); returns its order_id"""
    return insert_order(conn, client_order_id=f"order-{number}", side=side, quantity=5, order_type="market",
                        time_in_force="day", submitted_at=datetime(2026, 10, 19, 14, 0), status="accepted",
                        strategy_id=strategy_id, ticker_id=get_or_create_ticker(conn, "AAPL", date(2026, 10, 19)),
                        parent_order_id=parent_order_id)

def test_off_row_without_class_with_a_working_buy_is_skipped(bot_conn):
    """Skip and report an off row with no class while one of its buys still works: if it fills, its sells can't run"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")
    working_order(bot_conn, get_strategy_rows(bot_conn)["deleted_test"]["strategy_id"], 1)

    _, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert [(skip["name"], skip["open_positions"], skip["working_buys"]) for skip in skipped] == [
        ("deleted_test", 0, 1)]

def test_off_row_without_class_holding_nothing_is_not_skipped(bot_conn):
    """Leave an off row with no class alone while it holds nothing and has no buy working"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")

    _, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert skipped == []

def test_working_sells_and_bracket_legs_are_not_counted_as_working_buys(bot_conn):
    """Count only a strategy's own buy orders still working, not its sells or a buy's bracket legs"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    parent = working_order(bot_conn, strategy_id, 1)
    working_order(bot_conn, strategy_id, 2, side="sell", parent_order_id=parent)
    working_order(bot_conn, strategy_id, 3, side="sell")
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    _, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert skipped[0]["working_buys"] == 1

def test_seeded_manual_row_holding_positions_is_never_skipped(bot_conn):
    """Leave the manual and unknown seed rows alone even while they hold positions: they never have a class"""
    held_position(bot_conn, get_strategy_rows(bot_conn)["manual"]["strategy_id"])
    held_position(bot_conn, get_strategy_rows(bot_conn)["unknown"]["strategy_id"])

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE, "dev")

    assert skipped == []

def test_skip_alert_names_working_buys():
    """Warn about a skipped strategy's working buys: if one fills, its sells won't run"""
    message = skip_alert([{"name": "rsi_test", "reason": "bad settings", "open_positions": 0, "working_buys": 2}])

    assert ("- rsi_test: bad settings. It has 2 buy order(s) still working: if one fills, its sells won't run until "
            "this is fixed.") in message

def test_skip_alert_lists_every_skip_and_open_positions():
    """Build one message naming every skipped strategy and warning about open positions"""
    skipped = [{"name": "rsi_test", "reason": "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table",
                "open_positions": 2, "working_buys": 0},
               {"name": "broken_test", "reason": "bad settings", "open_positions": 0, "working_buys": 0}]

    message = skip_alert(skipped)

    assert message.startswith("2 strategy(s) skipped at startup. The others are running.")
    assert "- rsi_test: TIME_FRAME is '15Min'" in message
    assert "It holds 2 open position(s): its sells won't run until this is fixed." in message
    assert "- broken_test: bad settings\n" in message

def test_skip_alert_is_none_when_nothing_skipped():
    """Return None so the caller sends nothing when every strategy loaded"""
    assert skip_alert([]) is None

def test_strategy_whose_check_raises_a_bug_is_skipped_and_the_others_load(bot_conn):
    """Skip a strategy whose check_settings raises a bug, with the error as its reason, and load the others"""

    runnable, skipped = load_strategies(bot_conn, [CrashingCheckStrategy(), RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert [(skip["name"], skip["reason"]) for skip in skipped] == [
        ("crashing_test", "check_settings raised KeyError: 'lookback'")]

def test_name_too_long_for_its_column_skips_only_that_strategy(bot_conn):
    """Skip a strategy whose NAME doesn't fit the strategies table and load the others"""
    runnable, skipped = load_strategies(bot_conn, [LongNameStrategy(), RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert [skip["name"] for skip in skipped] == [LongNameStrategy.NAME]

def test_name_that_is_not_text_skips_only_that_strategy(bot_conn):
    """Skip a strategy whose NAME is a list, under its class name, and load the others"""
    runnable, skipped = load_strategies(bot_conn, [ListNameStrategy(), RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert [skip["name"] for skip in skipped] == ["ListNameStrategy"]

def test_name_in_other_capitals_than_its_row_is_not_runnable(bot_conn):
    """Skip a class whose NAME differs from its row only in capitals: the cycle could never find it"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    runnable, skipped = load_strategies(bot_conn, [CapitalNameStrategy()], DELAYED_PROFILE, "dev")

    assert runnable == {}
    assert [skip["name"] for skip in skipped] == ["RSI_TEST"]
    assert "NAME 'RSI_TEST' is invalid" in skipped[0]["reason"]

def test_longest_allowed_name_fits_its_column(bot_conn):
    """Register a strategy whose NAME is as long as check_settings allows"""
    runnable, skipped = load_strategies(bot_conn, [LongestNameStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == [LongestNameStrategy.NAME] and skipped == []
    assert LongestNameStrategy.NAME in get_strategy_rows(bot_conn)

def test_row_in_other_capitals_is_one_skip_naming_both(bot_conn):
    """Skip a class whose row was made by hand in capitals once, saying how each spells the name"""
    register_strategy(bot_conn, "RSI_TEST", "15Min", "day")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE, "dev")

    assert runnable == {}
    assert [(skip["name"], skip["reason"]) for skip in skipped] == [
        ("rsi_test", "NAME is 'rsi_test' in the class but 'RSI_TEST' in the strategies table")]

def test_class_in_other_capitals_counts_its_rows_positions(bot_conn):
    """Count the open positions of the row a class in other capitals belongs to, so its skip is alerted as critical"""
    register_strategy(bot_conn, "rsi_test", "15Min", "day")
    held_position(bot_conn, get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"])

    _, skipped = load_strategies(bot_conn, [CapitalNameStrategy()], DELAYED_PROFILE, "dev")

    assert [(skip["name"], skip["open_positions"]) for skip in skipped] == [("RSI_TEST", 1)]

MIXED_STRATEGIES = [RsiStrategy, EmaStrategy, BrokenStrategy, CrashingCheckStrategy, LongNameStrategy]

def mixed_rows(conn):
    """Save a row that disagrees with RsiStrategy and holds a position, and a shadow row with no class"""
    register_strategy(conn, "rsi_test", "30Min", "day")
    register_strategy(conn, "deleted_test", "15Min", "day")
    held_position(conn, get_strategy_rows(conn)["rsi_test"]["strategy_id"])

def test_check_strategies_writes_nothing(bot_conn):
    """Leave the strategies and bot_events tables as they were, whatever the check finds"""
    mixed_rows(bot_conn)
    before = get_strategy_rows(bot_conn)

    check_strategies(bot_conn, [strategy() for strategy in MIXED_STRATEGIES], DELAYED_PROFILE, "dev")

    assert get_strategy_rows(bot_conn) == before
    assert skip_events(bot_conn) == []

def test_startup_skips_exactly_what_check_strategies_finds(bot_conn):
    """Find the same skips and the same runnable strategies before a deploy as startup does"""
    mixed_rows(bot_conn)
    strategies = [strategy() for strategy in MIXED_STRATEGIES]

    checks = check_strategies(bot_conn, strategies, DELAYED_PROFILE, "dev")
    runnable, skipped = load_strategies(bot_conn, strategies, DELAYED_PROFILE, "dev")

    assert [check.name for check in checks if check.can_run] == list(runnable) == ["ema_test"]
    assert [(check.name, check.reason, check.open_positions, check.working_buys)
            for check in checks if not check.can_run] == [
        (skip["name"], skip["reason"], skip["open_positions"], skip["working_buys"]) for skip in skipped]
    assert [skip["name"] for skip in skipped] == ["rsi_test", "broken_test", "crashing_test", "r" * 51, "deleted_test"]

def test_check_strategies_says_which_strategies_are_new(bot_conn):
    """Mark a strategy with no row as new, and one with a row with its mode"""
    register_strategy(bot_conn, "rsi_test", "15Min", "day")

    checks = check_strategies(bot_conn, [RsiStrategy(), EmaStrategy()], DELAYED_PROFILE, "dev")

    assert [(check.name, check.is_new, check.mode) for check in checks] == [
        ("rsi_test", False, "shadow"), ("ema_test", True, None)]

def test_refusal_without_a_message_still_skips_a_strategy_with_a_row(bot_conn):
    """Skip a strategy whose check_settings raises an empty ValueError, even when its row matches"""
    register_strategy(bot_conn, "rsi_test", "15Min", "day")

    runnable, skipped = load_strategies(bot_conn, [SilentRefusalStrategy()], DELAYED_PROFILE, "dev")

    assert runnable == {}
    assert [(skip["name"], skip["reason"]) for skip in skipped] == [
        ("rsi_test", "check_settings raised ValueError with no message")]

def test_broken_copy_never_takes_a_running_strategys_positions(bot_conn):
    """Count no positions for a broken copy in capitals: they belong to the strategy that runs and sells them"""
    register_strategy(bot_conn, "rsi_test", "15Min", "day")
    held_position(bot_conn, get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"])

    runnable, skipped = load_strategies(bot_conn, [CapitalNameStrategy(), RsiStrategy()], DELAYED_PROFILE, "dev")

    assert list(runnable) == ["rsi_test"]
    assert [(skip["name"], skip["open_positions"]) for skip in skipped] == [("RSI_TEST", 0)]
    assert skip_events(bot_conn)[0].strategy_id is None

def test_class_without_a_name_is_never_matched_by_its_class_name(bot_conn):
    """Report a nameless class and the row spelled like its class name as two problems, not as a pair"""
    register_strategy(bot_conn, "namelessstrategy", "15Min", "day")

    _, skipped = load_strategies(bot_conn, [NamelessStrategy()], DELAYED_PROFILE, "dev")

    assert [skip["name"] for skip in skipped] == ["NamelessStrategy", "namelessstrategy"]
    assert skip_events(bot_conn)[0].strategy_id is None

class DevOnlyStrategy(RsiStrategy):
    """Fake strategy limited to dev and test"""
    NAME = "dev_only_test"
    ENVIRONMENTS = ("dev", "test")

class BrokenDevOnlyStrategy(DevOnlyStrategy):
    """Fake dev-only strategy that would also fail check_settings"""
    TIME_FRAME = "5Min"

def test_strategy_limited_to_this_environment_loads(bot_conn):
    """Register and run a strategy in an environment its ENVIRONMENTS names"""

    runnable, skipped = load_strategies(bot_conn, [DevOnlyStrategy()], DELAYED_PROFILE, "dev")

    assert (sorted(runnable), skipped, "dev_only_test" in get_strategy_rows(bot_conn)) == (["dev_only_test"], [], True)

def test_strategy_limited_elsewhere_is_left_out_quietly_without_a_row(bot_conn):
    """Leave out a strategy limited to other environments, never register it, and save or alert nothing"""

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), DevOnlyStrategy()], DELAYED_PROFILE, "prod")

    assert (sorted(runnable), skipped, skip_events(bot_conn)) == (["rsi_test"], [], [])
    assert "dev_only_test" not in get_strategy_rows(bot_conn)

def test_strategy_limited_elsewhere_that_holds_a_position_is_skipped_and_saved(bot_conn):
    """Skip and save a limited strategy that holds a position here, so its skip alerts critical: its sells won't run"""
    load_strategies(bot_conn, [DevOnlyStrategy()], DELAYED_PROFILE, "dev")
    strategy_id = get_strategy_rows(bot_conn)["dev_only_test"]["strategy_id"]
    ticker_id = get_or_create_ticker(bot_conn, "AAPL", date(2026, 12, 22))
    bot_conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, status, entry_quantity, "
                     "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 1, 10, ?, ?)",
                     (datetime(2026, 12, 22, 15), strategy_id, ticker_id))

    _, skipped = load_strategies(bot_conn, [DevOnlyStrategy()], DELAYED_PROFILE, "prod")

    assert skipped == [{"name": "dev_only_test", "reason": "ENVIRONMENTS lets it run only in dev, test, not in prod",
                        "open_positions": 1, "working_buys": 0}]
    assert [row.details for row in skip_events(bot_conn)] == [
        "dev_only_test: ENVIRONMENTS lets it run only in dev, test, not in prod"]

def test_check_strategies_reports_a_limited_strategy_before_its_settings(bot_conn):
    """Report only the limit for a strategy that can't run here, so a dev-only bug never fails prod's checks"""

    [check] = check_strategies(bot_conn, [BrokenDevOnlyStrategy()], DELAYED_PROFILE, "prod")

    assert (check.can_run, check.blocked, check.reason) == (
        False, True, "ENVIRONMENTS lets it run only in dev, test, not in prod")
