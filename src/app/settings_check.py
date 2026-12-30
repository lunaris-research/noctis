"""
settings_check.py
Check the app-wide settings once at startup: a bad one falls back to a safe value and is reported, never a crash
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime, time
import math

#Local Imports
from config import constants
from config.constants import ENVIRONMENT_FILES, MARKET_DATA_PROFILES, ORDERS_PROBE_MAX_SECONDS, PROCESSES
from config.settings import ALLOWED_TRADING_MODES, VERSION_FORMAT
from data import TIME_FRAMES, kind
from engine.ordering import BUY_ORDERS
from logger import health_log
from ml import ENTRY_MODELS, PassAll
from storage.watchlist import SCREENER_VERSION_LENGTH

FALLBACKS = {"BUY_ORDER": BUY_ORDERS[0], "STRATEGY_PRIORITY": (), "MARKET_DATA_PLAN": "delayed", "CYCLE_SECONDS": 60,
             "PREMARKET_JOB_TIME": "09:00", "NOTIFY_FAILED_REPORT_TIME": "16:30", "OVERRUN_ALERT_COUNT": 3,
             "CALENDAR_MARGIN_DAYS": 10, "ENTRY_MODEL": PassAll.NAME, "HEALTH_ROLLUP_TIME": "02:00",
             "HEALTH_RAW_DAYS": 14, "DB_FULL_ALERT_PCT": 80, "DB_FULL_CLEAR_PCT": 75,
             "HEALTH_QUERY_SECONDS": 10, "DB_LOCK_WAIT_SECONDS": 30, "WATCHDOG_START": "09:00", "WATCHDOG_END": "16:30",
             "WATCHDOG_STALE_MINUTES": 5, "ORDERS_PROBE_SECONDS": 5, "DIGEST_MINUTES": 60,
             "DIGEST_MAX_TICKERS": 3,
             "SUMMARY_LATEST_TIME": "18:00", "SCREEN_RUN_MINUTES": (0, 15), "SCREEN_RETRY_MINUTES": 15,
             "SCREENER_MAX_SECONDS": 30, "SCREENER_FLOAT_WORKERS": 4, "SCREENER_VERSION": "2.0.0", "LABEL_TIME_FRAME": "1Min",
             "LABEL_COST_PER_SHARE": 0.01, "LABEL_RETRY_DAYS": 3,
             "TRADING_ACCOUNT_MAX_CALLS": {"paper": 200, "live": 200},
             "TRADING_CALL_SHARES": {"bot": 0.7, "fill_stream": 0.2},
             "DATA_CALL_SHARES": {"prod": 0.7, "dev": 0.3, "test": 0.3}}
DATA_MAX_CALLS_FALLBACK = 180
DATA_MAX_CALLS_MIN = math.ceil(1 / min(FALLBACKS["DATA_CALL_SHARES"].values()))
SHARE_DIGITS = 9
MINUTES_PER_DAY = 24 * 60
DIGEST_MIN_MINUTES = 5
LABEL_COST_MAX = 1.0
LABEL_RETRY_DAYS_MAX = 365
TRADING_ACCOUNT_MAX_CALLS_MIN = math.ceil(1 / min(FALLBACKS["TRADING_CALL_SHARES"].values()))
TRADING_ACCOUNT_MAX_CALLS_MAX = 10_000
SCREENER_FLOAT_WORKERS_MAX = 16
DB_LOCK_WAIT_MAX_SECONDS = 3600
TIME_FORMAT = "%H:%M"

@dataclass(frozen=True)
class AppSettings:
    """The app-wide settings the bot runs with, after the startup check"""
    buy_order: str
    strategy_priority: tuple
    market_data_plan: str
    profile: dict
    cycle_seconds: int
    premarket_job_time: time
    failed_report_time: time
    overrun_alert_count: int
    calendar_margin_days: int
    entry_model: object = field(default_factory=PassAll)
    health_rollup_time: time = time(2, 0)
    health_raw_days: int = 14
    db_full_alert_pct: float = 80
    db_full_clear_pct: float = 75
    health_query_seconds: int = 10
    db_lock_wait_seconds: int = 30
    orders_probe_seconds: int = 5
    digest_minutes: int = 60
    digest_max_tickers: int = 3
    summary_latest_time: time = time(18, 0)
    screen_run_minutes: tuple = (0, 15)
    screen_retry_minutes: int = 15
    screener_max_seconds: int = 30
    screener_float_workers: int = 4
    screener_version: str = "1.0.0"
    data_max_calls: int = DATA_MAX_CALLS_FALLBACK
    label_time_frame: str = "1Min"
    label_cost_per_share: float = 0.01
    label_retry_days: int = 3
    trading_account_max_calls: dict = field(default_factory=lambda: dict(FALLBACKS["TRADING_ACCOUNT_MAX_CALLS"]))
    trading_call_shares: dict = field(default_factory=lambda: dict(FALLBACKS["TRADING_CALL_SHARES"]))
    environment: str = "prod"
    """The environment checked for; prod by default, so a strategy limited to dev or test never loads by mistake"""

    def trading_max_calls(self, process: str, trading_mode: str) -> int:
        """Return a process's trading calls a minute: its share of its account's limit, rounded down

        Parameters:
            process (str): One of PROCESSES
            trading_mode (str): The environment's trading mode, paper or live

        Returns:
            The calls a minute its trading client's rate limiter allows
        """
        return share_of(self.trading_call_shares[process], self.trading_account_max_calls[trading_mode])

@dataclass(frozen=True)
class WatchdogSettings:
    """The watchdog's settings after its check: its weekday New York window, its heartbeat age limit and lock wait"""
    start: time
    end: time
    stale_minutes: int
    db_lock_wait_seconds: int = 30

