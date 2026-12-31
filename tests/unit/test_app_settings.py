"""
test_app_settings.py
Unit tests for the startup settings check: every bad app-wide setting falls back to a safe value and is reported
"""

#Standard Library
from datetime import time

#Third Party Libraries
import pytest

#Local Imports
from app.settings_check import (FALLBACKS, check_app_settings, check_watchdog_settings, configured,
                                unknown_priority_names)
from config import constants
from config.constants import MARKET_DATA_PROFILES
from ml import ENTRY_MODELS, PassAll

GOOD = {"BUY_ORDER": "strategy_priority", "STRATEGY_PRIORITY": ["momentum", "ict"], "MARKET_DATA_PLAN": "live",
        "CYCLE_SECONDS": 30, "PREMARKET_JOB_TIME": "08:45", "NOTIFY_FAILED_REPORT_TIME": "16:30",
        "OVERRUN_ALERT_COUNT": 2, "CALENDAR_MARGIN_DAYS": 5, "ENTRY_MODEL": "pass_all", "HEALTH_ROLLUP_TIME": "02:30",
        "HEALTH_RAW_DAYS": 7, "DB_FULL_ALERT_PCT": 90, "DB_FULL_CLEAR_PCT": 85, "HEALTH_QUERY_SECONDS": 20,
        "DB_LOCK_WAIT_SECONDS": 20,
        "ORDERS_PROBE_SECONDS": 3, "DIGEST_MINUTES": 30, "DIGEST_MAX_TICKERS": 5,
        "SUMMARY_LATEST_TIME": "18:30",
        "SCREEN_RUN_MINUTES": [0, 20], "SCREEN_RETRY_MINUTES": 10, "SCREENER_MAX_SECONDS": 20,
        "SCREENER_FLOAT_WORKERS": 3, "SCREENER_VERSION": "1.2.0", "LABEL_TIME_FRAME": "5Min", "LABEL_COST_PER_SHARE": 0.02, "LABEL_RETRY_DAYS": 5,
        "TRADING_ACCOUNT_MAX_CALLS": {"paper": 200, "live": 1000}, "TRADING_CALL_SHARES": {"bot": 0.6, "fill_stream": 0.3},
        "DATA_CALL_SHARES": {"prod": 0.5, "dev": 0.4, "test": 0.5}}
DEFAULT_SHARES = {"bot": 0.7, "fill_stream": 0.2}

def with_value(name, value) -> dict:
    """GOOD with one setting changed"""
    return {**GOOD, name: value}

def test_good_settings_are_kept_with_no_problems():
    """Keep every value as set and report nothing when the settings are good"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert problems == []
    assert (settings.buy_order, settings.strategy_priority, settings.market_data_plan, settings.cycle_seconds,
            settings.premarket_job_time, settings.failed_report_time, settings.overrun_alert_count,
            settings.calendar_margin_days) == ("strategy_priority", ("momentum", "ict"), "live", 30, time(8, 45),
                                               time(16, 30), 2, 5)

def test_profile_is_the_chosen_plans():
    """Hand back the profile of the plan that's used, so the cycle and the saved rows agree"""

    settings, _ = check_app_settings(GOOD, environment="prod")

    assert settings.profile == MARKET_DATA_PROFILES["live"]

def test_every_environment_on_the_delayed_plan_checks_prices_as_old_as_its_lag():
    """Give dev, test and prod the same age limit on the delayed plan: the 15 minutes its candles are behind"""
    ages = {environment: check_app_settings({**configured(), "MARKET_DATA_PLAN": "delayed"},
                                            environment=environment)[0].profile["max_price_age_seconds"]
            for environment in ("dev", "test", "prod")}

    assert ages == {"dev": 900, "test": 900, "prod": 900}

@pytest.mark.parametrize("environment", ["dev", "test", "prod"])
def test_settings_carry_their_environment(environment):
    """Name the environment the settings were checked for, so startup can keep test-only strategies out of prod"""

    settings, _ = check_app_settings(GOOD, environment=environment)

    assert settings.environment == environment

def test_unknown_buy_order_falls_back_to_the_first_rule():
    """Use the first known rule for a BUY_ORDER with no sorting rule, and say what was wrong"""

    settings, problems = check_app_settings(with_value("BUY_ORDER", "probability"), environment="prod")

    assert settings.buy_order == "strategy_priority"
    assert problems == ["BUY_ORDER 'probability' isn't one of ['strategy_priority']; using 'strategy_priority'"]

def test_unknown_market_data_plan_falls_back_to_delayed():
    """Use the delayed plan (works on any subscription) for an unknown MARKET_DATA_PLAN"""

    settings, problems = check_app_settings(with_value("MARKET_DATA_PLAN", "sip_pro"), environment="prod")

    assert (settings.market_data_plan, settings.profile) == ("delayed", MARKET_DATA_PROFILES["delayed"])
    assert len(problems) == 1 and problems[0].startswith("MARKET_DATA_PLAN 'sip_pro' isn't one of")

def test_cycle_seconds_not_above_zero_falls_back():
    """Use the default for a CYCLE_SECONDS of 0, a negative number, a bool or text"""

    results = [check_app_settings(with_value("CYCLE_SECONDS", value),
                                  environment="prod") for value in (0, -5, True, "60")]

    assert [settings.cycle_seconds for settings, _ in results] == [FALLBACKS["CYCLE_SECONDS"]] * 4
    assert all(len(problems) == 1 and problems[0].startswith("CYCLE_SECONDS ") for _, problems in results)

