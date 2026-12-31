"""
registry.py
Check every strategy at startup, register new ones and match each with its strategies row
"""

#Standard Library
from dataclasses import dataclass, replace

#Local Imports
from logger import health_log
from notifications import counted
from storage.events import insert_bot_event
from storage.strategies import (SEEDED_STRATEGIES, count_open_positions, count_working_buys, get_strategy_rows,
                                register_strategy)
from strategies.base import Strategy

STRATEGY_SKIPPED = "strategy_skipped"
STRATEGY_LOADED = "strategy_loaded"

def compare_with_row(strategy, row_name: str, row: dict) -> list:
    """Return every difference between a strategy's settings and its strategies row

    Parameters:
        strategy (Strategy): A strategy that passed check_settings
        row_name (str): Its row's name
        row (dict): Its row from get_strategy_rows

    Returns:
        A list of readable differences, empty when they match
    """
    differences = []
    if strategy.NAME != row_name:
        differences.append(f"NAME is {strategy.NAME!r} in the class but {row_name!r} in the strategies table")
    if strategy.TIME_FRAME != row["time_frame"]:
        differences.append(f"TIME_FRAME is {strategy.TIME_FRAME!r} in the class "
                           f"but {row['time_frame']!r} in the strategies table")
    if strategy.DEFAULT_HOLDING_TYPE != row["default_holding_type"]:
        differences.append(f"DEFAULT_HOLDING_TYPE is {strategy.DEFAULT_HOLDING_TYPE!r} in the class "
                           f"but {row['default_holding_type']!r} in the strategies table")
    return differences

@dataclass(frozen=True)
class StrategyCheck:
    """What the startup check found about one strategy class, or about a strategies row no class has

    reason says why it can't run (None when it can), and blocked whether that's its ENVIRONMENTS leaving this one out;
    strategy is None for a row with no class, row_name and row are None without a row.
    """
    name: str
    strategy: Strategy | None = None
    reason: str | None = None
    row_name: str | None = None
    row: dict | None = None
    open_positions: int = 0
    working_buys: int = 0
    blocked: bool = False

    @property
    def holds(self) -> bool:
        """True when it has open positions or working buys, whose sells it would run"""
        return bool(self.open_positions or self.working_buys)

    @property
    def can_run(self) -> bool:
        """True when startup would load it"""
        return self.reason is None

    @property
    def is_new(self) -> bool:
        """True when startup would register it"""
        return self.can_run and self.row is None

    @property
    def mode(self) -> str | None:
        """Its row's mode, None without a row"""
        return self.row["mode"] if self.row else None

    @property
    def time_frame(self) -> str | None:
        """The class's time frame, or its row's when no class has it"""
        return self.strategy.TIME_FRAME if self.strategy else self.row["time_frame"]

def check_classes(strategies: list, profile: dict, environment: str) -> list:
    """Check every strategy class on its own, without the database

    A strategy whose ENVIRONMENTS leaves this environment out is blocked, and isn't checked further since it can't run
    here; any other whose check_settings raises anything gets the error as its reason.

    Parameters:
        strategies (list): One instance of every strategy class
        profile (dict): The market data profile from get_market_data_profile
        environment (str): dev, test or prod (AppSettings.environment)

    Returns:
        One StrategyCheck per strategy, in order, without rows
    """
    names = [strategy.NAME for strategy in strategies]
    checks = []
    for strategy in strategies:
        name = strategy.NAME if isinstance(strategy.NAME, str) and strategy.NAME else type(strategy).__name__
        blocked = _blocked_reason(strategy, environment)
        reason = blocked or _settings_problem(strategy, name, profile)
        if reason is None and names.count(name) > 1:
            classes = [type(other).__name__ for other in strategies if other.NAME == name]
            reason = f"NAME {name!r} is used by more than one strategy class ({', '.join(classes)})"
        checks.append(StrategyCheck(name=name, strategy=strategy, reason=reason, blocked=blocked is not None))
    return checks

def check_strategies(conn, strategies: list, profile: dict, environment: str) -> list:
    """Check every strategy class and match it with its strategies row, writing nothing

    A row no class has can't run when it's shadow or live, or off while it holds positions or has a buy working (its
    sells can't run); the seeded manual and unknown rows are never reported.

    Parameters:
        conn (Connection): An open database connection
        strategies (list): One instance of every strategy class
        profile (dict): The market data profile from get_market_data_profile
        environment (str): dev, test or prod (AppSettings.environment)

    Returns:
        One StrategyCheck per strategy, in order, then one per row with no class that startup would skip
    """
    rows = get_strategy_rows(conn)
    class_names = [strategy.NAME for strategy in strategies]
    checks, matched = [], set()
    for check in check_classes(strategies, profile, environment):
        row_name = _find_row_name(check, rows, class_names)
        if row_name is not None:
            matched.add(row_name)
            check = replace(check, row_name=row_name, row=rows[row_name])
            if check.can_run:
                differences = compare_with_row(check.strategy, row_name, check.row)
                check = replace(check, reason="; ".join(differences) if differences else None)
        checks.append(check if check.can_run else _with_holdings(conn, check))

    for name, row in rows.items():
        if name in matched or name in SEEDED_STRATEGIES:
            continue
        check = _with_holdings(conn, StrategyCheck(
            name=name, reason=f"is in {row['mode']} mode in the strategies table but no strategy class has this name",
            row_name=name, row=row))
        if row["mode"] != "off" or check.open_positions or check.working_buys:
            checks.append(check)
    return checks