def configured() -> dict:
    """Return the checked settings as constants.py has them

    Returns:
        {setting name: value} for each name in FALLBACKS that constants.py has; a deleted one is left out, so the
        check reports it missing and falls back
    """
    return {name: getattr(constants, name) for name in FALLBACKS if hasattr(constants, name)}

def share_of(share: float, limit: int) -> int:
    """Return a share of a calls-a-minute limit, rounded down to whole calls

    The product is rounded to SHARE_DIGITS places first, so 0.7 of 180 is 126, not 125.99999999999999 rounded down.

    Parameters:
        share (float): The part of the limit, above 0 and at most 1
        limit (int): The calls a minute being shared

    Returns:
        The whole calls a minute
    """
    return math.floor(round(share * limit, SHARE_DIGITS))

def _is_int(value) -> bool:
    """Return True for an int that isn't a bool"""
    return isinstance(value, int) and not isinstance(value, bool)

def _is_number(value) -> bool:
    """Return True for a finite int or float that isn't a bool"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def _is_run_minutes(value) -> bool:
    """Return True for a non-empty list or tuple of distinct whole minutes of a day (0 to MINUTES_PER_DAY - 1)"""
    return (isinstance(value, (list, tuple)) and len(value) > 0
            and all(_is_int(run) and 0 <= run < MINUTES_PER_DAY for run in value) and len(set(value)) == len(value))

def _is_version(value) -> bool:
    """Return True for a three-part version like 1.0.0 that fits the screener_version column"""
    return (isinstance(value, str) and len(value) <= SCREENER_VERSION_LENGTH
            and VERSION_FORMAT.fullmatch(value) is not None)

def _parse_time(value) -> time | None:
    """Return value as a time when it's text like "09:00", else None"""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, TIME_FORMAT).time()
    except ValueError:
        return None