def test_schedule_time_that_wont_parse_falls_back():
    """Use the default for a schedule time that isn't HH:MM"""

    settings, problems = check_app_settings(with_value("PREMARKET_JOB_TIME", "9am"), environment="prod")

    assert settings.premarket_job_time == time(9, 0)
    assert problems == ["PREMARKET_JOB_TIME '9am' isn't a time as HH:MM; using '09:00'"]

def test_failed_report_time_that_isnt_text_falls_back():
    """Use the default for a NOTIFY_FAILED_REPORT_TIME that isn't text"""

    settings, problems = check_app_settings(with_value("NOTIFY_FAILED_REPORT_TIME", 1630), environment="prod")

    assert settings.failed_report_time == time(16, 30)
    assert problems == ["NOTIFY_FAILED_REPORT_TIME 1630 isn't a time as HH:MM; using '16:30'"]

def test_overrun_count_and_calendar_margin_fall_back_when_out_of_range():
    """Use the defaults for an overrun count below 1 and a negative calendar margin"""

    settings, problems = check_app_settings({**GOOD, "OVERRUN_ALERT_COUNT": 0, "CALENDAR_MARGIN_DAYS": -1},
                                            environment="prod")

    assert (settings.overrun_alert_count, settings.calendar_margin_days) == (3, 10)
    assert [problem.split(" ")[0] for problem in problems] == ["OVERRUN_ALERT_COUNT", "CALENDAR_MARGIN_DAYS"]

def test_health_settings_are_kept_when_good():
    """Keep the rollup time, raw-row days and database-full percentage as set"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.health_rollup_time, settings.health_raw_days, settings.db_full_alert_pct,
            settings.db_full_clear_pct, settings.health_query_seconds, problems) == (time(2, 30), 7, 90, 85, 20, [])

def test_orders_probe_seconds_is_kept_when_good():
    """Keep ORDERS_PROBE_SECONDS as set"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.orders_probe_seconds, problems) == (3, [])

def test_orders_probe_seconds_at_its_bounds_is_kept():
    """Keep an ORDERS_PROBE_SECONDS of 1 and of 15, the least and most allowed"""

    results = [check_app_settings(with_value("ORDERS_PROBE_SECONDS", value), environment="prod") for value in (1, 15)]

    assert [(settings.orders_probe_seconds, problems) for settings, problems in results] == [(1, []), (15, [])]

def test_orders_probe_seconds_outside_one_to_fifteen_falls_back():
    """Use the default for an ORDERS_PROBE_SECONDS outside 1-15, a bool or text, and say what was wrong"""

    results = [check_app_settings(with_value("ORDERS_PROBE_SECONDS", value),
                                  environment="prod") for value in (0, 16, True, "5")]

    assert [settings.orders_probe_seconds for settings, _ in results] == [FALLBACKS["ORDERS_PROBE_SECONDS"]] * 4
    assert all(len(problems) == 1 and problems[0].startswith("ORDERS_PROBE_SECONDS ") for _, problems in results)

def test_digest_settings_are_kept_when_good():
    """Keep DIGEST_MINUTES, DIGEST_MAX_TICKERS and SUMMARY_LATEST_TIME as set"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.digest_minutes, settings.digest_max_tickers, settings.summary_latest_time, problems) == (
        30, 5, time(18, 30), [])

def test_digest_max_tickers_that_isnt_a_count_falls_back():
    """Use the default for a DIGEST_MAX_TICKERS under 1, a bool, text or a fraction, and say why"""

    results = [check_app_settings(with_value("DIGEST_MAX_TICKERS", value),
                                  environment="prod") for value in (0, -1, True, "3", 2.5)]

    assert [settings.digest_max_tickers for settings, _ in results] == [FALLBACKS["DIGEST_MAX_TICKERS"]] * 5
    assert all(len(problems) == 1 and problems[0].startswith("DIGEST_MAX_TICKERS ") for _, problems in results)

def test_digest_minutes_that_split_a_day_evenly_are_kept():
    """Keep a DIGEST_MINUTES of 5 (the least), 15, 120 and 1440, each splitting a day into whole windows"""

    results = [check_app_settings(with_value("DIGEST_MINUTES", value),
                                  environment="prod") for value in (5, 15, 120, 1440)]

    assert [(settings.digest_minutes, problems) for settings, problems in results] == [
        (5, []), (15, []), (120, []), (1440, [])]

def test_digest_minutes_that_dont_split_a_day_evenly_fall_back():
    """Use the default for a DIGEST_MINUTES under 5 or not splitting a day, a bool or text, and say why"""

    results = [check_app_settings(with_value("DIGEST_MINUTES", value),
                                  environment="prod") for value in (4, 0, 7, 50, True, "60")]

    assert [settings.digest_minutes for settings, _ in results] == [FALLBACKS["DIGEST_MINUTES"]] * 6
    assert all(len(problems) == 1 and problems[0].startswith("DIGEST_MINUTES ") for _, problems in results)

def test_summary_latest_time_that_wont_parse_falls_back():
    """Use 18:00 for a SUMMARY_LATEST_TIME that isn't a time as HH:MM"""

    settings, problems = check_app_settings(with_value("SUMMARY_LATEST_TIME", "6pm"), environment="prod")

    assert settings.summary_latest_time == time(18, 0)
    assert len(problems) == 1 and problems[0].startswith("SUMMARY_LATEST_TIME ")

