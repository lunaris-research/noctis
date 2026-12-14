# How and when to write tests

The method for deciding *what* to test on any function in this repo, so it doesn't have to be worked out again each time. How a test should look (names, docstrings, Arrange / Act / Assert, fakes) is in `docs/code_style.md`, "Tests".

---

## The method: read the function, hunt for these five things

There's no fixed list of tests a function needs: you find them by reading the code with these five questions in mind. Each one points to a concrete test.

**1. Every `if` / `else` branch is a separate path that needs its own test.**
Something different happens on each side of a condition, and an untested side only runs under conditions normal use might not hit.
*Example:* `ChangeLog.failed` (`src/logger.py`) has one branch: `if key in self.failing`. That's two tests: the first failure logs and returns `True`; a second failure of the same key logs nothing and returns `False`.

**2. Guards: anywhere the code checks "is there even anything here?" or rounds and floors.**
A guard exists because something breaks without it (a `KeyError`, a `ZeroDivisionError`, a `None` where a number was expected, a fraction of a share). That breaking case is exactly what to test.
*Example:* `FixedBudgetSizer.size` (`src/risk/sizers.py`) floors to whole shares. Test a price above the budget slice (made-up numbers: a $50 slice, a $60 share) and assert `quantity == 0`, not `0.83`.

**3. Anything a docstring states as a rule.**
"Never", "only", "isn't cleared until": the author wrote down what would count as a bug, often because it already went wrong once.
*Example:* `FailedWrites`' docstring (`src/engine/saving.py`) says *"a name added this cycle isn't cleared until the next"*. Test: `add("orders")`, then `discard("orders")` in the same cycle, and assert `"orders"` is still in the set; after `new_cycle()`, the same `discard` clears it.

**4. State that changes across calls.**
Anything stored on `self` and changed over time breaks only after a *sequence* of calls, so a single-call test won't catch it.
*Example:* `ChangeLog` must alert once when a problem starts and once when it ends. Test the whole sequence: `failed` → `failed` (silent) → `recovered` (logs) → `recovered` (silent) → `failed` (logs again, a new outage).

**5. What happens when "the thing that's supposed to exist" doesn't.**
Empty input, no prior state, too few candles to warm up an indicator, a ticker with no data, a day with no trades, a missing setting. A live run hits these eventually; if no test ever did, that path has never run at all.
*Example:* `combine` (`src/watchlist/builder.py`) on a day with no screener hits (`screened=[]`) must still return the popular tickers up to `max_tickers`, and an empty `popular` too must give `[]`, not an error.

---

## What makes an assertion worth having

Assert against the value that **would** appear if the bug you're guarding against came back. If you can't say what wrong value the assertion catches, it isn't testing anything.

*Weak:* `assert result is not None`
*Better:* `assert sizing.quantity == 3`: with a $100 slice and a $30 share (made-up numbers), only flooring gives 3; a regression gives `3.33` or `4`.

---

## When to write tests

1. **Tests first** (the rule in `CLAUDE.md`): for new code and bug fixes, write the test, run it, and see it fail *for the right reason* before writing the code. A test that was never seen failing may pass either way.
2. **A bug fix starts with the test that reproduces it.** That's the only proof the test would have caught the bug.
3. **Before refactoring,** test the current behaviour first, so the tests tell you the refactor changed nothing.
4. **Unit or integration:**
   - **Unit** (`tests/unit`): pure logic, and anything whose outside world can be passed in as a fake (a fake Alpaca client, a fake clock, a fake notifier). Fast, no database.
   - **Integration** (`tests/integration`): anything that writes SQL or depends on the schema, grants or views. These run against a throwaway `noctis_test` database rebuilt from `sql/` (SQL Server Express at `localhost\SQLEXPRESS`). Don't fake the database to test SQL: a fake can't catch a missing grant or a wrong column.

---

## Repo-specific things worth remembering

- **Nothing reads the clock or `.env` in a test.** Strategies never read the clock (the engine stamps the time), and code that needs "now" takes it as an argument or a clock object, so pass a fixed time. Secrets come through `credentials`; `tests/conftest.py` gives every test an empty, fake secret store (`fake_store`, `use_secrets`).
- **Importing never connects.** Clients are built in `main.py` and passed in, so any module imports cleanly in a test; pass a fake where the code takes a client.
- **Made-up numbers only.** Never use real prices, account sizes or P&L from the database in a test.
- **New migration → `BUILD_FILES`.** A new `sql/migrations/NNN_*.sql` must be added to `BUILD_FILES` in `tests/integration/conftest.py`, or the integration database is built without it.
- **New table or column → the reader lists.** `tests/integration/test_claude_reader_permissions.py` fails until it's in one of its lists.
- **Guard tests check the code itself:** `test_code_style.py` (docstrings and import headers in `src/` and `tests/`), `test_no_plan_references.py` (no plan IDs in code, SQL, test names, scripts and docs), `test_front_doors.py` (nothing reaches inside a package). When one fails, fix the code, not the guard.
