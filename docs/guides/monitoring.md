# How Noctis Watches Its Own Health

A guide to the `monitoring` package: what one heartbeat reads about the machine, Alpaca and the database, how both processes save a heartbeat every minute and what gets alerted from it, the nightly archive, why a process restarted, and the laptop watchdog that notices when a heartbeat stops; the hourly digests, the daily summaries and strategy mode changes. Examples come from `tests/unit/test_monitoring_readers.py`, `tests/integration/test_app_heartbeat.py`, `tests/unit/test_watchdog.py`, `tests/integration/test_app_digests.py` and `tests/integration/test_app_summaries.py`.

**Words used here:**

- **Heartbeat:** one row a process saves about once a minute to say "I'm alive", with a few readings about the machine, Alpaca and the database.
- **Rate limit:** how many Alpaca calls are allowed per minute; "remaining" is how many are left this minute.
- **Rollup:** summing many raw rows into one row per hour, so the raw rows can be deleted.
- **Digest:** one Discord message that counts what happened in a window (an hour), instead of one message per event.
- **Watchdog:** a separate short program that checks the heartbeats from outside, because a process that crashed can't report it.

**Files:**

| File | Job |
|---|---|
| `monitoring/__init__.py` | The front door: `start`, `HealthReader`, `HealthReading`, `start_cycle`, `CycleStart`, `CycleReport`, `beat`, `rollup`, `restart_reason`, `read_restart_reason`, `RestartReason`, `last_heartbeats`; `send_digests`, `digests_sent`, `send_summaries`, `summaries_sent`, `record_modes`, `saved_modes`, `asset_of` and the pure pieces they're built from. The rest of the bot imports only from here. |
| `monitoring/cycle.py` | `CycleReport` (what one trading cycle did) and `start_cycle(clients)` → `.finish(...)`, which measures it. |
| `monitoring/readers.py` | `start(process)` builds a `HealthReader`; `reader.read(conn, clients)` returns one `HealthReading`. |
| `monitoring/heartbeat.py` | `beat(...)` saves one heartbeat row; `rollup(...)` archives hours that ended over an hour ago and deletes old raw rows. |
| `monitoring/restarts.py` | `restart_reason(...)` / `read_restart_reason(...)`: why a process is starting. |
| `monitoring/digests.py` | The hourly digests (section 3i): `digest_window`, `digest_messages`, `send_digests`. |
| `monitoring/summaries.py` | The daily summaries (section 3j): `summary_due`, `summary_messages`, `send_summaries`. |
| `monitoring/modes.py` | Strategy mode changes (section 3k): `mode_changes`, `record_modes`. |
| `app/jobs.py` | The bot's `HEARTBEAT` job (every tick) and `ROLLUP` job (nightly), and the failed-save and database-full alerts. |
| `app/stream_upkeep.py` | `StreamUpkeep`: the fill stream's heartbeat, resends and daily report, run after each catch-up. |
| `app/startup.py` | Saves the restart reason and sends the startup line; `report_crash` saves a `bot_crashed` row. |
| `watchdog.py` | The watchdog, on the laptop and on the VM (section 3h). |
| `alpaca_client.py` | `api_usage(client)`: each client's Alpaca calls (from its rate limiter, `docs/guides/execution.md`). |
| `storage/health.py` | `database_size`, `insert_health_status`, `last_heartbeats`, `rollup_hours`, `delete_rolled_up`. |
| `storage/events.py` | `last_lifecycle_events`: a process's newest start, stop and crash rows; `last_digests` and `last_modes` for sections 3i-3k. |
| `storage/digests.py` | What the digests and summaries read: `fill_counts`, `signal_counts`, `open_position_counts`, `day_results`, `day_events`, `rate_limit_low`, `data_health_counts`, `shadow_results`. |
| `config/constants.py` | `HEALTH_DISK_PATH`, `PROCESSES`, and the settings in section 4. |
| `sql/migrations/012_monitoring.sql` | `health_status` readings made nullable + `process`; the new `health_status_hourly`. |

---

## 1. The big picture

```
 both processes, every minute                       the bot, on its ticks
 ┌───────────────────────────────────┐              ┌─────────────────────────────────────────┐
 │ read the health → save a heartbeat│              │ digests (each window), summaries (after │
 │ row in health_status              │              │ the close), strategy mode changes        │
 └─────────────────┬─────────────────┘              └─────────────────────────────────────────┘
                   │
                   ├──► nightly: roll finished hours into health_status_hourly, delete old raw rows
                   └──► every 5 minutes (laptop): the watchdog alerts a heartbeat that stopped

 at every start: why the process restarted (a restart_reason row) and one startup line
```

Monitoring only watches: it never places, cancels or blocks an order. Its own failures are logged and alerted, and the trading goes on.