def _blocked_reason(strategy, environment: str) -> str | None:
    """Return why the strategy's ENVIRONMENTS keeps it out of this environment, or None"""
    allowed = strategy.ENVIRONMENTS
    if not isinstance(allowed, tuple) or not allowed or environment in allowed:
        return None
    return f"ENVIRONMENTS lets it run only in {', '.join(map(str, allowed))}, not in {environment}"

def _settings_problem(strategy, name: str, profile: dict) -> str | None:
    """Return why check_settings refuses a strategy, or None; a bug in it is logged with its traceback"""
    try:
        strategy.check_settings(profile)
    except ValueError as error:
        return str(error) or f"check_settings raised {type(error).__name__} with no message"
    except Exception as error:
        health_log.error(f"check_settings of {name} raised a bug", exc_info=error)
        return f"check_settings raised {type(error).__name__}: {error}"
    return None

def _database_name(name: str) -> str:
    """Return the name as the database compares it: without capitals or trailing spaces"""
    return name.rstrip(" ").lower()

def _find_row_name(check: StrategyCheck, rows: dict, class_names: list) -> str | None:
    """Return the name of the class's row, or None; a broken class never takes one spelled like another class's NAME"""
    name = check.strategy.NAME
    if not isinstance(name, str):
        return None
    if name in rows:
        return name
    found = next((row_name for row_name in rows if _database_name(row_name) == _database_name(name)), None)
    return None if not check.can_run and found in class_names else found

def _with_holdings(conn, check: StrategyCheck) -> StrategyCheck:
    """Return the check with its row's open positions and working buys"""
    if check.row is None:
        return check
    strategy_id = check.row["strategy_id"]
    return replace(check, open_positions=count_open_positions(conn, strategy_id),
                   working_buys=count_working_buys(conn, strategy_id))

def _save_skip(conn, check: StrategyCheck) -> dict:
    """Log a skipped strategy, save its strategy_skipped event and return its entry for skip_alert"""
    insert_bot_event(conn, STRATEGY_SKIPPED, details=f"{check.name}: {check.reason}",
                     strategy_id=check.row["strategy_id"] if check.row else None)
    health_log.warning(f"Skipped strategy {check.name}: {check.reason}")
    return {"name": check.name, "reason": check.reason, "open_positions": check.open_positions,
            "working_buys": check.working_buys}

def load_strategies(conn, strategies: list, profile: dict, environment: str) -> tuple:
    """Return the strategies that can run and every one that has to sit out, as check_strategies finds them

    A new strategy is registered in shadow mode; each skip is saved as a strategy_skipped event, except a blocked one
    that holds nothing here, which is only logged (it's meant to sit out). Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        strategies (list): One instance of every strategy class
        profile (dict): The market data profile from get_market_data_profile
        environment (str): dev, test or prod (AppSettings.environment); a blocked strategy is never registered

    Returns:
        (runnable, skipped): runnable = {name: strategy} for every strategy that passed, in any mode (an off
        strategy still runs its sells); skipped = a list of {"name", "reason", "open_positions", "working_buys"}
    """
    runnable = {}
    skipped = []
    for check in check_strategies(conn, strategies, profile, environment):
        if check.blocked and not check.holds:
            health_log.info(f"Strategy {check.name} isn't loaded: {check.reason}")
            continue
        if not check.can_run:
            skipped.append(_save_skip(conn, check))
            continue
        if check.is_new:
            register_strategy(conn, check.name, check.strategy.TIME_FRAME, check.strategy.DEFAULT_HOLDING_TYPE)
            health_log.info(f"New strategy {check.name} registered in shadow mode: set it to live and give it a budget "
                            "to trade")
        runnable[check.name] = check.strategy

    health_log.info(f"Strategies loaded: {len(runnable)} can run ({sorted(runnable)}), {len(skipped)} skipped")
    return runnable, skipped

def save_loaded(conn, runnable: dict) -> list:
    """Save one strategy_loaded event per runnable strategy, with its strategy_id and VERSION; doesn't commit

    A runnable strategy's name is its row's (startup skips any other), so a missing row means it was removed since.

    Parameters:
        conn (Connection): An open database connection
        runnable (dict): {name: Strategy} from load_strategies

    Returns:
        The names with no strategies row, left out and logged
    """
    rows = get_strategy_rows(conn) if runnable else {}
    missing = []
    for name, strategy in runnable.items():
        if name not in rows:
            health_log.warning(f"strategy_loaded not saved for {name}: it has no strategies row")
            missing.append(name)
            continue
        insert_bot_event(conn, STRATEGY_LOADED, details=strategy.VERSION, strategy_id=rows[name]["strategy_id"])
    return missing

def skip_alert(skipped: list) -> str | None:
    """Return the Discord message for the skipped strategies

    Parameters:
        skipped (list): The skipped list from load_strategies

    Returns:
        The message, or None when nothing was skipped
    """
    if not skipped:
        return None
    lines = [f"{counted(len(skipped), 'strategy', 'strategies')} skipped at startup. The others run."]
    for skip in skipped:
        line = f"- {skip['name']}: {skip['reason']}"
        if skip["open_positions"]:
            line += f". It holds {counted(skip['open_positions'], 'position')} it can't sell until this is fixed."
        if skip["working_buys"]:
            line += (f". It has {counted(skip['working_buys'], 'buy')} still working that it couldn't sell until this "
                     "is fixed.")
        lines.append(line)
    lines.append("Fix the strategy class or its strategies row, then restart.")
    return "\n".join(lines)