def test_health_settings_fall_back_when_bad():
    """Use the defaults for a rollup time that won't parse, raw-row days below 1 and a percentage outside 1-100"""

    results = [check_app_settings({**GOOD, "DB_FULL_CLEAR_PCT": 70, "HEALTH_ROLLUP_TIME": rollup,
                                   "HEALTH_RAW_DAYS": days, "DB_FULL_ALERT_PCT": pct}, environment="prod")
               for rollup, days, pct in (("2am", 0, 0), (230, -1, 101), ("02:30", True, "80"), ("02:30", 7, True))]

    assert [(settings.health_rollup_time, settings.health_raw_days, settings.db_full_alert_pct)
            for settings, _ in results] == [(time(2, 0), 14, 80), (time(2, 0), 14, 80), (time(2, 30), 14, 80),
                                            (time(2, 30), 7, 80)]
    assert [[problem.split(" ")[0] for problem in problems] for _, problems in results] == [
        ["HEALTH_ROLLUP_TIME", "HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"],
        ["HEALTH_ROLLUP_TIME", "HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"], ["HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"],
        ["DB_FULL_ALERT_PCT"]]

def test_database_clear_level_and_query_seconds_fall_back_when_bad():
    """Use the defaults for a clear level outside 0-100 or not a number, and query seconds below 1 or not whole"""

    results = [check_app_settings({**GOOD, "DB_FULL_CLEAR_PCT": clear, "HEALTH_QUERY_SECONDS": seconds},
                                  environment="prod")
               for clear, seconds in ((0, 0), ("75", 1.5), (True, True))]

    assert [(settings.db_full_clear_pct, settings.health_query_seconds) for settings, _ in results] == [(75, 10)] * 3
    assert [[problem.split(" ")[0] for problem in problems] for _, problems in results] == [
        ["DB_FULL_CLEAR_PCT", "HEALTH_QUERY_SECONDS"]] * 3

@pytest.mark.parametrize("seconds", [1, 20, 3600])
def test_lock_wait_is_kept_when_good(seconds):
    """Keep DB_LOCK_WAIT_SECONDS as set, from 1 to 3600 seconds"""

    settings, problems = check_app_settings(with_value("DB_LOCK_WAIT_SECONDS", seconds), environment="prod")

    assert (settings.db_lock_wait_seconds, problems) == (seconds, [])

@pytest.mark.parametrize("seconds", [0, 1.5, True, "30", 3601])
def test_lock_wait_falls_back_when_bad(seconds):
    """Use 30 seconds for a lock wait that isn't a whole number from 1 to 3600"""

    settings, problems = check_app_settings(with_value("DB_LOCK_WAIT_SECONDS", seconds), environment="prod")

    assert settings.db_lock_wait_seconds == 30
    assert problems == [f"DB_LOCK_WAIT_SECONDS {seconds!r} isn't a whole number from 1 to 3600; using 30"]

def test_database_clear_level_not_below_the_alert_level_falls_back_on_both():
    """Use the default alert and clear levels when the clear level isn't below the alert level"""

    settings, problems = check_app_settings({**GOOD, "DB_FULL_ALERT_PCT": 80, "DB_FULL_CLEAR_PCT": 80},
                                            environment="prod")

    assert (settings.db_full_alert_pct, settings.db_full_clear_pct) == (80, 75)
    assert problems == ["DB_FULL_CLEAR_PCT 80 isn't below DB_FULL_ALERT_PCT 80; using 80 and 75"]

def test_calendar_margin_of_zero_is_allowed():
    """Accept a calendar margin of 0 days"""

    settings, problems = check_app_settings(with_value("CALENDAR_MARGIN_DAYS", 0), environment="prod")

    assert (settings.calendar_margin_days, problems) == (0, [])

def test_priority_drops_repeats_and_names_that_arent_text():
    """Keep the first copy of a repeated name and drop entries that aren't text, reporting both"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", ["ict", 7, "momentum", "ict"]),
                                            environment="prod")

    assert settings.strategy_priority == ("ict", "momentum")
    assert len(problems) == 2

def test_priority_that_isnt_a_list_is_emptied():
    """Use an empty priority (all strategies by name) when STRATEGY_PRIORITY isn't a list"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", "ict"), environment="prod")

    assert (settings.strategy_priority, len(problems)) == ((), 1)

def test_missing_setting_falls_back():
    """Use the default for a setting that isn't there at all"""
    raw = dict(GOOD)
    del raw["OVERRUN_ALERT_COUNT"]

    settings, problems = check_app_settings(raw, environment="prod")

    assert (settings.overrun_alert_count, len(problems)) == (3, 1)

def test_configured_settings_pass_the_check():
    """Keep constants.py's own values good, so a bad edit fails here before it reaches a startup"""

    _, problems = check_app_settings(configured(), environment="prod")

    assert problems == []

def test_fallbacks_pass_the_check():
    """Keep every fallback value good itself"""

    _, problems = check_app_settings(dict(FALLBACKS), environment="prod")

    assert problems == []

def test_priority_names_with_no_runnable_strategy_are_listed():
    """List the priority names no runnable strategy has, in priority order"""

    assert unknown_priority_names(("ict", "gone", "momentum", "old"), {"ict": object(), "momentum": object()}) == [
        "gone", "old"]