class _Checker:
    """Look each setting up, keep it when good, else note the problem and use its fallback"""

    def __init__(self, raw: dict):
        self.raw = raw
        self.problems = []

    def pick(self, name: str, is_good, expected: str, fallback=None):
        """Return the setting when is_good accepts it, else its fallback, with the problem noted

        Parameters:
            name (str): The setting's name
            is_good (callable): Returns True for a usable value
            expected (str): What a usable value looks like, for the problem
            fallback (object): The value to fall back to; FALLBACKS[name] when None

        Returns:
            The setting or its fallback
        """
        fallback = FALLBACKS[name] if fallback is None else fallback
        if name not in self.raw:
            self.problems.append(f"{name} is missing; using {fallback!r}")
            return fallback
        value = self.raw[name]
        if is_good(value):
            return value
        self.problems.append(f"{name} {value!r} isn't {expected}; using {fallback!r}")
        return fallback

    def priority(self) -> tuple:
        """Return STRATEGY_PRIORITY without repeats or entries that aren't text, noting each one dropped

        Returns:
            The kept names, in order
        """
        names = self.pick("STRATEGY_PRIORITY", lambda value: isinstance(value, (list, tuple)), "a list of names")
        kept = []
        for name in names:
            if not isinstance(name, str):
                self.problems.append(f"STRATEGY_PRIORITY entry {name!r} isn't a strategy name; it's left out")
            elif name in kept:
                self.problems.append(f"STRATEGY_PRIORITY names {name!r} more than once; the first is kept")
            else:
                kept.append(name)
        return tuple(kept)

    def account_limits(self) -> dict:
        """Return TRADING_ACCOUNT_MAX_CALLS for each trading mode, a missing or bad entry falling back on its own

        Returns:
            {trading mode: calls a minute}
        """
        limits = self.pick("TRADING_ACCOUNT_MAX_CALLS", lambda value: isinstance(value, dict),
                           f"a dict of {ALLOWED_TRADING_MODES}")
        checked = {}
        for mode in ALLOWED_TRADING_MODES:
            fallback = FALLBACKS["TRADING_ACCOUNT_MAX_CALLS"][mode]
            limit = limits.get(mode)
            if _is_int(limit) and TRADING_ACCOUNT_MAX_CALLS_MIN <= limit <= TRADING_ACCOUNT_MAX_CALLS_MAX:
                checked[mode] = limit
                continue
            if mode not in limits:
                self.problems.append(f"TRADING_ACCOUNT_MAX_CALLS[{mode!r}] is missing; using {fallback}")
            else:
                self.problems.append(f"TRADING_ACCOUNT_MAX_CALLS[{mode!r}] {limit!r} isn't a whole number from "
                                     f"{TRADING_ACCOUNT_MAX_CALLS_MIN} to {TRADING_ACCOUNT_MAX_CALLS_MAX}; using "
                                     f"{fallback}")
            checked[mode] = fallback
        return checked

def _shares_fit(shares, limits: dict) -> bool:
    """Return True when each process has a share above 0, together at most 1, each worth a call a minute or more"""
    return (isinstance(shares, dict) and set(shares) == set(PROCESSES)
            and all(_is_number(share) and share > 0 for share in shares.values())
            and math.fsum(shares.values()) <= 1
            and all(share_of(share, limit) >= 1 for share in shares.values() for limit in limits.values()))

def _data_shares_fit(shares, limit: int) -> bool:
    """Return True when each environment has a share above 0, prod's with any other at most 1, each worth a call"""
    return (isinstance(shares, dict) and set(shares) == set(ENVIRONMENT_FILES)
            and all(_is_number(share) and share > 0 for share in shares.values())
            and all(math.fsum((shares["prod"], share)) <= 1 for name, share in shares.items() if name != "prod")
            and all(share_of(share, limit) >= 1 for share in shares.values()))

