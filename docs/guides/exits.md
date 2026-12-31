# How Noctis Closes Positions

A guide to the exits module: how a position gets sold safely, when day positions are closed at the end of the day, and what happens when something goes wrong halfway. Real values in the examples come from `tests/integration/test_exit_close.py`, `tests/integration/test_exit_sweep.py` and `tests/unit/test_exits.py`.

**Words used here:**

- **Position:** shares one strategy bought in one ticker and still holds, from the buy until they're sold.
- **Close:** selling a position's shares, by any route (a signal, the end of the day, a stop or target at Alpaca).
- **Leg:** one of the stop-loss and take-profit orders sent with a buy (`docs/guides/execution.md`).
- **Sweep:** `run_exits`, the once-a-cycle pass that closes every position that has to close now.
- **Short:** holding fewer than zero shares, which happens only if the bot sells more than it owns. Exits must never cause one.

**Files:**

| File | Job |
|---|---|
| `exits/__init__.py` | The front door. The rest of the bot imports only from here. |
| `exits/close.py` | `close_position`: close **one** position (cancel its legs, count its shares, sell). |
| `exits/sweep.py` | `run_exits`: once per cycle, find every position that has to close **now** and close each. |
| `exits/watch.py` | `ExitWatch`: what the exits remember between cycles (closes in progress, alerts already sent). |
| `exits/shares.py` | `ShareBook`: the cycle's one Alpaca share count, read once, lowered by every sell, and the tickers spent this cycle. |
| `storage/exits.py` | The queries: open positions by holding type, closes in progress, a position's orders, open day buys, the orders a started close still has to cancel. Also checks that a close's rows aren't held (`check_close_rows`) and saves a close's start. |
| `data/market_calendar.py` | `session_times`: today's real open and close (early closes included); `is_market_open`: the one regular-hours rule. |
| `config/constants.py` | `END_OF_DAY_CLOSE_MINUTES`, `CANCEL_WAIT_SECONDS`, `CLOSING_ALERT_MINUTES`. |

---

## 1. The big picture

```
 engine, an approved sell signal ──► close_position(position, "signal")      one position, now
 engine, every cycle             ──► run_exits(...)                          every position due now
                                         └─► close_position(...) for each

 close_position:  a sell already out? → cancel its legs and wait → count its shares → place_order(sell)
```

Every sell the bot makes goes through `close_position`, so the rules below hold for all of them: never two sells for the same shares, never a short, never a sell while a leg still reserves the shares.

### Why closing needs its own module

Two facts about Alpaca make "just send a sell" unsafe:

| Fact | What goes wrong if ignored |
|---|---|
| A bracket's stop and target **reserve** the shares. | The sell is rejected ("insufficient qty"). |
| `day` time in force expires **orders**, never **positions**. | At 16:00 the stop and target expire, the shares stay, and the position sits overnight with **no stop**. |

And one fact about the account:

| Fact | What goes wrong if ignored |
|---|---|
| Alpaca keeps **one position per ticker** for the whole account. | Two strategies holding 50 AAPL each show as 100. Selling by the wrong count can sell another strategy's shares or open a **short**. |

---

## 2. The front door

Other code imports only from `exits`:

| Name | What it does | Called by |
|---|---|---|
| `close_position(position, reason, conn, broker, ...)` | Closes one position safely; returns an `ExitResult` with a status (section 3a) | `engine/orders.py` (signal sells) and `run_exits` |
| `run_exits(conn, broker, calendar, now, watch, book)` | Once per cycle: closes everything that has to close now; returns an `ExitReport` (section 3b) | `engine/cycle.py` |
| `ShareBook` | The cycle's one Alpaca share count, lowered by every sell | `engine/cycle.py`, `engine/orders.py` |
| `ExitWatch` | What exits remember between cycles (section 3c) | `engine/cycle.py`, `engine/orders.py` |
| `remaining_shares`, `close_time` | A position's shares from its own orders; when the end-of-day close starts | tests and the paper check |

### How the rest of the bot uses it