---

## 2. The front door

Other code imports only from `monitoring`:

| Name | What it does | Called by |
|---|---|---|
| `start(process)` → `HealthReader` | Builds the reader once at startup; `reader.read(conn, clients)` returns one `HealthReading` (section 3a) | `app/startup.py` |
| `EmptyReader` | A reader with no readings, for when `start` failed | `app/startup.py`, `app/state.py` |
| `start_cycle(clients)` → `CycleStart.finish(...)` → `CycleReport` | Times one trading cycle (section 3b) | `engine/cycle.py` |
| `beat(...)` | Saves one heartbeat row (section 3c) | the `HEARTBEAT` job, `StreamUpkeep` |
| `rollup(conn, now, raw_days)` | The nightly archive (section 3e) | the `ROLLUP` job |
| `restart_reason(...)`, `read_restart_reason(...)`, `RestartReason` | Why a process is starting (section 3f) | `app/startup.py` |
| `send_digests`, `digests_sent`, `digest_window`, `asset_of`, `DIGEST_KINDS` | The digests (section 3i) | the `digests` job |
| `send_summaries`, `summaries_sent`, `summary_due`, `SUMMARY_KINDS` | The daily summaries (section 3j) | the `summaries` job |
| `record_modes`, `saved_modes` | Strategy mode changes (section 3k) | the `modes` job |
| `last_heartbeats` | Each process's newest heartbeat | `watchdog.py` |

The pure pieces these are built from (`digest_messages`, `summary_messages`, `mode_changes`, ...) are exported too, for tests.

---

## 3a. One heartbeat's reading

```
reader = monitoring.start("bot")            ← once at startup (primes the CPU reading)
reading = reader.read(conn, clients)         ← every minute, inside monitoring.beat

HealthReading(process="bot",
              cpu_pct=12.35, memory_pct=40.0, disk_pct=55.5,      ← psutil
              api_calls=43, rate_limit_remaining=150,              ← every Alpaca client's rate limiter
              db_used_mb=310, db_max_mb=None)                      ← the database itself
```

| Value | Where it comes from | Column |
|---|---|---|
| `cpu_pct`, `memory_pct`, `disk_pct` | `psutil` (a library that reads the computer's own CPU, memory and disk use) | `DECIMAL(5,2)`, nullable |
| `api_calls` | the **sum** of every client's calls in the last `WINDOW_SECONDS` (60) | `INT NOT NULL` (0 when idle) |
| `rate_limit_remaining` | the **lowest** "calls left" Alpaca sent any client; `None` before any call, and again once that count is more than one window old (Alpaca resets it each minute, so an hour-old count means nothing) | `INT`, nullable |
| `db_used_mb` | the data files' used space (not the log, like Azure's limit) | `INT`, nullable |
| `db_max_mb` | the server's limit; **`None` on SQL Express** (it reports none) or when unlimited | `INT`, nullable |
| `process` | `"bot"` or `"fill_stream"`: each process writes its own rows | `NVARCHAR(20) NOT NULL` |

**Why prime the CPU?** `psutil.cpu_percent()` measures CPU use *since the last time it was called*. The very first call has no "last time" and always returns `0.0`, so `start` makes that throwaway call.

**Why the lowest remaining?** The trading and data APIs have separate limits. The one closest to running out is the one to watch.

---

## 3b. One trading cycle's report

The engine times each cycle; the heartbeat saves that report in the cycle columns of `health_status` (`cycle_seconds`, `tickers_checked`, `tickers_bad`, `errors`; NULL when no cycle ran).

```
cycle = monitoring.start_cycle(clients)      ← first thing in run_cycle
...                                          ← the cycle's work
report = cycle.finish(tickers_checked=20, tickers_bad=2, errors=1)

CycleReport(seconds=4.57, tickers_checked=20, tickers_bad=2, errors=1, api_calls=10)
```

- **`seconds`** comes from `time.monotonic` (a clock that only moves forward, unlike the wall clock, which can jump at a time change), rounded to 2 decimals like `cycle_seconds DECIMAL(7,2)`.
- **`api_calls`** = each client's `total_calls` after the cycle minus before it. It isn't saved (the row's `api_calls` is the last minute's calls, filled between cycles too); the heartbeat logs it in `health.log` with the cycle's length: `Cycle took 4.21s: 10 tickers (1 bad), 2 errors, 7 Alpaca calls`.
- **Values that can't be right are refused** (`ValueError`): a negative count, more bad tickers than checked, or a length too big for the column (over 99999.99 s). Each of those would be a bug in the engine.

---

## 3c. The heartbeat, every minute