def check_app_settings(raw: dict, *, environment: str, profiles: dict = MARKET_DATA_PROFILES,
                       entry_models: dict = ENTRY_MODELS) -> tuple:
    """Check the app-wide settings and return the ones to run with, plus every problem found

    Each bad or missing setting falls back to its value in FALLBACKS, so a bad edit never stops the bot. The caller
    records and alerts each problem.

    Parameters:
        raw (dict): {setting name: value}, from configured()
        environment (str): dev, test or prod; its DATA_CALL_SHARES share of the plan's limit is the data_max_calls
        profiles (dict): MARKET_DATA_PROFILES
        entry_models (dict): ENTRY_MODELS; the named entry model is built here, once

    Returns:
        (AppSettings, problems), problems a list of readable strings, empty when everything is good
    """
    check = _Checker(raw)
    buy_order = check.pick("BUY_ORDER", lambda value: value in BUY_ORDERS, f"one of {list(BUY_ORDERS)}")
    priority = check.priority()
    plan = check.pick("MARKET_DATA_PLAN", lambda value: isinstance(value, str) and value in profiles,
                      f"one of {list(profiles)}")
    cycle_seconds = check.pick("CYCLE_SECONDS", lambda value: _is_int(value) and value > 0,
                               "a whole number of seconds above 0")
    premarket = check.pick("PREMARKET_JOB_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    report = check.pick("NOTIFY_FAILED_REPORT_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    overruns = check.pick("OVERRUN_ALERT_COUNT", lambda value: _is_int(value) and value >= 1,
                          "a whole number of 1 or more")
    margin = check.pick("CALENDAR_MARGIN_DAYS", lambda value: _is_int(value) and value >= 0,
                        "a whole number of 0 or more")
    name = check.pick("ENTRY_MODEL", lambda value: isinstance(value, str) and value in entry_models,
                      f"one of {list(entry_models)}")
    entry_model = _build_entry_model(name, entry_models, check.problems)
    rollup = check.pick("HEALTH_ROLLUP_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    raw_days = check.pick("HEALTH_RAW_DAYS", lambda value: _is_int(value) and value >= 1,
                          "a whole number of 1 or more")
    full_pct = check.pick("DB_FULL_ALERT_PCT", lambda value: _is_number(value) and 0 < value <= 100,
                          "a number above 0 and at most 100")
    clear_pct = check.pick("DB_FULL_CLEAR_PCT", lambda value: _is_number(value) and 0 < value <= 100,
                           "a number above 0 and at most 100")
    if clear_pct >= full_pct:
        full_pct, clear_pct = FALLBACKS["DB_FULL_ALERT_PCT"], FALLBACKS["DB_FULL_CLEAR_PCT"]
        check.problems.append(f"DB_FULL_CLEAR_PCT {raw.get('DB_FULL_CLEAR_PCT')} isn't below DB_FULL_ALERT_PCT "
                              f"{raw.get('DB_FULL_ALERT_PCT')}; using {full_pct} and {clear_pct}")
    query_seconds = check.pick("HEALTH_QUERY_SECONDS", lambda value: _is_int(value) and value >= 1,
                               "a whole number of 1 or more")
    lock_wait = _pick_lock_wait(check)
    probe_seconds = check.pick("ORDERS_PROBE_SECONDS",
                               lambda value: _is_int(value) and 1 <= value <= ORDERS_PROBE_MAX_SECONDS,
                               f"a whole number from 1 to {ORDERS_PROBE_MAX_SECONDS}")
    digest_minutes = check.pick("DIGEST_MINUTES",
                                lambda value: _is_int(value) and value >= DIGEST_MIN_MINUTES
                                and MINUTES_PER_DAY % value == 0,
                                f"a whole number of {DIGEST_MIN_MINUTES} or more that splits a day evenly")
    digest_max_tickers = check.pick("DIGEST_MAX_TICKERS", lambda value: _is_int(value) and value >= 1,
                                    "a whole number of 1 or more")
    latest = check.pick("SUMMARY_LATEST_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    runs = check.pick("SCREEN_RUN_MINUTES", _is_run_minutes, "a list of different whole minutes from 0 to 1439")
    retry = check.pick("SCREEN_RETRY_MINUTES", lambda value: _is_int(value) and value >= 1,
                       "a whole number of 1 or more")
    max_seconds = check.pick("SCREENER_MAX_SECONDS", lambda value: _is_int(value) and 1 <= value < cycle_seconds,
                             f"a whole number from 1 to under CYCLE_SECONDS ({cycle_seconds})",
                             fallback=min(FALLBACKS["SCREENER_MAX_SECONDS"], max(1, cycle_seconds // 2)))
    float_workers = check.pick("SCREENER_FLOAT_WORKERS",
                               lambda value: _is_int(value) and 1 <= value <= SCREENER_FLOAT_WORKERS_MAX,
                               f"a whole number from 1 to {SCREENER_FLOAT_WORKERS_MAX}")
    version = check.pick("SCREENER_VERSION", _is_version, "a three-part version like '1.0.0'")
    label_time_frame = check.pick("LABEL_TIME_FRAME",
                                  lambda value: isinstance(value, str) and value in TIME_FRAMES
                                  and kind(value) != "session", "an intraday or built time frame")
    label_cost = check.pick("LABEL_COST_PER_SHARE", lambda value: _is_number(value) and 0 <= value <= LABEL_COST_MAX,
                            f"a number from 0 to {LABEL_COST_MAX}")
    label_retry_days = check.pick("LABEL_RETRY_DAYS",
                                  lambda value: _is_int(value) and 1 <= value <= LABEL_RETRY_DAYS_MAX,
                                  f"a whole number from 1 to {LABEL_RETRY_DAYS_MAX}")
    data_max_calls = profiles[plan].get("data_max_calls")
    if not (_is_int(data_max_calls) and data_max_calls >= DATA_MAX_CALLS_MIN):
        check.problems.append(f"MARKET_DATA_PROFILES[{plan!r}] data_max_calls {data_max_calls!r} isn't a whole number "
                              f"of {DATA_MAX_CALLS_MIN} or more; using {DATA_MAX_CALLS_FALLBACK}")
        data_max_calls = DATA_MAX_CALLS_FALLBACK
    data_shares = check.pick("DATA_CALL_SHARES", lambda value: _data_shares_fit(value, data_max_calls),
                             f"a number above 0 for each of {list(ENVIRONMENT_FILES)}, prod's with any other at most "
                             f"1, each worth 1 call a minute or more")
    account_limits = check.account_limits()
    shares = check.pick("TRADING_CALL_SHARES", lambda value: _shares_fit(value, account_limits),
                        f"a number above 0 for each of {list(PROCESSES)}, together at most 1, each worth 1 call a "
                        f"minute or more on every account")
    settings = AppSettings(buy_order=buy_order, strategy_priority=priority, market_data_plan=plan,
                           profile=profiles[plan], cycle_seconds=cycle_seconds,
                           premarket_job_time=_parse_time(premarket), failed_report_time=_parse_time(report),
                           overrun_alert_count=overruns, calendar_margin_days=margin, entry_model=entry_model,
                           health_rollup_time=_parse_time(rollup), health_raw_days=raw_days,
                           db_full_alert_pct=full_pct, db_full_clear_pct=clear_pct,
                           health_query_seconds=query_seconds, db_lock_wait_seconds=lock_wait,
                           orders_probe_seconds=probe_seconds,
                           digest_minutes=digest_minutes, digest_max_tickers=digest_max_tickers,
                           summary_latest_time=_parse_time(latest),
                           screen_run_minutes=tuple(runs), screen_retry_minutes=retry, screener_max_seconds=max_seconds,
                           screener_float_workers=float_workers, screener_version=version,
                           data_max_calls=share_of(data_shares[environment], data_max_calls),
                           label_time_frame=label_time_frame, label_cost_per_share=label_cost,
                           label_retry_days=label_retry_days, trading_account_max_calls=account_limits,
                           trading_call_shares=dict(shares), environment=environment)
    return settings, check.problems

def check_watchdog_settings(raw: dict) -> tuple:
    """Check the watchdog's settings and return the ones to run with, plus every problem found

    Each bad or missing setting falls back, like check_app_settings.

    Parameters:
        raw (dict): {setting name: value}, from configured()

    Returns:
        (WatchdogSettings, problems)
    """
    check = _Checker(raw)
    start = _parse_time(check.pick("WATCHDOG_START", lambda value: _parse_time(value) is not None, "a time as HH:MM"))
    end = _parse_time(check.pick("WATCHDOG_END", lambda value: _parse_time(value) is not None, "a time as HH:MM"))
    stale = check.pick("WATCHDOG_STALE_MINUTES", lambda value: _is_int(value) and value >= 1,
                       "a whole number of 1 or more")
    lock_wait = _pick_lock_wait(check)
    if start >= end:
        check.problems.append(f"WATCHDOG_START {start:%H:%M} isn't before WATCHDOG_END {end:%H:%M}; using "
                              f"{FALLBACKS['WATCHDOG_START']!r} - {FALLBACKS['WATCHDOG_END']!r}")
        start, end = _parse_time(FALLBACKS["WATCHDOG_START"]), _parse_time(FALLBACKS["WATCHDOG_END"])
    return WatchdogSettings(start=start, end=end, stale_minutes=stale, db_lock_wait_seconds=lock_wait), check.problems

def _pick_lock_wait(check: _Checker) -> int:
    """Return DB_LOCK_WAIT_SECONDS, or its fallback with the problem noted"""
    return check.pick("DB_LOCK_WAIT_SECONDS", lambda value: _is_int(value) and 1 <= value <= DB_LOCK_WAIT_MAX_SECONDS,
                      f"a whole number from 1 to {DB_LOCK_WAIT_MAX_SECONDS}")

def _build_entry_model(name: str, entry_models: dict, problems: list):
    """Return the entry model built from entry_models, or pass_all with the problem noted when it can't be built"""
    try:
        model = entry_models[name]()
    except Exception as error:
        health_log.error(f"Entry model {name!r} couldn't be built", exc_info=error)
        problems.append(f"ENTRY_MODEL {name!r} couldn't be built ({type(error).__name__}: {error}); using "
                        f"{PassAll.NAME!r}")
        return PassAll()
    if not all(isinstance(getattr(model, part, None), str) for part in ("NAME", "VERSION")):
        problems.append(f"ENTRY_MODEL {name!r} has no text NAME and VERSION; using {PassAll.NAME!r}")
        return PassAll()
    return model

def unknown_priority_names(priority: tuple, runnable: dict) -> list:
    """Return the STRATEGY_PRIORITY names no runnable strategy has (they're ignored when ordering buys)

    Parameters:
        priority (tuple): AppSettings.strategy_priority
        runnable (dict): {name: Strategy} from load_strategies

    Returns:
        The unknown names, in priority order
    """
    return [name for name in priority if name not in runnable]