def test_deleted_constant_falls_back_instead_of_crashing(monkeypatch):
    """Leave a setting deleted from constants.py out of configured(), so the check falls back and reports it"""
    monkeypatch.delattr(constants, "PREMARKET_JOB_TIME")

    settings, problems = check_app_settings(configured(), environment="prod")

    assert settings.premarket_job_time == time(9, 0)
    assert problems == ["PREMARKET_JOB_TIME is missing; using '09:00'"]

def test_out_of_range_time_and_wrong_types_fall_back():
    """Fall back for a time like 25:00, a plan that isn't text, and counts given as a bool or text"""
    raw = {**GOOD, "PREMARKET_JOB_TIME": "25:00", "MARKET_DATA_PLAN": None, "OVERRUN_ALERT_COUNT": True,
           "CALENDAR_MARGIN_DAYS": "5"}

    settings, problems = check_app_settings(raw, environment="prod")

    assert (settings.premarket_job_time, settings.market_data_plan, settings.overrun_alert_count,
            settings.calendar_margin_days) == (time(9, 0), "delayed", 3, 10)
    assert [problem.split(" ")[0] for problem in problems] == ["MARKET_DATA_PLAN", "PREMARKET_JOB_TIME",
                                                             "OVERRUN_ALERT_COUNT", "CALENDAR_MARGIN_DAYS"]

def test_priority_given_as_a_tuple_is_kept():
    """Accept STRATEGY_PRIORITY as a tuple as well as a list"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", ("ict", "momentum")), environment="prod")

    assert (settings.strategy_priority, problems) == (("ict", "momentum"), [])

class Broken:
    """A model whose file can't be loaded"""
    NAME = "broken"
    VERSION = "1.0.0"

    def __init__(self):
        raise FileNotFoundError("models/broken.pkl")

def test_entry_model_setting_builds_the_named_model():
    """Build the entry model ENTRY_MODEL names once, at startup"""
    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.entry_model.NAME, type(settings.entry_model), problems) == ("pass_all", PassAll, [])

def test_unknown_entry_model_falls_back_to_pass_all():
    """Run with pass_all and report the problem when ENTRY_MODEL names no model"""
    settings, problems = check_app_settings(with_value("ENTRY_MODEL", "xgboost_v9"), environment="prod")

    assert (settings.entry_model.NAME, type(settings.entry_model)) == ("pass_all", PassAll)
    assert len(problems) == 1 and "ENTRY_MODEL" in problems[0] and "xgboost_v9" in problems[0]

def test_model_that_cant_be_built_falls_back_to_pass_all():
    """Never crash at startup: a model whose constructor raises is replaced by pass_all and reported"""
    models = {**ENTRY_MODELS, "broken": Broken}

    settings, problems = check_app_settings(with_value("ENTRY_MODEL", "broken"), entry_models=models,
                                            environment="prod")

    assert (settings.entry_model.NAME, type(settings.entry_model)) == ("pass_all", PassAll)
    assert len(problems) == 1 and "broken" in problems[0] and "FileNotFoundError" in problems[0]

class NoVersion(PassAll):
    """Fake entry model with no VERSION"""
    VERSION = None

class NumberName(PassAll):
    """Fake entry model whose NAME isn't text"""
    NAME = 7

@pytest.mark.parametrize("model", [NoVersion, NumberName])
def test_model_without_a_text_name_and_version_falls_back_to_pass_all(model):
    """Replace a model that can't say what it is by pass_all and report it, since its version is saved"""
    settings, problems = check_app_settings(with_value("ENTRY_MODEL", "nameless"),
                                            entry_models={**ENTRY_MODELS, "nameless": model}, environment="prod")

    assert (type(settings.entry_model), len(problems)) == (PassAll, 1)
    assert "nameless" in problems[0] and "NAME and VERSION" in problems[0]

WATCHDOG = {"WATCHDOG_START": "09:15", "WATCHDOG_END": "16:15", "WATCHDOG_STALE_MINUTES": 10,
            "DB_LOCK_WAIT_SECONDS": 20}

def test_watchdog_settings_are_kept_when_good():
    """Keep the watchdog's window, staleness and lock wait as set"""

    settings, problems = check_watchdog_settings(WATCHDOG)

    assert (settings.start, settings.end, settings.stale_minutes, settings.db_lock_wait_seconds, problems) == (
        time(9, 15), time(16, 15), 10, 20, [])

def test_bad_watchdog_settings_fall_back():
    """Use the defaults for times that won't parse, a staleness below 1 minute and a lock wait below 1 second"""

    settings, problems = check_watchdog_settings({"WATCHDOG_START": "9am", "WATCHDOG_END": 1630,
                                                  "WATCHDOG_STALE_MINUTES": 0, "DB_LOCK_WAIT_SECONDS": 0})

    assert (settings.start, settings.end, settings.stale_minutes, settings.db_lock_wait_seconds) == (
        time(9, 0), time(16, 30), 5, 30)
    assert [problem.split(" ")[0] for problem in problems] == ["WATCHDOG_START", "WATCHDOG_END",
                                                               "WATCHDOG_STALE_MINUTES", "DB_LOCK_WAIT_SECONDS"]

def test_watchdog_window_that_ends_before_it_starts_falls_back():
    """Use the default window when the start isn't before the end"""

    settings, problems = check_watchdog_settings({**WATCHDOG, "WATCHDOG_START": "17:00"})

    assert (settings.start, settings.end) == (time(9, 0), time(16, 30))
    assert problems == ["WATCHDOG_START 17:00 isn't before WATCHDOG_END 16:15; using '09:00' - '16:30'"]