| Who | Calls | When |
|---|---|---|
| Engine, sell signal | `close_position(position, "signal", conn, broker, price=..., watch=watch, signal_id=...)` for each open position of that strategy in the ticker, after risk and the pre-order review say yes; with no risk snapshot straight away, saved taken with the shares held; with no share count from Alpaca either, `watch.start(position, "signal")` hands it to the sweep | Any time in market hours |
| Engine, every cycle | `run_exits(conn, broker, calendar, now, watch, book)`, in its own step guard so a bug elsewhere never stops it. The book is the cycle's one `ShareBook`, shared with its signal sells, so they draw from the same count | Every cycle |
| Fill stream | Books the sell fill with the order's `exit_reason` and closes the position | When Alpaca reports the fill |
| Reconciliation | Owns database-vs-Alpaca mismatch alerts; exits only log both counts | Every cycle |

Each close writes one `trades.log` line with all the counts, e.g.:

```
Closing position 42 (momentum AAPL, end_of_day): database 10, its orders 6, Alpaca 6, selling 6
```

---

## 3a. Closing one position: `close_position`

```
 close_position(position, "signal", conn, broker)
   │
   ├─ 1. a sell for it already out?           → "order_pending" (never send two; the sweep tries again)
   │
   ├─ 2. save that the close started (when, why, which signal) → COMMIT, so a restart finds it
   │       then cancel every order still working on it (stop, target, rest of a partly filled buy,
   │       and its buy's leg even when that leg's fill was booked to another position)
   │       then ask Alpaca about each one every second, up to CANCEL_WAIT_SECONDS (10)
   │       ├─ Alpaca unreachable               → "broker_unavailable"
   │       ├─ still pending_cancel after 10 s  → "cancel_pending"
   │       └─ all canceled / filled / expired  → save the answers → COMMIT
   │
   ├─ 3. shares to sell = min( what its own orders say it holds , what Alpaca holds of the ticker )
   │       ├─ Alpaca shows a negative count    → "short" + critical alert, nothing sold
   │       └─ 0 or less                        → "nothing_to_sell" (a leg already sold it)
   │
   └─ 4. place_order(sell, exit_reason="signal", position_id=...)   → "sent" / "rejected" / "unknown"
```

### Step 2: saving the start

**Its rows are checked first.** `close_position` reads the rows its sell writes or refers to (the position, its strategy and ticker, the orders it cancels) with a locking read (`check_close_rows`). A row another connection holds longer than `DB_LOCK_WAIT_SECONDS` fails the close with a lock timeout before anything is cancelled, so the stop and target keep working and the next sweep tries again. Without the check, the cancels would go out and the sell's insert would then fail on the held row, leaving the position with no stop.

Once the first cancel goes out, the position may have no stop. If the bot restarted right then and remembered nothing, a swing position would sit unprotected until its strategy sold it. So just before the first cancel, `close_position` commits three columns on the position's row (`save_close_start`):

| Column | Example | Meaning |
|---|---|---|
| `closing_started_at` | `2026-11-09 17:00` | when the close started (UTC); a retry keeps the first time |
| `closing_reason` | `signal` | why; a retry keeps the first reason |
| `closing_signal_id` | `7` | the newest signal that asked for it, empty for exits |

- **Nothing clears them.** A started close ends when the position closes.
- **A close that touched nothing saves no start** (no share count, a ticker spent this cycle, a short): its stop and target still work.
- **The start can't be saved** (a data error or a bug): it's rolled back, alerted once, and the close goes on. Only the watch knows that close then, so a restart before its sell row is saved forgets it. One more alert says when that ends: a later try saved it, its sell is saved, or the position closed.
- **A newer signal** replaces `closing_signal_id`, even while a sell is still out. If only that fails to save, it's logged: the restart finds the close anyway.
- **The connection is lost while saving it** (or its rollback fails): nothing is cancelled. The next cycle tries again.

### Step 2: the cancel race

Cancelling isn't instant. Alpaca first says `pending_cancel`, then `canceled`. In between, the stop can still fill. That's why the bot **asks Alpaca** for each leg's final status instead of trusting its own database (the fill stream may be a second behind).

| What Alpaca answers about the stop | What the bot does |
|---|---|
| `canceled`, 0 filled | Sell all 10 |
| `canceled`, 4 filled (sold 4 before the cancel landed) | Sell the other 6 |
| `filled`, 10 filled | Sell nothing: the stop already closed it |
| `pending_cancel` → `pending_cancel` → `canceled` | Wait 1 s twice, then sell |
| `pending_cancel` for all 10 s | Sell nothing now; try again next minute |
| No such order, for under 3 minutes in a row | Sell nothing now; try again next minute |
| No such order, 3 minutes in a row (`CLOSING_ALERT_MINUTES`) | Save it as `not_sent`, one critical alert, then sell |
| No such order, but 4 had filled before | The same, and its 4 filled shares still count: sell the other 6 |
| An order given up on earlier that Alpaca has after all | One critical alert, cancel it, then sell |
| Cancel refused: "order is not cancelable" | Not an error: the race already ended. Read the final status and carry on |

