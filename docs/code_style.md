# Noctis Code Style

The format every new or rewritten file follows. Based on `src/config/settings.py`.

Scripts in `scripts/` are exempt from this guide, except "No plan references". They may also import from inside a package, as tests do.

## Module docstring

```python
"""
file_name.py
One line: what this module is for
"""
```

## Imports

Three groups in this order, each with its header, separated by a blank line. Leave out a group that's empty.

```python
#Standard Library
from datetime import datetime

#Third Party Libraries
import pandas as pd

#Local Imports
from logger import db_log
```

## Function docstrings

Public functions: a one-line summary, then `Parameters:`, `Returns:` and (only if the function raises on purpose) `Raises:`. Each parameter is `name (type): description`. A blank line between sections.

```python
def to_minutes(time_frame: str) -> int:
    """Return the length of one candle in minutes

    Parameters:
        time_frame (str): A key in TIME_FRAMES, e.g. "15Min"

    Returns:
        The candle length as an int, e.g. 15

    Raises:
        ValueError if time_frame isn't in TIME_FRAMES
    """
```

- Functions that take no parameters leave out `Parameters:`; functions that return nothing leave out `Returns:`.
- `*args` and `**kwargs` are listed with their stars: `*others (iterable): Groups of names`.
- Extra detail a caller needs (units, time zones, what an empty input does) goes after the summary line, before `Parameters:`.
- Private helpers (name starts with `_`) get a one-line docstring only.
- Summary lines start with a verb ("Return", "Insert", "Check"). No period at the end.
- Keep them short. A docstring keeps what the function does, what it returns or raises when the name and signature don't say, and any behavior a caller would get wrong without being told (it never raises, it doesn't commit, it never blocks a sell). It drops how the code does it, the reasons behind it, its callers, history, and settings the code already names.

## Comments

None unless the code can't be understood without one (a non-obvious *why*). No section banners, no restating the code. Design reasons go in the module's guide (`docs/guides/`).

## No plan references

No task, decision, phase or review IDs in code, docstrings, comments, SQL, test names or docs: a ticket's prefix and number, a PR's decision number, a phase, step or PR number, a review finding's letter and number, or a test named after a ticket. The plan they point to is private, so only the owner and Claude can read them. Name the thing instead ("the fill handler", "the no-snapshot sell path"). `tests/unit/test_no_plan_references.py` lists every form it catches and fails when one comes back (in `src/`, `tests/`, `scripts/`, `sql/`, the root docs and `docs/` outside `docs/personal/`; a guide may number the steps of its own procedure).

## Error messages

Say what was wrong and what was expected, built from the real data so they never go out of date:

```python
raise ValueError(f"Unknown time frame {time_frame!r}. Expected one of {list(TIME_FRAMES)}")
```

## Error handling

Catch the specific exceptions you expect (`pyodbc.Error`, `BrokerUnavailable`, `OrderRejected` ...). Every `except` does something the caller can see: returns a result that says what happened, retries, or re-raises as the error the caller acts on (`raise BrokerUnavailable(...) from error`).

`except Exception` only where an unexpected error must not stop the bot: the outer edge of a loop or background task, or a call into swappable code like a parameter provider. There:

- the specific `except` blocks come first
- roll back any open transaction
- log the exception type and message
- alert with `send("critical", ...)`, saying what happened and what the bot does next

```python
try:
    result = catch_up(conn, broker, now)
    conn.commit()
except BrokerUnavailable as error:
    trades_log.warning(f"Catch-up skipped, Alpaca didn't answer: {error}")
except Exception as error:
    conn.rollback()
    trades_log.error(f"Catch-up failed: {type(error).__name__}: {error}")
    send("critical", f"The fill stream's catch-up failed ({type(error).__name__}: {error}). It tries again every minute.")
```

- Never a bare `except:`, and never an `except` that only passes.
- A fallback value logs a warning and records that it was used (`limited_by=("fallback",)`), so the switch shows up in the data.
- At startup, a bad strategy or setting is skipped, recorded in `bot_events` and alerted. It never stops the rest of the bot.

## Failure checklist

Check every new or changed function against these before calling it done; `/plan-check` asks them of a design and `/pr-ready` of a branch. Each comes from a bug a review found in the end-of-day audit.