def test_configured_watchdog_settings_pass_the_check():
    """Pass the check with the watchdog settings as constants.py has them"""

    _, problems = check_watchdog_settings(configured())

    assert problems == []

def test_screener_settings_are_kept_when_good():
    """Keep the screener's runs, retry wait, time limit, float workers and version as set"""

    settings, _ = check_app_settings(GOOD, environment="prod")

    assert (settings.screen_run_minutes, settings.screen_retry_minutes, settings.screener_max_seconds,
            settings.screener_float_workers, settings.screener_version) == ((0, 20), 10, 20, 3, "1.2.0")

@pytest.mark.parametrize("value", [0, 17, -1, True, "4", 2.5, None])
def test_bad_screener_float_workers_fall_back_to_4(value):
    """Fall back to 4 for float workers that aren't a whole number from 1 to 16"""

    settings, problems = check_app_settings(with_value("SCREENER_FLOAT_WORKERS", value), environment="prod")

    assert (settings.screener_float_workers, len(problems)) == (4, 1)
    assert problems[0] == f"SCREENER_FLOAT_WORKERS {value!r} isn't a whole number from 1 to 16; using 4"

@pytest.mark.parametrize("runs", [[], [0, 0], [-1, 15], "0,15", [0, 1.5], [True], None, [0, 1440]])
def test_bad_screen_run_minutes_fall_back(runs):
    """Fall back to (0, 15) for runs that aren't distinct whole minutes of a day"""

    settings, problems = check_app_settings(with_value("SCREEN_RUN_MINUTES", runs), environment="prod")

    assert (settings.screen_run_minutes, len(problems)) == ((0, 15), 1)
    assert problems[0].startswith("SCREEN_RUN_MINUTES")

@pytest.mark.parametrize("value", [0, -5, True, "15", 2.5])
def test_bad_screen_retry_minutes_fall_back(value):
    """Fall back to 15 for a retry wait that isn't a whole number of 1 or more"""

    settings, problems = check_app_settings(with_value("SCREEN_RETRY_MINUTES", value), environment="prod")

    assert (settings.screen_retry_minutes, len(problems)) == (15, 1)
    assert problems[0].startswith("SCREEN_RETRY_MINUTES")

@pytest.mark.parametrize("value", [0, -5, True, "15", 2.5, 30])
def test_screener_time_limit_not_under_the_cycle_falls_back_to_half_a_cycle(value):
    """Fall back to 15 with 30-second cycles for a time limit that isn't a whole number under CYCLE_SECONDS"""

    settings, problems = check_app_settings(with_value("SCREENER_MAX_SECONDS", value), environment="prod")

    assert (settings.screener_max_seconds, len(problems)) == (15, 1)
    assert problems[0] == (f"SCREENER_MAX_SECONDS {value!r} isn't a whole number from 1 to under CYCLE_SECONDS (30); "
                           "using 15")

def test_screener_time_limit_falls_back_to_30_with_minute_cycles():
    """Fall back to the usual 30 seconds when the cycle is long enough for it"""

    settings, _ = check_app_settings({**GOOD, "CYCLE_SECONDS": 60, "SCREENER_MAX_SECONDS": 0}, environment="prod")

    assert settings.screener_max_seconds == 30

@pytest.mark.parametrize("version", ["1.0", "1.0.0.0", "v1.0.0", 1, None, "a.b.c", "1234567890.1234567890.1",
                                     "١.0.0"])
def test_screener_version_that_isnt_three_parts_falls_back(version):
    """Fall back to the current rules' "2.0.0" for a SCREENER_VERSION that isn't major.minor.patch"""

    settings, problems = check_app_settings(with_value("SCREENER_VERSION", version), environment="prod")

    assert (settings.screener_version, len(problems)) == ("2.0.0", 1)

def test_data_max_calls_is_the_environments_share_of_the_chosen_plan():
    """Take the data API's call limit from the chosen plan's profile, times the environment's share"""
    profiles = {"delayed": {**MARKET_DATA_PROFILES["delayed"], "data_max_calls": 150},
                "live": {**MARKET_DATA_PROFILES["live"], "data_max_calls": 8000}}

    settings, problems = check_app_settings(GOOD, profiles=profiles, environment="prod")

    assert (settings.data_max_calls, problems) == (4000, [])

@pytest.mark.parametrize(("environment", "calls"), [("prod", 4500), ("dev", 3600), ("test", 4500)])
def test_each_environment_gets_its_share_of_the_data_limit(environment, calls):
    """Give each environment its share of the plan's limit, so a plan change moves every environment's limit"""

    settings, _ = check_app_settings(GOOD, environment=environment)

    assert settings.data_max_calls == calls

def test_a_data_share_that_isnt_a_whole_number_of_calls_is_rounded_down():
    """Round an environment's data calls down, so prod and dev together never pass the plan's limit"""
    profiles = {**MARKET_DATA_PROFILES, "live": {**MARKET_DATA_PROFILES["live"], "data_max_calls": 199}}

    prod, _ = check_app_settings(GOOD, profiles=profiles, environment="prod")
    dev, _ = check_app_settings(GOOD, profiles=profiles, environment="dev")

    assert (prod.data_max_calls, dev.data_max_calls) == (99, 79)

def test_configured_data_split_gives_prod_126_and_dev_54_delayed_calls():
    """Keep constants.py's split at 126 and 54 of the delayed plan's 180, together never past it"""

    prod, _ = check_app_settings(configured(), environment="prod")
    dev, _ = check_app_settings(configured(), environment="dev")

    assert (prod.data_max_calls, dev.data_max_calls) == (126, 54)