Both processes save one `health_status` row about once a minute, **24/7** (outside market hours too, so a crash at 8 pm shows up as a gap with a clear "down since").

| Process | When | Cycle columns |
|---|---|---|
| bot | the `HEARTBEAT` job, last in every tick (so `CYCLE_SECONDS` sets the row rate) | the cycle that ran since the last saved heartbeat; NULL when none did (market closed, or the cycle failed). A report is kept until a heartbeat saves it, and never saved twice |
| fill stream | `StreamUpkeep`, after each catch-up (`CATCH_UP_SECONDS`) | always NULL (it runs no cycles); `errors` 0 |

```
tick 10:00 → ... cycle ... → HEARTBEAT: read the health → save the row (recorded_at = the tick's time) → commit
```

- **`recorded_at` comes from the process's clock** (the tick's time), never the column's `SYSUTCDATETIME()` default, so tests never depend on the real clock.
- **Its queries wait at most `HEALTH_QUERY_SECONDS`** (10): a lock on `health_status` (say an open SSMS transaction) can't hold up the tick (and with it the exits) or the fill stream's catch-up.
- **A reader that couldn't start** (`monitoring.start` raised) is replaced by an `EmptyReader`: the heartbeat is still saved, every reading empty, so the watchdog still sees the process running. Startup logs and alerts it once to `health`: `The bot health reader couldn't start (ValueError: no disk); heartbeats are saved without readings until it restarts.`
- **A heartbeat that can't be saved** (database down, a bug) is alerted once to `critical` ("Couldn't save the heartbeat…" for the bot through the job machinery; "The fill stream couldn't save its heartbeat…" for the fill stream) and once when it's saved again. The process keeps running.
- **Cost:** about 2,880 small inserts a day for both processes, ~5 MB of raw rows at 14 days. On a fixed-price Azure SQL tier (Basic, S0) this costs nothing extra; on serverless it would stop the database from ever pausing (noted for the budgeting session).

---

## 3d. Alerts from the heartbeat

**Failing saves.** The engine keeps the names of the bot's own saves that are failing in `cycle_state.failed_writes` (`signals`, `signal_features`, `risk_decisions`, `order_reviews`, `orders`, `order_answers`; `docs/guides/engine.md` section 6). While any is in it, buys are blocked; sells and exits still run. Right after each cycle (even one that raised), the cycle job compares that set with what it already alerted (`BotState.write_watch`), so the alert doesn't depend on the heartbeat saving:

| Change | Message (`critical`) |
|---|---|
| a name starts failing | `Buys blocked: \`orders\` saves are failing; exits still run.` |
| `order_answers` starts failing | `` Buys blocked: the saved orders may not match Alpaca (`order_answers`); exits still run. The bot copies them from Alpaca every cycle, and buys stay blocked until they match, or until the position closes when Alpaca has no stop or target for it. A restart doesn't lift this: the orders and any close in progress are read from the database. `` |
| `order_answers` starts failing while a close's start couldn't be saved | the same, ending in: `` Check Alpaca before restarting: the start of a close couldn't be saved, so a restart forgets that close. `` |
| `order_answers` ends | `` No saved order is in doubt any more (`order_answers`); they no longer block buys. `` |
| that name works again | `` `orders` saves work again; they no longer block buys. `` |

Each name has its own alert, so `signals` recovering doesn't close an `orders` outage. With no sell to save an order row, `orders` is cleared by the cycle's orders probe (its last step; `docs/guides/engine.md` section 6): when its rolled-back insert works, the comparison right after the cycle sends the "works again" alert above. `order_answers` (Alpaca's answer couldn't be saved after an order was sent or a close's legs were cancelled) is never cleared by the probe or another order's save: each cycle reads from the database, after settling, whether the orders match. A restart doesn't clear it: a close in progress is saved before its first cancel. If that start couldn't be saved, its own alert says to check Alpaca before restarting. A probe that keeps failing sends nothing more; it's logged to `db.log` once. If `orders` fails again after the probe cleared it and before a real order saved in full, the failure is likely tied to that order's data: the probe stops, with one critical alert, and buys stay blocked until a real order saves in full or a restart (with no open positions, only a restart) (`docs/guides/engine.md` section 6). The comparison runs before the heartbeat save, so it's alerted even when the database is the problem. A name is never cleared in the cycle it failed (`engine.saving.FailedWrites`), so every failure reaches this comparison; a failure while the name is already failing keeps it failing without a second alert. After a restart the set starts empty: a save that is still failing is alerted again the first time it fails (`order_answers` in the first cycle).

**Database filling up.** From each heartbeat's `db_used_mb` / `db_max_mb`:

| Change | Message (`health`) |
|---|---|
| at or above `DB_FULL_ALERT_PCT` (80) | `Database 83% full (1700 of 2048 MB); the alert is at 80%.` |
| back below `DB_FULL_CLEAR_PCT` (75) | `Database back under 75% full (1500 of 2048 MB).` |

The gap between the two levels keeps a size hovering around 80% from flipping the alert every minute. When the limit can't be read (always on the laptop's SQL Express), nothing is alerted and an open alert stays open: missing information never closes it.