1. **One bad item:** in every loop or batch, when one item (an activity, a fill, a day, a row) is bad, it's skipped, recorded and alerted, and the rest go on. Only an outage (the broker, the database connection) stops the batch. *Example: one unreadable saved fill stopped the whole fill catch-up.*
2. **Exception lists:** code that reads outside data catches the same named tuple everywhere (`KeyError, TypeError, ValueError, ArithmeticError, AttributeError`: `decimal.InvalidOperation` is an `ArithmeticError`, a non-dict raises `AttributeError`). *Example: the retry pass missed `InvalidOperation`.*
3. **Alert on change:** one alert when something breaks, one when it recovers. Check the second run, the second day and a restart, and that a recovery in one place doesn't clear an outage still going on elsewhere. *Example: outage and recovery alerts flipped at every catch-up.*
4. **Outside data vs columns:** every outside value fits its column's type and size (symbol length, text length, DECIMAL precision); what doesn't fit is handled before the insert, not by a database error. *Example: an option symbol (over 10 characters) stopped the audit.*
5. **Times and windows:** check every window's edges (New York vs UTC midnight, half days, holidays, weekends), what "now" means when a past day is processed, and that tests never depend on the real clock (`DEFAULT SYSUTCDATETIME()` columns). *Example: activities pulled to the day's end while cash was read now.*
6. **Lifecycle:** for anything that opens and closes (a failure, a block, an outage), list every way it opens, every way it closes and who closes it; partial information never closes it. *Example: a run that couldn't read an activity lifted an older block.*
7. **Running totals:** a total kept from a fixed starting point drifts when each item rounds; compare from a recent known-good point or let the tolerance grow. *Example: the cash check summed from the first-ever run.*

## Versions

Every version is three parts, `"1.0.0"` (major.minor.patch), and is saved with what it produced, so rows made the same way can be found again. Which part to bump:

| Change | Bump | Means for what was saved |
|---|---|---|
| Something already saved changes meaning: a formula, an input, a unit, a rule; or something is removed or renamed | **major** | rows of different majors can't be compared or mixed; models trained on the old major are retrained |
| Only something new is added; everything already there gives the same results | **minor** | rows mix; the new parts are missing on older rows |
| A bug fix: a result that broke its documented rule | **patch** | same meaning; the guide's history names what was fixed, so older rows can be dropped |
| Same results (a refactor) | none | nothing |

Each guide gives its own examples: features in `docs/guides/ml.md` section 3d (guarded by tests), a strategy's `VERSION` in `docs/guides/strategies.md`, `LABEL_VERSION` in `docs/guides/labels.md`, an entry model's `VERSION` in `docs/guides/ml.md` section 3f.

## Tests

Same module docstring and import groups as any other file.

**Location:** unit tests in `tests/unit/test_<area>_<module>.py` (e.g. `test_strategy_base.py`), integration tests in `tests/integration/`.

**Names describe the expected result**, so a failing test says what broke:

```python
def test_buy_sets_stop_below_entry():       # yes
def test_buy_signal_on_make_signal():       # no: says what runs, not what should happen
```

**Every test gets a one-line docstring** saying what it proves. It starts with a verb and has no period, like other summary lines. No `Parameters:` / `Returns:`.

**Arrange, Act, Assert:** set up the inputs, run the one thing being tested, check the result. Separate the three parts with a blank line.

```python
def test_buy_sets_stop_below_entry():
    """Place a buy's stop 2% below the entry price"""
    strategy = CompleteStrategy()

    signal = strategy.make_signal(ticker="AAPL", side="buy", reason="test", entry_price=100, features={})

    assert signal.stop_price == pytest.approx(98)
```

**Rules:**

- One behavior per test.
- `pytest.raises` always has `match=`, so the test proves which error was raised. Only the line expected to fail goes inside the `with` block.
- Compare calculated decimals with `pytest.approx`, never `==`.
- Fakes (stand-in classes, e.g. `CompleteStrategy`) and shared sample data go at the top of the file in `UPPER_CASE` (data) or a descriptive class name (fakes), each with a one-line docstring. Shared by several files → move them to `conftest.py`.
- Every docstring in `tests/` is one line: tests, fixtures, helpers and fakes. A fake's methods get one only when their behavior isn't obvious. `tests/unit/test_code_style.py` checks this along with the module docstring and import headers.
- Fake names describe what they contain (`IncompleteStrategy`), not an attitude (`Lazy`).

## Logging

Category loggers from `logger.py` only (`db_log`, `api_log` ...). Every-cycle events at `debug`, things worth reading later at `info`, problems at `warning` and up. Include the caught exception (`e`) in error lines.