@pytest.mark.parametrize("limit", [None, 0, 3, True, "200", 1.5])
def test_bad_data_max_calls_falls_back_to_the_strictest(limit):
    """Use 180, under the free plan's 200, for a data_max_calls that's missing, not whole or too small to share"""
    live = {key: value for key, value in MARKET_DATA_PROFILES["live"].items() if key != "data_max_calls"}
    if limit is not None:
        live["data_max_calls"] = limit

    settings, problems = check_app_settings(GOOD, profiles={**MARKET_DATA_PROFILES, "live": live}, environment="prod")

    assert (settings.data_max_calls, len(problems)) == (90, 1)
    assert problems[0].startswith("MARKET_DATA_PROFILES['live'] data_max_calls")

def test_data_max_calls_at_the_fallback_splits_minimum_is_kept():
    """Keep 4 calls a minute, the least that still gives the fallback split's 0.3 a whole call"""
    profiles = {**MARKET_DATA_PROFILES, "live": {**MARKET_DATA_PROFILES["live"], "data_max_calls": 4}}

    settings, problems = check_app_settings({**GOOD, "DATA_CALL_SHARES": None}, profiles=profiles,
                                            environment="dev")

    assert (settings.data_max_calls, len(problems)) == (1, 1)

@pytest.mark.parametrize("shares", [{"prod": 0.7, "dev": 0.3},
                                    {"prod": 0.7, "dev": 0.3, "test": 0.3, "research": 0.1},
                                    {"prod": 0, "dev": 0.3, "test": 0.3},
                                    {"prod": -0.1, "dev": 0.3, "test": 0.3},
                                    {"prod": True, "dev": 0.3, "test": 0.3},
                                    {"prod": "0.7", "dev": 0.3, "test": 0.3},
                                    {"prod": float("nan"), "dev": 0.3, "test": 0.3},
                                    {"prod": float("inf"), "dev": 0.3, "test": 0.3},
                                    {"prod": 0.8, "dev": 0.3, "test": 0.2},
                                    {"prod": 0.8, "dev": 0.2, "test": 0.3},
                                    {"prod": 0.7, "dev": 0.3, "test": 0.0001},
                                    [0.7, 0.3, 0.3],
                                    None])
def test_bad_data_shares_fall_back_to_the_default_split(shares):
    """Fall back for a missing or extra environment, a share not above 0, prod plus another over 1 or under a call"""

    settings, problems = check_app_settings(with_value("DATA_CALL_SHARES", shares), environment="prod")

    assert (settings.data_max_calls, len(problems)) == (6300, 1)
    assert problems[0].startswith("DATA_CALL_SHARES")

def test_dev_and_test_shares_together_over_one_are_kept():
    """Keep dev and test shares that add up past 1 with each other: they never run at the same time"""

    settings, problems = check_app_settings(with_value("DATA_CALL_SHARES", {"prod": 0.4, "dev": 0.6, "test": 0.6}),
                                            environment="dev")

    assert (settings.data_max_calls, problems) == (5400, [])

def test_missing_data_shares_fall_back_with_a_problem():
    """Use the default split and say so when DATA_CALL_SHARES isn't there"""
    raw = {name: value for name, value in GOOD.items() if name != "DATA_CALL_SHARES"}

    settings, problems = check_app_settings(raw, environment="dev")

    assert (settings.data_max_calls, problems) == (2700, ["DATA_CALL_SHARES is missing; using "
                                                          "{'prod': 0.7, 'dev': 0.3, 'test': 0.3}"])

def test_data_shares_are_checked_against_the_limit_after_its_fallback():
    """Check each data share's calls against the limit the bot runs with, not a bad limit that was replaced"""
    profiles = {**MARKET_DATA_PROFILES, "live": {**MARKET_DATA_PROFILES["live"], "data_max_calls": 9000.5}}

    settings, problems = check_app_settings(with_value("DATA_CALL_SHARES", {"prod": 0.7, "dev": 0.3, "test": 0.004}),
                                            profiles=profiles, environment="prod")

    assert settings.data_max_calls == 126
    assert [problem.split(" ")[0] for problem in problems] == ["MARKET_DATA_PROFILES['live']", "DATA_CALL_SHARES"]