---

## 3e. The nightly archive

Once a day, on the first tick from `HEALTH_ROLLUP_TIME` (02:00 New York time; if the bot starts later, on its first tick), the `ROLLUP` job runs `monitoring.rollup(conn, now, HEALTH_RAW_DAYS)` and commits both steps together:

1. **Roll up** every UTC hour that ended **over an hour ago** and isn't in `health_status_hourly` yet, **of any age** (a night the bot was off is caught up the next night). The hour now is in and the one before are never touched: a heartbeat is stamped before it's saved, so one saved a little late (the fill stream's, while the bot archives) still lands in an hour that isn't archived yet, instead of being left out and later deleted.
2. **Delete** raw rows older than `HEALTH_RAW_DAYS` (14), **but only for hours already archived**, so nothing is deleted before it's rolled up.

`health.log`: `Health archive: 24 hourly row(s) added, 1440 raw row(s) deleted`. Running it twice adds nothing (each process and hour is saved once), so a restart that reruns it is safe.

---

## 3f. Why a process restarted

At startup, before its `bot_started` row, each process reads its own newest `bot_started`, `bot_stopped` and `bot_crashed` rows (`storage/events.last_lifecycle_events`, by the `process` column, migration 017) and its last heartbeat. The commit comes from the `git_commit` column, never from the text. The first rule that fits:

| Rule | `kind` | Example |
|---|---|---|
| no earlier start | `first_start` | `first start` |
| either commit can't be read | `unknown` | `unknown: commit unreadable (last start unreadable, now 1a2b3c4d5e6f)` |
| the commit changed | `deploy` | `deploy (aaaaaaaaaaaa → bbbbbbbbbbbb)` |
| a clean stop came after the last start | `clean_stop` | `clean stop (SIGINT)` |
| a crash came after the last start | `crash` | `crash: RuntimeError: boom` |
| nothing came after the last start | `unknown` | `unknown: no stop record (killed, power loss or sleep), last heartbeat Wed Nov 25 10:31 ET` |

- **Order is by row id**, not time, so the rule never depends on a clock.
- **It never raises:** the rows can't be read (database down) or a row is malformed → `unknown`, logged.
- **Saved** as a `restart_reason` row (process `bot`, `deploy (aaaaaaaaaaaa → bbbbbbbbbbbb)`) in the same commit as `bot_started`.
- **What the rows hold:** `bot_started` keeps the full commit in `git_commit` (NULL when git couldn't say, so the next start says `unknown`); `bot_stopped` keeps what asked for the stop (`SIGINT`); `bot_crashed` the error (`RuntimeError: boom`). The reason shows those details as they are.
- **After migration 017**, the first start of each process says `first start`: rows from before 017 have no process.
- **`bot_crashed`** is written by `report_crash` (an error escaped the process's `main`): the critical alert goes first, then the row (best effort, through `app.record_event`; secrets masked first, then cut to 500 characters, so no part of a secret is kept). Nothing is saved before the environment was entered (`app.environment.entered()`): the identity checks hadn't approved that database yet.
- **The fill stream** saves `bot_crashed` (`the trade-updates listener stopped`) before it exits because its listener stopped, and `bot_stopped` (`SIGINT`) on Ctrl+C or a stop signal: it checks its stop flag every second, like the bot.
- A deploy doesn't say how the old run ended (its crash was already alerted when it happened).

---

## 3g. The startup line

One routine message per start:

```
Noctis bot started: PAPER · dev · data plan delayed · commit 1a2b3c4d5e6f · restart: deploy (aaaaaaaaaaaa → 1a2b3c4d5e6f).
```

A **crash** or **unknown** restart also goes to `health` (worth a look today): `Noctis bot restart: crash: RuntimeError: boom.` A deploy, clean stop or first start stays in routine.

---

## 3h. The watchdog

A process can't report its own crash, so a separate short program checks the heartbeats from outside. On the laptop, Windows **Task Scheduler** (the Windows version of cron) starts it every 5 minutes on weekdays; each run takes about a second and exits. On the VM, a systemd timer does the same (`deploy/systemd/noctis-watchdog.timer`, set up in `docs/guides/vm.md` section 9), and an Azure alert from outside covers the VM itself being down.

```
python src/watchdog.py --env dev
  outside the window (weekdays WATCHDOG_START-WATCHDOG_END New York time)? → exit, touching nothing
  identity checks (exit 78 on a refusal, like the other processes)
  Discord set up without a failed-message file or its own routing alert
  for bot and fill_stream: newest heartbeat older than WATCHDOG_STALE_MINUTES? → critical, once
```

| Situation | Message (`critical`, once; then once when it clears) |
|---|---|
| a heartbeat is old | `Noctis bot heartbeat is stale: last one at 10:20 ET, more than 5 minutes ago. Is it stopped or stuck?` |
| no heartbeat at all | `Noctis fill_stream heartbeat is stale: none saved yet. Is it stopped or stuck?` |
| it's fresh again | `Noctis bot heartbeat is fresh again: last one at 10:44 ET.` |
| the database can't be read | `The watchdog can't read the database (...); it can't tell whether Noctis is running.` (process alerts stay as they are meanwhile) |
| its own settings, its log folder (`NOCTIS_LOG_DIR`) or Discord routes are bad | `The watchdog's settings have problems; it runs with safe values:` + the list (also saved as `settings_problem` rows under process `watchdog` when first alerted) |
| it ran again after a crash | `The watchdog runs again.` |

**Why the window doesn't need the market calendar:** the heartbeat runs 24/7, so on a holiday the bot still beats and nothing is stale.

**Its memory between runs:** each run is a new process, so what it alerted is kept in `logs/watchdog.log`, one JSON line per change (`{"day": "2026-11-25", "key": "bot", "state": "open", "at": "..."}`). A change is written **only after its alert was posted**, so an alert Discord refused is sent again at the next check. Only today's lines count, so a process still down the next morning is alerted again. A line that can't be read is skipped and logged; bytes that aren't text are read around. A file that can't be read or written is logged and the checks still run (alerts still open are then sent again next run).

**If the watchdog itself crashes,** `report_crash` alerts critical and saves a `watchdog crashed` row **once a day** (the crash is kept open in `watchdog.log`); later crashes that day are only logged. The first check that runs again closes it with `The watchdog runs again.`

### Setting it up in Task Scheduler (owner, once)

1. Open **Task Scheduler** → **Create Task…** (not "Create Basic Task").
2. **General:** name `Noctis watchdog (dev)`; **Run only when user is logged on** (the secrets are in your Windows Credential Manager, which only your user can read).
3. **Triggers → New:** **Weekly**, tick Monday to Friday, start `00:00`; under Advanced, **Repeat task every: 5 minutes**, **for a duration of: 1 day**; Enabled.
4. **Actions → New:** Start a program.
   - Program: `<repo>\venv\Scripts\pythonw.exe` (`pythonw` runs without a console window flashing up every 5 minutes)
   - Arguments: `src\watchdog.py --env dev`
   - Start in: `<repo>` (the folder with `src\`)
5. **Conditions:** leave **Wake the computer to run this task** unticked (if the laptop sleeps, the bot isn't running either).
6. **Settings:** **If the task is already running: Do not start a new instance**; **Stop the task if it runs longer than: 5 minutes**.

**Check it:** right-click → **Run** inside the window; **Last Run Result** should be `0x0` (`0x4E` = 78, an identity refusal: check `--env`). Then stop the bot during the window: a stale alert should arrive within about 10 minutes (5 minutes stale + up to 5 minutes until the next check), and a "fresh again" one after you start it.

---

## 3i. Hourly digests

Instead of one Discord message per trade, each asset's `trades` and `shadowing` channels get one message per window. The `digests` job runs every tick with a calendar, once the strategies have loaded (their `ASSET_CLASS` routes the messages through `feed`).

**Windows** end on New York times a whole number of `DIGEST_MINUTES` after midnight: on the hour for 60. They are clipped to the session, so the first one covers 09:30-10:00 and the last one ends at the close (13:00 on a half day). Nothing goes out on weekends or holidays.

```
Trades 10:00-11:00 ET
manual: 0 buys, 1 sell, 0 open
momentum: 3 buys, 2 sells, 1 open
Not taken: momentum: 2 cooldown, 1 max_positions

Shadow signals 10:00-11:00 ET
momentum: 14 buys, 9 sells
```

| Digest | Counts | Read from |
|---|---|---|
| trades | each strategy's fills by side (by fill time; a corrected fill counts once), its positions open now, and the signals risk or the pre-order review turned down, by first skip reason | `v_trades_current`, `v_open_positions`, `signals` |
| shadowing | each strategy's shadow signals (first skip reason `shadow`), by side | `signals` |

**Nothing sent twice.** When a window has something to report, a `digest_sent` row (`"trades 2026-11-25 10:00-11:00 ET: day"`) is saved and committed **first**, then one message per asset is sent. A failed save sends nothing and the next tick tries again; a failed post is resent by `notifications`. At startup the bot reads each kind's last row and starts after it, so hours missed earlier today go out as one window (`10:00-13:00`); a window from an earlier day is never caught up. A quiet window sends nothing and saves no row. A last row that can't be read is logged, and that kind starts again at the open. A failed run (digests, summaries or mode changes) forgets what it remembered, so the next one reads `bot_events` again.

**One failure stops nothing else.** Each kind runs on its own: a bug in the trades digest still sends the shadowing digest, and the first error is raised afterwards so the job alerts once (on health). A kind already saved isn't sent again when the next one fails. Each asset's message is sent on its own too. After a start, the job connects only when a window is due, and its queries wait at most `HEALTH_QUERY_SECONDS`, so a slow query can't hold up the next cycle.

Manual trades and option fills still post right away (the fill stream) and are counted again in the digest.

---

## 3j. Daily summaries

After the close, each asset's `summary_trades` and `summary_shadow` channels get one message a day. Each waits for its job: the trades summary for today's end-of-day audit (so the day's late fills are in), the shadow summary for today's labeler run. One still waiting at `SUMMARY_LATEST_TIME` (18:00) goes out anyway, ending with "Audit not finished; numbers may change." (or "Labeler not finished").

```
Daily summary 2026-11-25
momentum: 2 buys, 2 sells; 2 closed, 1 won; P/L 8.50
Rate limit: least 150 calls left, most 45 calls a minute
Data checks: 1 bad, 2 warn
Events:
- job_failed: digests: ...
- kill_switch: ...

Shadow summary 2026-11-25
scout: 6 buys: 2 won, 2 lost, 1 waiting, 1 off the list; exits: 1 take profit, 1 stop loss, 1 end of day
```

- **Per strategy:** fills by side (`v_trades_current`); positions closed, how many won and the P/L (`v_strategy_daily_pnl`, so no P/L is worked out in Python; "P/L unknown" when a closed position has none).
- **The bot:** the lowest `rate_limit_remaining` and highest `api_calls` of the bot's heartbeats; data checks by status (`data_health` saves only `warn` and `bad` unless set to save all); the day's `bot_events` of `SUMMARY_EVENTS` (restart reasons, failed jobs, kill switch, drawdown limit, daily halts, mode changes).
- **Shadow:** each strategy's shadow buys of the day and their labels: won (`label_pnl` > 0), lost (0 or less, as in `v_signal_labels`), waiting, off the labeler's list (`label_status`), and how each simulated trade ended (`label_exit`, migration 018; NULL on labels from `LABEL_VERSION` 1.0.0).
- **Which assets:** every asset with something today, plus every loaded strategy's asset (by its default holding type), so a quiet day still says "No trades today."

Same safety as the digests: a `digest_sent` row (`"summary_trades 2026-11-25: day"`) is committed before the messages go out, and a summary already sent today isn't sent again after a restart. Each kind reads only its own facts and runs on its own, so a bug in the trades summary still sends the shadow one. With no strategy loaded and nothing to say, nothing is saved or sent. The job connects only after the close while a summary may be due; its queries wait at most `HEALTH_QUERY_SECONDS`.

---

## 3k. Strategy mode changes

The owner switches a strategy between `off`, `shadow` and `live` in the `strategies` table, and the bot follows it the next cycle without a restart. The `modes` job (every tick, after the trading jobs) compares each strategy's mode with its last saved one. A change saves a `mode_changed` row ("momentum: shadow -> live", with `strategy_id`) and sends one routine message ("Strategy momentum switched from shadow to live."). The first time a strategy is seen, a starting row ("scout: none -> shadow") is saved without a message. At startup the last rows are read back, so a change made while the bot was down is reported once it starts. A last row that can't be read is logged and counts as `unknown`: the next mode is saved and said as "switched from unknown to live" rather than saved quietly. Its queries wait at most `HEALTH_QUERY_SECONDS`.

---

## 4. Settings

| Setting | Default | Meaning | If it's bad |
|---|---|---|---|
| `HEALTH_DISK_PATH` | the bot's drive root | the disk `disk_pct` reads | (not checked) |
| `HEALTH_ROLLUP_TIME` | `"02:00"` | New York time of the nightly archive | default, `settings_problem` + alert |
| `HEALTH_RAW_DAYS` | `14` | days raw heartbeats are kept (at least 1) | default, `settings_problem` + alert |
| `DB_FULL_ALERT_PCT` | `80` | database-full alert, above 0 and at most 100 | default, `settings_problem` + alert |
| `DB_FULL_CLEAR_PCT` | `75` | the database-full alert clears below this, above 0 and below `DB_FULL_ALERT_PCT` | default (both levels when it isn't below the alert), `settings_problem` + alert |
| `HEALTH_QUERY_SECONDS` | `10` | how long a heartbeat, digest, summary or mode-check query may wait (at least 1) | default, `settings_problem` + alert |
| `ORDERS_PROBE_SECONDS` | `5` | how long the orders probe's login and its query may each wait (1 to 15; `docs/guides/engine.md` section 6) | default, `settings_problem` + alert |
| `DIGEST_MINUTES` | `60` | length of a digest window, at least 5 and splitting a day evenly (15, 30, 60, 120, ...) | default, `settings_problem` + alert |
| `SUMMARY_LATEST_TIME` | `"18:00"` | New York time a summary goes out even if its job hasn't finished | default, `settings_problem` + alert |
| `WATCHDOG_START`, `WATCHDOG_END` | `"09:00"`, `"16:30"` | the watchdog's weekday window, New York time (start before end) | defaults, alerted once by the watchdog |
| `WATCHDOG_STALE_MINUTES` | `5` | how old a heartbeat may get (at least 1) | default, alerted once by the watchdog |
| `DB_LOCK_WAIT_SECONDS` | `30` | how long the watchdog's heartbeat read may wait on a lock (1 to 3600; shared with the bot, `docs/guides/app.md` section 3a); a longer wait is its "can't read the database" alert | default, alerted once by the watchdog |

The 5-minute check interval lives only in Task Scheduler (the code never reads it).

---

## 5. What it saves

- **`health_status`**: one row per process per minute. Readings are nullable so a failed reading is saved as empty instead of losing the row; `api_calls` and `errors` stay required. Index on `(process, recorded_at)` for the rollup and the watchdog. Deleting is allowed (it isn't append-only).
- **`health_status_hourly`**: the long-term archive. Per process and UTC hour: `beats` (heartbeats that hour), `cycles` (how many had a trading cycle), min / avg / max of CPU, memory, disk and cycle seconds, `api_calls_max`, `rate_limit_remaining_min`, `errors` (sum), `db_used_mb_max`, `db_max_mb`. One row per process and hour (`UNIQUE`), append-only (`DENY UPDATE, DELETE`), `hour_start` must be a whole hour.
- **Why an hourly table** when derived values normally live in views: the raw minute rows are deleted after `HEALTH_RAW_DAYS`, so the rollup is the only copy left. A view over deleted rows would show nothing.

Monitoring also writes these `bot_events` rows: `restart_reason` (section 3f), `digest_sent` (section 3i, section 3j) and `mode_changed` (section 3k).

### Example queries (SQL practice)

```sql
-- The last hour of heartbeats for the bot
SELECT recorded_at, cpu_pct, memory_pct, api_calls, rate_limit_remaining
FROM health_status
WHERE process = 'bot' AND recorded_at >= DATEADD(hour, -1, SYSUTCDATETIME())
ORDER BY recorded_at;

-- Minutes where a reading failed (saved as NULL)
SELECT process, recorded_at
FROM health_status
WHERE cpu_pct IS NULL OR memory_pct IS NULL OR disk_pct IS NULL;

-- Gaps: hours where the bot beat fewer than 55 times (it was down part of the hour)
SELECT hour_start, beats
FROM health_status_hourly
WHERE process = 'bot' AND beats < 55
ORDER BY hour_start DESC;

-- Why each process restarted lately (details is hidden from claude_reader)
SELECT occurred_at, process, event_type, git_commit, bot_event_id
FROM bot_events
WHERE event_type IN ('bot_started', 'restart_reason', 'bot_stopped', 'bot_crashed')
ORDER BY bot_event_id DESC;
```

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| One reading fails | That value is saved empty; the others still count (below) | a `health.log` line, once, and once when it works | The reading works |
| The health reader can't start | An `EmptyReader`: heartbeats are saved with no readings, so the watchdog still sees the process | health, once | The process restarts |
| A heartbeat can't be saved | The process keeps running | critical, once, and once when it's saved again | A heartbeat saves |
| The restart rows can't be read | The reason is `unknown`, logged | none | — |
| A digest, summary or mode check fails | Each kind runs on its own; the first error is raised so the job alerts once | health, once, and once on recovery | The job works |
| A heartbeat goes stale | The watchdog alerts (section 3h) | critical, once, and once when it's fresh | A heartbeat is saved |
| The watchdog can't read the database | Process alerts stay as they are | critical, once, and once on recovery | It reads the database |
| The watchdog itself crashes | `report_crash` alerts and saves a row once a day | critical | The next check runs |

### When a reading fails

Each reading is tried on its own. A failure doesn't stop the others:

| Situation | Reading |
|---|---|
| psutil raises (no access, a missing disk path) | that value is `None` |
| A percentage outside 0-100 or not a number | `None` (it would overflow `DECIMAL(5,2)`) |
| A client built without the rate limiter | skipped; the others still count |
| The size query fails (connection lost, no permission) | both sizes `None` |
| No connection at all (database down) | both sizes `None`, no query |
| Anything unexpected | `None`; `read` never raises |

**Alert on change:** `health.log` gets one line when a reading starts failing (`disk_pct reading failed (OSError: unplugged)…`) and one when it works again, never one per minute.

---

## 7. Known limits

- `db_max_mb` is `None` on the laptop (SQL Express), so the database-full alert only works on Azure. The size query is checked as `bot_role` on Express; checking it on Azure is part of the VM rebuild.
- `HEALTH_DISK_PATH` is the root of the drive the bot runs from; the VM's Linux path is checked in the rebuild.
- **The fill stream's restart reason says `unknown`** after it was killed (Task Manager, a power loss): only a stop signal or a stopped listener leaves a row. A stop signal ends the run between catch-ups; a trade update the listener thread is handling right then is cut off and found by the next catch-up.
- **The failed-save alert list starts empty after a restart**, like `failed_writes` itself: a save still failing is alerted again.
- **A cycle longer than `CYCLE_SECONDS`** skips ticks (the overrun guard), so the bot beats less often; a tick over `WATCHDOG_STALE_MINUTES` looks stale to the watchdog, which is why its alert asks "stopped or stuck?".
- **Every alert depends on one credential, the bot token.** The webhook is retired, and the watchdog posts with the same token. If Discord resets the token (it does when it finds one leaked), every post gets 401: an outage, so critical alerts are saved and retried with the same token, and nothing reaches Discord, watchdog included. The only trace is `health.log` ("Discord posting failed (status 401 ...)"). Fix: put the new token in the keyring (`scripts/tools/set_secrets.py`) and restart each process; the saved criticals then go out. A second channel that doesn't use the token is the owner's call.
- **The watchdog's memory moves with `NOCTIS_LOG_DIR`.** `watchdog.log` sits in the log folder, so on the day a bad `NOCTIS_LOG_DIR` is fixed the watchdog starts from a fresh file: "The watchdog's settings are good again." isn't sent, and an alert still open that day can be sent once more.
- **The laptop watchdog sleeps with the laptop.** If the laptop is off or asleep, nothing watches; the VM's own watchdog timer covers prod. On the VM, the watchdog can't report the VM itself being down; the Azure availability alert does (`docs/guides/vm.md` section 7).
- **Restart rows saved before migration 017 are ignored**: they have no `process`, so the first restart after 017 reads as a first start.
- **A digest or summary is never posted twice, but a crash between its saved row and its post loses that one post** (the row says it was sent).
- **A summary missed all evening isn't sent the next day**, and a quiet digest window isn't remembered across a restart (it becomes part of the next window, with the same counts).
- **Fills after a window was sent aren't in any digest:** a fill just after the close (the last window ends at the close), or one saved late by a catch-up for an earlier window. The daily summary counts it (it reads midnight to midnight), so the two can differ.
- **The starting `mode_changed` rows** ("buyer: none -> shadow") are listed in that day's summary events.
- **`SUMMARY_LATEST_TIME` isn't checked against the close or the audit time:** a value before them sends every summary late.
- **A failing job is one alert on its `Job.channel`:** critical by default, health for the watchlist, labeler, digests, summaries and mode check (they block no sell); the engine's own alerts follow the critical-or-health rule (`docs/guides/discord.md`, "Every alert").

---

## 8. Checking it

- `pytest tests/unit/test_monitoring_readers.py tests/unit/test_monitoring_cycle.py tests/unit/test_monitoring_restarts.py tests/unit/test_watchdog.py tests/unit/test_rate_limiter.py tests/unit/test_monitoring_digests.py tests/unit/test_monitoring_summaries.py tests/unit/test_monitoring_modes.py`
- `pytest tests/integration/test_monitoring_storage.py tests/integration/test_monitoring_schema.py tests/integration/test_event_storage.py tests/integration/test_app_heartbeat.py tests/integration/test_app_stream_upkeep.py tests/integration/test_app_startup.py tests/integration/test_digest_storage.py tests/integration/test_app_digests.py tests/integration/test_app_summaries.py tests/integration/test_app_modes.py tests/integration/test_schema_file.py`
- On dev (owner): run the bot a few minutes and check `SELECT TOP 5 process, recorded_at, cycle_seconds FROM health_status ORDER BY health_status_id DESC`; after 02:00 ET, `health_status_hourly` has rows; the routine channel shows the startup line; in market hours the trades / shadowing channels get a digest on the hour (when something happened), and after the audit the two summaries.