**Giving up on a missing order.** Alpaca can fail to find an order for a moment, so one "no such order" proves nothing. The count runs per order (`Closing.missing` in the watch) and starts again when Alpaca finds the order, when Alpaca doesn't answer, and after a restart. The sell can still be refused if Alpaca holds the shares for an order it said it didn't have: the close is then tried again every minute, and each try looks those orders up first.

If the answers can't be saved once the legs are final (a data error, not a lost connection), `close_position` raises `execution.AnswerNotSaved` and sends no sell: the legs are cancelled at Alpaca but the database doesn't say so yet. `ExitWatch.unsaved_cancels` holds the position from just before its first cancel until every answer is final and saved (so also when a cancel is slow, Alpaca stops answering halfway, or it can't find one of the orders), which keeps `order_answers` failing and buys blocked until a later try saves them or the position closes (`docs/guides/engine.md` section 6). A signal sell records it right away; the sweep records `database_down`, which blocks that cycle's buys, and the next cycle takes over. A lost connection is raised as it is.

### Step 3: counting shares

`remaining_shares` adds up the position's **own orders**: filled buys minus filled sells, using Alpaca's fresh answer for every order it just asked about.

```
 buy        filled 10   (+10)
 stop       filled  4   ( -4)   ← Alpaca's answer, the database may still say 0
 target     filled  0   ( -0)
 ─────────────────────────────
 remaining              6
```

**A leg booked to another position.** If the target's first fill arrived before the leg had a row, it was saved as a manual sell of another position, and the rest of its fills follow. Those shares came out of that position, so only what the leg sold **beyond** them is subtracted here (`oversold_elsewhere`):

```
 this buy            filled 10   (+10)
 its target          sold   10   booked to a position that held 4
 oversold there       10 - 4     ( -6)
 ─────────────────────────────
 remaining              4
```

Then it takes the smaller of that and **Alpaca's count for the ticker**. Example from `test_two_strategies_in_one_ticker_each_sell_their_own_shares`:

| | Database says | Its orders say | Alpaca tally before | Sells | Tally after |
|---|---|---|---|---|---|
| Strategy B (its stop sold 30, not booked yet) | 50 | 20 | 70 | **20** | 50 |
| Strategy A | 50 | 50 | 50 | **50** | 0 |

If B had used the database's 50, it would have sold 20 of A's shares. The tally (Alpaca's count, lowered after every sell) is only the last safety net against a short. The bot lowers it itself because Alpaca's count only drops once a sell fills, so two sells in one cycle would otherwise both see the full count.

---

## 3b. Once per cycle: `run_exits`

```
 run_exits(conn, broker, calendar, now, watch, book)
   │
   ├─ market not open (is_market_open)? → "market_closed", nothing happens
   │
   ├─ find what has to close now, in this order:
   │     a. day positions opened on an EARLIER trading day   (leftovers: critical alert once, close now)
   │     b. day positions, once now ≥ close − END_OF_DAY_CLOSE_MINUTES
   │     c. positions whose close already started (a saved start, a bot sell row, or the watch has it)
   │
   ├─ at the close time: cancel day buys still waiting (a halted ticker's buy could fill after the sweep)
   │
   └─ close_position(..., book=book) for each, sharing the tally: the cycle's one ShareBook, which reads
      Alpaca's counts ONCE (the first close that needs them; the snapshot's if Alpaca can't answer)
         ├─ ticker spent this cycle, or no count? → "spent" / "broker_unavailable", nothing touched
         └─ still not done 3 minutes after the close started? → one critical alert
```

### When does the end-of-day close start?

`END_OF_DAY_CLOSE_MINUTES = {"day": 10}` counts back from **that day's** close, from the calendar:

| Day | Close (New York) | Sweep starts |
|---|---|---|
| Normal day | 16:00 | **15:50** |
| Half day (e.g. Black Friday) | 13:00 | **12:50** |

Swing positions have no entry, so they're never closed by the sweep. `manual` / `unknown` positions are always swing.

The sweep is safe to run every minute: from 15:50 to 16:00 that's ~10 tries. A config test keeps the close time inside the last buy margin (10 < 30), so no buy can land after the sweep.

### What the sweep never touches

- Swing positions (including `manual` and `unknown`).
- Shares Alpaca holds that the database doesn't know about: that's reconciliation's mismatch alert (`docs/guides/reconciliation.md`).
- Manual buys you placed in the Alpaca app (the manual strategy is swing).

### Strategy state doesn't matter

`off`, the daily halt, the drawdown limit and the kill switch only block **buys**. A day position of a strategy you just switched off still closes at 15:50.

---

## 3c. The watch: `ExitWatch`

The engine keeps one `ExitWatch` while it runs. It holds:

| What | Example | Used for |
|---|---|---|
| `closing` | `{42: Closing("signal", 17:00, signal_id=7)}` | everything about one running close: the reason (and, for a signal sell, the signal) to retry with, the 3-minute clock, and the fields below |
| alerts sent | `("leftover", 42)`, `("stuck", 42, 17:00)`, `("short", "AAPL")`, `("bug", 42)` | each alert goes out once |

It also holds `failing_closes`: positions whose close hit a bug or a database error, so each is alerted once and recovered once (forgotten without an alert with the position). A newer signal replaces a running close's `signal_id` and its handoff time (`handed_at`); its reason and stuck-close clock stay. `touched` records that the close started cancelling its orders (`close_position` sets it with `touch` just before the cancels), so that handoff is never dropped; `cancels_unsaved` is set at the same moment and cleared (`cancels_saved`) once every cancel is final and saved, and `unsaved_cancels` lists the positions where it's still set, which hold buys back. `start_saved` and `saved_signal_id` say whether the close's start is saved, and with which signal; `missing` counts, per order, since when Alpaca has had no record of it. `forget` drops all of it with the position.

The watch itself is lost on a restart, but a close that started cancelling isn't: the first sweep puts each saved start back (`ExitWatch.restore`), with its reason, its signal and its 3-minute clock. So a close that was already stuck before the restart is alerted again right away. A close whose start couldn't be saved is still found by its sell row, if it has one (`get_closing_positions`' `last_exit_reason` and `last_signal_id`); its clock starts over.

`unsaved_starts` is a `ChangeLog` of the positions whose start couldn't be saved, so that's alerted once and recovered once (forgotten without an alert with the position).

**When one close fails in the sweep:** a database error that isn't a lost connection, or a bug, is rolled back and the other positions still close. If it failed while its sell may be out (after `close_position` marked the ticker `sending`), the ticker stays spent for the rest of the cycle: its other positions are left alone, stop and target included (result `spent`), and retried next cycle from a fresh count. A failure before anything was sent spends nothing, so one bad position never holds the others in its ticker. A bug (status `error`) or a database error (status `database_down`) is alerted once per position ("Couldn't sell AAPL (momentum). The bot retries every minute; other positions still close."; the log says which of the two and why) until that position's close goes through to Alpaca ("Selling AAPL (momentum) works again."; a close that only waits, like `spent` or `broker_unavailable`, doesn't end it), and closed without an alert when the position is gone. Every result, failures included, gets the 3-minute stuck check. Only a lost connection stops the sweep; the report says so (`lost_connection`), so the cycle counts it once. The position is retried next cycle.

**A handoff from an earlier session:** a signal sell found only in the watch, handed over before today's open (`handed_at`), whose close never started cancelling (`touched` is False) and whose own buy's exit legs are all still working, is dropped with one health alert instead of sold on yesterday's signal. Anything else keeps retrying: a touched close, a leg that's cancelled or not working, a close started for another reason, or one with a saved start or a sell row. A bug while checking keeps it closing.

---

## 4. Settings

All in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `END_OF_DAY_CLOSE_MINUTES` | `{"day": 10}` | How long before the close the sweep closes each holding type; a holding type not listed is never closed by the sweep |
| `CANCEL_WAIT_SECONDS` | `10` | How long `close_position` waits for cancels to become final |
| `CLOSING_ALERT_MINUTES` | `3` | How long a close may run before its one critical alert, and how long in a row Alpaca must not find an order before the close gives up on it |
| `LAST_BUY_MINUTES_BEFORE_CLOSE` | `{"day": 30}` | The last buy time; a config test keeps it before the end-of-day close |

---

## 5. What it saves

Exits have no table of their own. A close saves:

- **Its start** on the position's row (`closing_started_at`, `closing_reason`, `closing_signal_id`), committed before the first cancel (section 3a, step 2).
- **Alpaca's final answer for each leg it cancelled**, committed before the sell (section 3a, step 2).
- **One sell order** through `place_order`, with its `exit_reason` (`signal`, `end_of_day`, ...), its `position_id` and, for a signal sell, its `signal_id` (`docs/guides/execution.md`).
- **One `trades.log` line** with every count it compared.

The fill stream books the sell's fill and closes the position (`docs/guides/fill_stream.md`).

---

## 6. When things go wrong

| Problem | What happens | Alert |
|---|---|---|
| Database down at the close | Nothing sold (the bot can't tell day positions from your shares); retries every minute | Critical, once a day, only during the close window |
| Alpaca down | Nothing sold (never sell blind); retries every minute | Critical if still not closed 3 min after the close started |
| Sell rejected (e.g. halted) | Retried every minute **without waiting for a new signal**, also the next day; the position is found again by its rejected sell row | `place_order`'s rejection alert, then the 3-minute alert |
| A close hits a bug or a database error | Rolled back; the other positions still close; retried every minute | Critical once per position, one recovery once its close goes through to Alpaca (`sent`, `nothing_to_sell`, `rejected`, `unknown`; not while it only waits) |
| The bot restarts halfway through a close | The first sweep finds the saved start and finishes the close; buys stay blocked until its cancels are saved | The 3-minute alert, if it has been running that long |
| A close's start can't be saved | The close goes on; a restart before the sell row is saved would forget it. A lost connection or a lock timeout stops the close before anything is cancelled instead | Critical once per position, one more when it no longer matters |
| A row the close needs is held by another connection | Stopped before anything is cancelled (lock timeout after `DB_LOCK_WAIT_SECONDS`); the other positions still close; retried every minute | As a close's database error |
| Alpaca has no record of an order the close waits for | After 3 minutes in a row it's saved as `not_sent` and the shares are sold | Critical once per order, one more if Alpaca has it after all |
| A buy fill arrives after the close finished | The position opens again (`docs/guides/fill_stream.md` section 3g). If its close had a saved start, that start moves to now and the next sweep sells the shares | Critical once, from the fill; it says whether the bot sells them |
| A signal sell handed over yesterday that the bot never touched (no cancel started, every exit leg still working) | Dropped at today's open: its stop and target still work; the strategy sells it if it signals again. Touched, or a leg not working: retried | Health, once, only when dropped |
| Sell accepted but not filling | No second sell (step 1); waits | 3-minute alert |
| Alpaca shows a short | Nothing sold | Critical, once per ticker |
| Still open at 16:00 | The next open's first sweep closes it as a leftover | Critical at the open |

**The 3-minute rule:** `ExitWatch` starts a clock when a close starts (15:50 for the end of day). At 15:53 the alert fires once, which still leaves ~7 tries before the close.

**Why not put a stop back after a failed sell?** A live stop plus a live sell can sell the same shares twice: the cancel race again, and a short is worse than an unprotected minute.

---

## 7. Known limits

- **`positions.max_gain` / `max_loss` aren't filled in yet.**
- **Selling everything on a kill switch** isn't a rule: the kill switch only stops buys.
- **Swing exits are only signal, stop or target**: the sweep never closes a swing position.

---

## 8. Checking it

- `tests/unit/test_exits.py`: share math, close times, the watch, the settings rules, database down.
- `tests/integration/test_exit_close.py`: every race (leg fills during cancel, partial fill, slow cancel, two strategies in one ticker, short, Alpaca down, rejected sell).
- `tests/integration/test_exit_sweep.py`: when the sweep runs, half days, swing and `off` strategies, leftovers, waiting buys, retries, the 3-minute alert.
- `tests/integration/test_exit_storage.py`: the queries.

**Paper check:** `python scripts/tools/paper_close_check.py` (market open, about 2 minutes, one command). Part 1 buys 1 SPY, cancels only the target to see whether Alpaca also cancels the stop, then closes with `close_position`. Part 2 buys again and runs `run_exits` with a calendar whose close is 10 minutes away. It times every cancel against `CANCEL_WAIT_SECONDS` and leaves the account flat. `--dry-run` checks the setup without orders.