def test_label_settings_are_kept_when_good():
    """Keep the labeler's time frame, cost per share and retry days as set"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.label_time_frame, settings.label_cost_per_share, settings.label_retry_days, problems) == (
        "5Min", 0.02, 5, [])

def test_label_time_frame_that_is_built_and_a_cost_of_zero_are_kept():
    """Accept a built time frame and no cost at all"""

    settings, problems = check_app_settings({**GOOD, "LABEL_TIME_FRAME": "1Hour", "LABEL_COST_PER_SHARE": 0},
                                            environment="prod")

    assert (settings.label_time_frame, settings.label_cost_per_share, problems) == ("1Hour", 0, [])

@pytest.mark.parametrize("time_frame", ["1Day", "2Min", None, 1, ["1Min"]])
def test_label_time_frame_that_isnt_intraday_or_built_falls_back(time_frame):
    """Fall back to 1Min for a session, unknown or non-text time frame"""

    settings, problems = check_app_settings(with_value("LABEL_TIME_FRAME", time_frame), environment="prod")

    assert (settings.label_time_frame, len(problems)) == ("1Min", 1)
    assert problems[0].startswith("LABEL_TIME_FRAME")

@pytest.mark.parametrize("cost", [-0.01, float("nan"), float("inf"), True, "0.01"])
def test_label_cost_per_share_that_isnt_a_number_of_zero_or_more_falls_back(cost):
    """Fall back to 0.01 for a negative, non-finite or non-number cost"""

    settings, problems = check_app_settings(with_value("LABEL_COST_PER_SHARE", cost), environment="prod")

    assert (settings.label_cost_per_share, len(problems)) == (0.01, 1)
    assert problems[0].startswith("LABEL_COST_PER_SHARE")

@pytest.mark.parametrize("days", [0, -1, 1.5, True, "3"])
def test_label_retry_days_that_isnt_a_whole_number_of_one_or_more_falls_back(days):
    """Fall back to 3 for retry days under 1 or not a whole number"""

    settings, problems = check_app_settings(with_value("LABEL_RETRY_DAYS", days), environment="prod")

    assert (settings.label_retry_days, len(problems)) == (3, 1)
    assert problems[0].startswith("LABEL_RETRY_DAYS")

def test_label_cost_and_retry_days_at_their_upper_limits_are_kept():
    """Keep a cost of 1.00 per share and 365 retry days"""

    settings, problems = check_app_settings({**GOOD, "LABEL_COST_PER_SHARE": 1.0, "LABEL_RETRY_DAYS": 365},
                                            environment="prod")

    assert (settings.label_cost_per_share, settings.label_retry_days, problems) == (1.0, 365, [])

@pytest.mark.parametrize(("name", "value", "fallback"), [("LABEL_COST_PER_SHARE", 1.01, 0.01),
                                                         ("LABEL_COST_PER_SHARE", 100, 0.01),
                                                         ("LABEL_RETRY_DAYS", 366, 3),
                                                         ("LABEL_RETRY_DAYS", 10**9, 3)])
def test_label_cost_or_retry_days_above_their_limit_falls_back(name, value, fallback):
    """Fall back for a typo-sized cost or retry days, so a run never overflows or labels every buy at a huge cost"""

    settings, problems = check_app_settings(with_value(name, value), environment="prod")

    assert (getattr(settings, name.lower()), len(problems)) == (fallback, 1)

def test_every_bad_label_setting_is_reported_and_falls_back():
    """Report each bad label setting on its own line, all three falling back"""

    settings, problems = check_app_settings({**GOOD, "LABEL_TIME_FRAME": "1Day", "LABEL_COST_PER_SHARE": -1,
                                             "LABEL_RETRY_DAYS": 0}, environment="prod")

    assert (settings.label_time_frame, settings.label_cost_per_share, settings.label_retry_days) == ("1Min", 0.01, 3)
    assert problems == ["LABEL_TIME_FRAME '1Day' isn't an intraday or built time frame; using '1Min'",
                        "LABEL_COST_PER_SHARE -1 isn't a number from 0 to 1.0; using 0.01",
                        "LABEL_RETRY_DAYS 0 isn't a whole number from 1 to 365; using 3"]

def test_trading_call_settings_are_kept_when_good():
    """Keep each account's trading-call limit and each process's share as set"""

    settings, problems = check_app_settings(GOOD, environment="prod")

    assert (settings.trading_account_max_calls, settings.trading_call_shares, problems) == (
        {"paper": 200, "live": 1000}, {"bot": 0.6, "fill_stream": 0.3}, [])

@pytest.mark.parametrize(("process", "trading_mode", "calls"), [("bot", "paper", 120), ("fill_stream", "paper", 60),
                                                                ("bot", "live", 600), ("fill_stream", "live", 300)])
def test_each_process_gets_its_share_of_its_accounts_limit(process, trading_mode, calls):
    """Give a process its share of the trading mode's account limit, so a tier change moves every process's limit"""
    settings, _ = check_app_settings(GOOD, environment="prod")

    assert settings.trading_max_calls(process, trading_mode) == calls

def test_a_share_that_isnt_a_whole_number_of_calls_is_rounded_down():
    """Round a share's calls down, so the processes together never pass the account limit"""
    settings, _ = check_app_settings(with_value("TRADING_CALL_SHARES", {"bot": 0.666, "fill_stream": 0.333}),
                                     environment="prod")

    assert (settings.trading_max_calls("bot", "paper"), settings.trading_max_calls("fill_stream", "paper")) == (133, 66)

def test_a_share_a_hair_under_a_whole_number_of_calls_keeps_that_call():
    """Give 0.7 of 180 its 126 calls, though 0.7 * 180 is 125.99999999999999 in floating point"""
    settings, _ = check_app_settings({**GOOD, "TRADING_ACCOUNT_MAX_CALLS": {"paper": 180, "live": 1000},
                                      "TRADING_CALL_SHARES": {"bot": 0.7, "fill_stream": 0.2}}, environment="prod")

    assert settings.trading_max_calls("bot", "paper") == 126

def test_configured_split_gives_the_bot_140_and_the_fill_stream_40_paper_calls():
    """Keep constants.py's split at 140 and 40 of the paper account's 200: a full catch-up fits, 20 are left over"""
    settings, _ = check_app_settings(configured(), environment="prod")

    assert (settings.trading_max_calls("bot", "paper"), settings.trading_max_calls("fill_stream", "paper")) == (140, 40)

def test_account_limit_at_its_upper_limit_is_kept():
    """Keep an account limit of 10,000 calls a minute"""

    settings, problems = check_app_settings(with_value("TRADING_ACCOUNT_MAX_CALLS", {"paper": 200, "live": 10_000}),
                                            environment="prod")

    assert (settings.trading_account_max_calls, problems) == ({"paper": 200, "live": 10_000}, [])

@pytest.mark.parametrize("limit", ["missing", 0, -1, 1.5, True, "1000", 10_001, 200_000, 1, 4])
def test_bad_account_limit_falls_back_to_200_for_that_account_only(limit):
    """Fall back to 200 for an account limit that's missing or not a whole number from 1 to 10,000, keeping the other"""
    limits = {"paper": 200} if limit == "missing" else {"paper": 200, "live": limit}

    settings, problems = check_app_settings(with_value("TRADING_ACCOUNT_MAX_CALLS", limits), environment="prod")

    assert (settings.trading_account_max_calls, len(problems)) == ({"paper": 200, "live": 200}, 1)
    assert problems[0].startswith("TRADING_ACCOUNT_MAX_CALLS['live']")

def test_account_limit_at_the_fallback_splits_minimum_is_kept():
    """Keep 5 calls a minute, the least that still gives the fallback split's 0.2 a whole call"""

    settings, problems = check_app_settings(with_value("TRADING_ACCOUNT_MAX_CALLS", {"paper": 200, "live": 5}),
                                            environment="prod")

    assert (settings.trading_account_max_calls["live"], problems) == (5, [])

@pytest.mark.parametrize("limit", range(1, 30))
def test_no_kept_account_limit_leaves_a_process_without_a_call(limit):
    """Give every process at least 1 call on both accounts, even when bad shares fall back on a small limit"""
    settings, _ = check_app_settings({**GOOD, "TRADING_ACCOUNT_MAX_CALLS": {"paper": limit, "live": limit},
                                      "TRADING_CALL_SHARES": None}, environment="prod")

    assert min(settings.trading_max_calls(process, mode) for process in ("bot", "fill_stream")
               for mode in ("paper", "live")) >= 1

@pytest.mark.parametrize("limits", [200, [200, 1000], None])
def test_account_limits_that_arent_a_dict_fall_back(limits):
    """Fall back to 200 for both accounts when TRADING_ACCOUNT_MAX_CALLS isn't a dict of trading modes"""

    settings, problems = check_app_settings(with_value("TRADING_ACCOUNT_MAX_CALLS", limits), environment="prod")

    assert (settings.trading_account_max_calls, len(problems)) == ({"paper": 200, "live": 200}, 1)
    assert problems[0].startswith("TRADING_ACCOUNT_MAX_CALLS")

@pytest.mark.parametrize("shares", [{"bot": 0.8},
                                    {"bot": 0.7, "fill_stream": 0.2, "scheduler": 0.05},
                                    {"bot": 0, "fill_stream": 0.2},
                                    {"bot": -0.1, "fill_stream": 0.2},
                                    {"bot": True, "fill_stream": 0.2},
                                    {"bot": "0.7", "fill_stream": 0.2},
                                    {"bot": float("nan"), "fill_stream": 0.2},
                                    {"bot": float("inf"), "fill_stream": 0.2},
                                    {"bot": 0.9, "fill_stream": 0.2},
                                    {"bot": 0.8, "fill_stream": 0.001},
                                    [0.8, 0.1],
                                    None])
def test_bad_shares_fall_back_to_the_default_split(shares):
    """Fall back to 0.8 and 0.1 for a missing or extra process, a share not above 0, a total over 1 or under a call"""

    settings, problems = check_app_settings(with_value("TRADING_CALL_SHARES", shares), environment="prod")

    assert (settings.trading_call_shares, len(problems)) == (DEFAULT_SHARES, 1)
    assert problems[0].startswith("TRADING_CALL_SHARES")

def test_shares_adding_up_to_exactly_one_are_kept():
    """Keep shares that use the whole account limit"""

    settings, problems = check_app_settings(with_value("TRADING_CALL_SHARES", {"bot": 0.7, "fill_stream": 0.3}),
                                            environment="prod")

    assert (settings.trading_call_shares, problems) == ({"bot": 0.7, "fill_stream": 0.3}, [])

def test_shares_are_checked_against_the_account_limit_after_its_fallback():
    """Check each share's calls against the limit the bot runs with, not a bad limit that was replaced"""

    settings, problems = check_app_settings({**GOOD, "TRADING_ACCOUNT_MAX_CALLS": {"paper": 1000.5, "live": 1000},
                                             "TRADING_CALL_SHARES": {"bot": 0.8, "fill_stream": 0.004}},
                                            environment="prod")

    assert (settings.trading_account_max_calls["paper"], settings.trading_call_shares) == (200, DEFAULT_SHARES)
    assert [problem.split(" ")[0] for problem in problems] == ["TRADING_ACCOUNT_MAX_CALLS['paper']",
                                                               "TRADING_CALL_SHARES"]

def test_missing_trading_call_settings_fall_back():
    """Use 200 per account and the default split when neither setting is there"""
    raw = {name: value for name, value in GOOD.items() if not name.startswith("TRADING_")}

    settings, problems = check_app_settings(raw, environment="prod")

    assert (settings.trading_account_max_calls, settings.trading_call_shares) == ({"paper": 200, "live": 200},
                                                                                  DEFAULT_SHARES)
    assert problems == ["TRADING_ACCOUNT_MAX_CALLS is missing; using {'paper': 200, 'live': 200}",
                        f"TRADING_CALL_SHARES is missing; using {DEFAULT_SHARES!r}"]
