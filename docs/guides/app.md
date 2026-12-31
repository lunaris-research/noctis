# How Noctis Starts, Runs and Stops (`src/app/`)

The app package is the shell around the engine: it checks the settings, starts the process, runs one **tick** a minute, and stops cleanly. `main.py` only builds the clients and hands them over.

**Words used here:**

- **Process:** one running program. Noctis runs two, the bot (`src/main.py`) and the fill stream (`src/fill_stream.py`), plus the watchdog on the laptop.
- **Tick:** one turn of the loop, once a minute. A tick runs every job that's due.
- **Job:** one task a tick may run (the cycle, the watchlist, the audit), each guarded so one failing job never stops the others.
- **Environment:** which setup a process runs as (`dev`, `test`, `prod`), with its own settings file, secrets and database.
- **Identity check:** a startup check that the process is talking to the right account and database; the only reason a process refuses to start.

**Files:**

| File | What it does |
|---|---|
| `app/__init__.py` | Front door: `boot`, `Booted`, `enter_environment`, `load_environment`, `load_dev`, `start_process`, `run_bot`, `stop_process`, `report_crash`, `record_event`, `Reporter`, `StopFlag`, `install_stop_handlers`, `utc_now`, `ny_date`, `Services`, `BotState`, `StreamUpkeep`, `check_app_settings`, `check_watchdog_settings`, `WatchdogSettings`, `build_strategies`, `read_git_commit` |
| `app/boot.py` | `boot`: the same start for both processes (environment, missing secrets, `start_process`, the Alpaca key wait) → `Booted`; what each process needs (`PROCESS_SECRETS`) |
| `app/environment.py` | Which environment, settings file and secret store; the identity checks (see `docs/guides/credentials.md`) |
| `app/settings_check.py` | `check_app_settings`: each bad app-wide setting falls back to a safe value and is reported; `check_watchdog_settings` the same for the watchdog |
| `app/state.py` | `Services` (what main.py builds, the same every tick) and `BotState` (what the bot remembers between ticks) |
| `app/clock.py` | Time rules: tick boundaries, once-a-day jobs at an Eastern time, the calendar's date range (strategy lookbacks, the features' candles and the audit's `CALENDAR_TRADING_DAYS`) |
| `app/loop.py` | `Loop` (ticks, overrun guard), `StopFlag`, `install_stop_handlers` |
| `app/jobs.py` | `tick` and its jobs, each retried until it works and alerted on change; `record_event` (one `bot_events` row on its own connection, a failure only logged, used by the jobs, `stop_process`, `report_crash` and the watchdog). The cycle job alerts the saves that block buys right after the cycle, even when it raised |
| `app/startup.py` | `start_process` (with the restart reason and the startup line), `run_startup`, `run_bot`, `stop_process`, `report_crash` (alert + `bot_crashed` row), plus `read_git_commit` and `build_strategies` |
| `app/stream_upkeep.py` | `StreamUpkeep`: the fill stream's minute upkeep (heartbeat, resends, daily report; `docs/guides/monitoring.md` section 3c) |

---

## 1. The big picture

```
 python src/main.py --env dev
        │
        ▼
 main.py ── stop flag + handlers, build strategies.ALL
        │
        ▼
 app.boot("bot") (docs/guides/credentials.md)
   ├─ enter_environment ── pick + load .env.dev, point credentials at its secrets; identity problem → refuse (exit 78)
   ├─ read git commit, check which secrets are missing
   ├─ app.start_process("bot") ── settings check ─ Discord routing ─ restart reason ─ bot_events rows ─ "started" line ─ health reader
   └─ wait for the Alpaca keys (every 60 s) → Booted (env, settings, reader, commit, keys)
        │
        ▼
 main.py ── build the clients for booted.paper (alpaca_client.py)
        │
        ▼
 app.run_bot
   ├─ stop handlers (Ctrl+C / SIGTERM / SIGBREAK only set a flag)
   ├─ startup steps, once:  settle stuck orders → catch up missed fills
   ├─ Loop: one tick per CYCLE_SECONDS boundary ──────────────┐
   │     tick = strategies → data budget → calendar → tradable  │
   │            → CYCLE → watchlist → open status → close status│
   │            → AUDIT → labels → audit reminders              │
   │            → digests → summaries → modes                   │
   │            → failed-message report → resend (no cycle)     │
   │            → nightly archive → HEARTBEAT                   │
   │   (repeat until the stop flag is set) ◄───────────────────┘
   └─ stop: bot_stopped row + routine message
```

The fill stream (`python src/fill_stream.py`) uses the same `start_process("fill_stream")`, then runs its own stream and catch-up, with its upkeep (`app.StreamUpkeep`: heartbeat, Discord resends, its own daily failed-message report) after each catch-up. On the laptop they're **two commands in two terminals** (plus the watchdog, `docs/guides/monitoring.md` section 3h); on the VM they'll be systemd services (the units come with the VM setup).

---

## 2. The front door

Other code imports only from `app`. The three entry points (`main.py`, `fill_stream.py`, `watchdog.py`) are its only callers, apart from scripts loading an environment.

| Name | What it does | Called by |
|---|---|---|
| `boot(process, ...)` | The same start for both processes: the environment, missing secrets, `start_process`, the wait for the Alpaca keys; returns `Booted`, or `None` if a stop came first | `main.py`, `fill_stream.py` |
| `run_bot(services, state, ...)` | The startup steps, then one tick per `CYCLE_SECONDS` until the stop flag is set | `main.py` |
| `start_process(process, ...)` / `stop_process(...)` | The settings check, Discord routing, restart reason and startup line / the `bot_stopped` row and message | `boot`; `fill_stream.py` |
| `report_crash(...)` | One critical alert and a `bot_crashed` row for an error that escapes `main` | all three entry points |
| `enter_environment(...)`, `load_environment(...)` | Pick and check the environment (`docs/guides/credentials.md`) | `boot`, `watchdog.py`; scripts |
| `load_dev()` | The same for dev, and refuses any database but `noctis_dev` | The script scheduler, the paper checks |
| `StopFlag`, `install_stop_handlers` | Ctrl+C and service stops only set a flag (section 3d) | `main.py`, `fill_stream.py` |
| `StreamUpkeep` | The fill stream's minute upkeep | `fill_stream.py` |
| `record_event(...)` | One `bot_events` row on its own connection | the jobs, `watchdog.py` |
| `Services`, `BotState` | What `main.py` builds once / what the bot remembers between ticks | `main.py` |
| `calendar_range(today, strategies, margin_days, days_ahead, *, trading_days=0)` | The dates the bot fetches the trading calendar for | the `calendar` job; `scripts/tools/predeploy_check.py` |

`main.py` only builds the clients (through `alpaca_client.py`) and hands them over: importing `app` connects to nothing.

---

## 3a. The startup settings check (never crash at startup)

A typo in `constants.py` must not stop the bot. `check_app_settings` looks at each app-wide setting; a bad or missing one is replaced by its value in `FALLBACKS`, written to `bot_events` (`settings_problem`), and all problems go out in **one** critical alert.

| Setting | Good means | Fallback |
|---|---|---|
| `BUY_ORDER` | one of `engine.ordering.BUY_ORDERS` | `"strategy_priority"` |
| `STRATEGY_PRIORITY` | a list of names | repeats and non-text entries dropped; not a list → `()` |
| `MARKET_DATA_PLAN` | a key in `MARKET_DATA_PROFILES` | `"delayed"` (works on any subscription) |
| `CYCLE_SECONDS` | whole number above 0 | 60 |
| `PREMARKET_JOB_TIME`, `NOTIFY_FAILED_REPORT_TIME` | text `"HH:MM"` | `"09:00"`, `"16:30"` |
| `OVERRUN_ALERT_COUNT` | whole number 1 or more | 3 |
| `CALENDAR_MARGIN_DAYS` | whole number 0 or more | 10 |
| `DB_LOCK_WAIT_SECONDS` | whole number from 1 to 3600 (`DB_LOCK_WAIT_MAX_SECONDS`) | 30 |
| `SCREEN_RUN_MINUTES` | different whole minutes from 0 to 1439 (a list or tuple) | `(0, 15)` |
| `SCREEN_RETRY_MINUTES` | whole number 1 or more | 15 |
| `SCREENER_MAX_SECONDS` | whole number from 1 to under `CYCLE_SECONDS` | 30, or half a cycle when that's less |
| `SCREENER_FLOAT_WORKERS` | whole number from 1 to 16 | 4 |
| `SCREENER_VERSION` | three parts, `"1.0.0"` | `"2.0.0"` |
| `LABEL_TIME_FRAME` | an intraday or built key in `TIME_FRAMES` | `"1Min"` |
| `LABEL_COST_PER_SHARE` | a number from 0 to 1.0 (`LABEL_COST_MAX`) | 0.01 |
| `LABEL_RETRY_DAYS` | whole number from 1 to 365 (`LABEL_RETRY_DAYS_MAX`) | 3 |
| the chosen plan's `data_max_calls` (`MARKET_DATA_PROFILES`) | whole number 4 or more (`DATA_MAX_CALLS_MIN`) | 180 (under the free plan's 200) |
| `DATA_CALL_SHARES` | a dict with a number above 0 for each environment (`dev`, `test`, `prod`), prod's together with any other at most 1, each worth 1 call a minute or more | `{"prod": 0.7, "dev": 0.3, "test": 0.3}` |
| `TRADING_ACCOUNT_MAX_CALLS` | a dict with a whole number from 5 (`TRADING_ACCOUNT_MAX_CALLS_MIN`) to 10,000 (`TRADING_ACCOUNT_MAX_CALLS_MAX`) for `paper` and for `live` | 200 for each missing or bad entry; not a dict → 200 for both |
| `TRADING_CALL_SHARES` | a dict with a number above 0 for each process (`bot`, `fill_stream`), together at most 1, each worth 1 call a minute or more on every account | `{"bot": 0.7, "fill_stream": 0.2}` |

A `STRATEGY_PRIORITY` name with no runnable strategy is only logged (it's ignored when ordering buys). A strategy class whose constructor raises is skipped by `build_strategies` and reported the same way.

The checked values reach the engine through `CycleInputs` (`buy_order`, `strategy_priority`, `market_data_plan`), so the engine never reads those constants itself. The `LABELS` job passes the three `LABEL_*` values to the labeler the same way.

**Trading calls are shared per account.** Alpaca limits trading calls per account (about 200 a minute; the paper and live accounts each have their own), and the bot and the fill stream use the same account. Each builds its trading client with `settings.trading_max_calls(process, trading_mode)`: its share of its account's limit, rounded down (140 and 40 of 200). The fill stream's 40 covers a full catch-up: one activities page plus a lookup for every open order, two bracket legs per position, so 21 with `MAX_OPEN_POSITIONS` (10) open. The 20 left over are for dashboard trades and scripts. The data plan doesn't change this limit; only the account's tier does, so a tier change edits only `TRADING_ACCOUNT_MAX_CALLS`. Its minimum, `TRADING_ACCOUNT_MAX_CALLS_MIN`, comes from the fallback split (1 ÷ its smallest share, so 5), so a split that falls back still gives every process a call. Scripts use the bot's share: the paper checks refuse to run beside the bot, and the scheduler and `check_rate_limiter.py` make only a few calls.

**Data calls are shared per environment.** Alpaca counts market data calls across every account of one owner, so a dev bot on paper and the prod bot on live share one limit. `check_app_settings` takes the environment's name, and `settings.data_max_calls` is its `DATA_CALL_SHARES` share of the plan's `data_max_calls`, rounded down (prod 126 and dev 54 of the delayed plan's 180). Only prod's share with each other one must fit in 1: dev and test never run at the same time. `DATA_MAX_CALLS_MIN` comes from the fallback split (1 ÷ its smallest share, so 4), so a split that falls back still gives every environment a call. The pre-deploy check uses its `--env`'s share; the other scripts run as dev and use dev's. Shares are rounded to 9 places before rounding down (`share_of`), since 0.7 × 180 is 125.99999999999999 in floating point.

**Waiting on another connection's lock.** Right after the check, `start_process` hands `DB_LOCK_WAIT_SECONDS` to `storage.connections.set_lock_wait`, so every connection `get_connection` opens from then on runs `SET LOCK_TIMEOUT`. A statement that waits longer than that for a lock another connection holds (a frozen process mid-transaction, an open SSMS transaction) fails with SQL Server error 1222 instead of waiting forever. `is_lock_timeout` names that error; it isn't a lost connection (`is_connection_error` is False), so it takes the normal failure path: a cycle step is rolled back and alerted once (and once when it works again), a fill is rolled back and left for the retry pass (its alert has no recovery message), the catch-up tries again next minute, and an audit that can't save its run counts as a database outage, retried after `AUDIT_RETRY_MINUTES`. A close checks the rows its sell needs before it cancels anything, so a locked position keeps its stop and target (`docs/guides/exits.md`, step 2). A script that never starts a process gets no limit.

**Row versioning.** The databases read with `READ_COMMITTED_SNAPSHOT` (migration 027 and `sql/schema.sql`; on by default in Azure SQL): a plain read sees the last committed rows and never waits on a write. Writes, foreign-key checks and reads with a lock hint (`UPDLOCK`, `READCOMMITTEDLOCK`) still wait. So a read that decides a write takes a lock first: the fill handler's order and ticker lookups read with `READCOMMITTEDLOCK`, and a manual sell locks the ticker's open positions before it picks one. At startup each process checks the setting (`row_versioning_on`) and alerts health when it's off; a check that can't tell is only logged.

**The only deliberate stops are identity checks:** an unknown environment, its settings file missing, `TRADING_MODE` not paper / live, an unknown `SECRETS_SOURCE`, or dev / test not on paper against a dev database or set to read Key Vault. They exit with code 78 and write nothing (`docs/guides/credentials.md` section 3b). A missing secret or database setting is a `settings_problem` like the rows above, and the bot runs on: missing Alpaca keys make it wait before building its clients.

---

## 3b. A tick

Every job runs in `run_job`: a job that raises is logged with its traceback, sent as **one** alert on its `Job.channel` (critical, or health for the watchlist, loaded, labeler, digests, summaries, mode check and budget checks, which block no sell) and saved once as `job_failed` in `bot_events`. It's tried again on every tick, and the tick it works again sends one recovery alert (`job_recovered`). One broken job never stops the others.

| Job | When | If it fails |
|---|---|---|
| strategies | until loaded once (`load_strategies` + skip alert: health, critical when a skipped strategy holds open positions or has a buy still working) | exits still run; no strategy runs |
| loaded | after the calendar, once the strategies load: on each trading day's first tick (and again after a restart), `strategy_loaded`, `entry_model_loaded` and `risk_limits` in one commit; nothing on a day the market is closed or while there's no calendar; a runnable strategy whose row is gone is left out with one health alert | health alert; strategies still run; none of the day's rows are saved until it works |
| data_budget | once, after the strategies load: the watchlist's cap from the data API budget (`docs/guides/watchlist.md` section 3g) | health alert; strategies run, the list stays at `MAX_TICKERS` |
| calendar | when there's none, and again at `PREMARKET_JOB_TIME` each day | no calendar at all → no cycle (the old one is kept if a refresh fails) |
| tradable | once a day from `PREMARKET_JOB_TIME` (`sync_tradable`) | yesterday's `is_active` stays |
| **cycle** | **every tick while the market is open** (`run_cycle`); runs before the watchlist, so a slow or failing screener never delays exits; then alerts the saves that started or stopped failing, even when the cycle raised | tried again next tick |
| watchlist | every open tick: on the day's first, restored from today's runs (the popular fill when none ran); then a screen at each of `SCREEN_RUN_MINUTES` after the open, missed runs as one screen, none from the last buy time or the end-of-day close, cut to the data API budget's cap if that comes lower later (`docs/guides/watchlist.md` section 3d). Each screen reuses the morning's tradable list. The day's first cycle sees only held tickers | health alert; the list stays (popular fill at the open), a failed screen is tried again after `SCREEN_RETRY_MINUTES` |
| open status | first open tick of the day (routine) | tried again |
| close status | after the close, only on a day the bot saw open | tried again |
| **audit** | the first tick with a calendar after startup, then once at the audit time (close + `AUDIT_MINUTES_AFTER_CLOSE`: 16:15, 13:15 on a half day, none on a holiday), and every `AUDIT_RETRY_MINUTES` (15) after a batch Alpaca or the database stopped; never from `AUDIT_QUIET_MINUTES_BEFORE_CLOSE` (30) before a close until its audit time, so exits go out on time and the day's late fills are in. Settles stuck orders and missing legs, checks none is left (`execution.unsettled_orders`; a buy Alpaca confirmed has no legs doesn't count), catches up missed fills (sending its alerts), then `audit.catch_up_audits`, each on its own connection (`docs/guides/audit.md` section 3b) | the audit is skipped (a missed fill of a stuck bot order would be recorded as manual); all three tried again next tick |
| labels | once at startup and once at the audit time, right after the audit, never while the market is open or before the strategies load (`labels.label_shadow_buys`, `docs/guides/labels.md` section 3b) | health alert; tried again after `AUDIT_RETRY_MINUTES` |
| audit reminders | every open tick (`audit.audit_reminders` decides when one is due: at the open, then hourly) | tried again |
| digests | every tick with a calendar once the strategies loaded: the trades and shadowing digest of each window that's due (`monitoring.send_digests`, `docs/guides/monitoring.md` section 3i) | nothing sent; tried again next tick (a digest already saved isn't sent twice) |
| summaries | after the close: the trades summary once today's audit ran, the shadow summary once today's labeler ran, either late at `SUMMARY_LATEST_TIME` (`monitoring.send_summaries`, `docs/guides/monitoring.md` section 3j) | tried again next tick |
| modes | every tick: a `mode_changed` row and a routine message per strategy mode change (`monitoring.record_modes`, `docs/guides/monitoring.md` section 3k) | tried again |
| budget_fit | every tick: when the live budgets differ from the last check (or at a start), asks Alpaca for the account and warns critical when they don't fit it (again after each change, with the new scale), once when they fit again (`risk.budget_fit`, `docs/guides/risk.md` section 3c) | tried again; health alert |
| failed report | once a day at `NOTIFY_FAILED_REPORT_TIME` | tried again |
| resend | every tick the cycle didn't run (the cycle resends failed Discord messages itself) | tried again |
| nightly archive | once a day from `HEALTH_ROLLUP_TIME` (02:00): roll finished hours into `health_status_hourly`, delete archived raw rows older than `HEALTH_RAW_DAYS` (`docs/guides/monitoring.md` section 3e) | tried again |
| **heartbeat** | **every tick, last**: save the `health_status` row with this tick's cycle, alert a filling database (`docs/guides/monitoring.md` sections 3c-3d) | tried again |

**Market hours come from Alpaca's calendar**, never from fixed times: half days, holidays and weekends work without any special code. The calendar reaches back far enough for the largest strategy lookback and for the audit's catch-up (`audit.CALENDAR_TRADING_DAYS` = 30 days + 5 days of activities = 35 trading days): the most trading days needed (the features' candles count too) × 365/250 + `CALENDAR_MARGIN_DAYS`, and `CALENDAR_DAYS_AHEAD` (40) days forward. Without the audit's share, a bot with short lookbacks loads only about 7 trading days, and older missed days would never be audited or even alerted.

**Daily jobs use New York wall-clock time** (`daily_due`), so 09:00 stays 09:00 Eastern on both sides of a daylight-saving change.

---

## 3c. The loop and the overrun guard

```
 15:00:10 tick ──(work 1 s)── wait ── 15:01:00 tick ── wait ── 15:02:00 tick
 15:03:00 tick ──(work 75 s, past 15:04:00)── 15:04:00 SKIPPED ── 15:05:00 tick
```

- Ticks land on whole multiples of `CYCLE_SECONDS`, so a candle that just closed is picked up on the next tick.
- A tick that runs past the next boundary skips it: ticks never stack up.
- `OVERRUN_ALERT_COUNT` overruns in a row send one critical alert; the first tick on time again sends one recovery alert.
- The wait is in short sleeps (`SHUTDOWN_POLL_SECONDS`), so a stop request is noticed within a second.

---

## 3d. Stopping cleanly

Python's default Ctrl+C raises an error at whatever line is running, which could be between sending an order and saving its row. So:

- Ctrl+C, SIGTERM and (on Windows) SIGBREAK only **set a flag**.
- The current tick finishes; then the bot writes `bot_stopped` (process `bot`, details "SIGINT") and sends a routine message.
- **A second Ctrl+C quits at once** (logged), for a step that hangs, but only `FORCE_STOP_AFTER_SECONDS` (30) after the first. A quicker second press is ignored and logged: a double press could cut a close between cancelling its stop and target and sending the sell.

**Starts and crashes are announced.** `start_process` sends the startup line ("Bot started: paper account, delayed data") to routine. An error that escapes `main()` (a client that can't be built, a bug) goes out as one critical alert through `report_crash` before the process exits with it; a `bot_crashed` row is saved too, but only once the environment was entered.

**The fill stream stops the same way.** `fill_stream.py` installs the same stop handlers after boot; `FillStream.run` checks the flag every second between catch-ups, returns its reason, and `stop_process` writes `bot_stopped` (process `fill_stream`, "SIGINT"). When its listener stops on its own, it saves `bot_crashed` (process `fill_stream`, "the trade-updates listener stopped") and exits 1 so it's restarted.

**A stop while waiting for the Alpaca keys** writes the same `bot_stopped` row and message: `boot` calls `stop_process` with a `Reporter` (there are no `Services` yet) and returns `None`, so `main.py` builds nothing.

---

## 3e. Restarts

Everything in `BotState` is safe to lose:

| On a restart | Rebuilt from |
|---|---|
| strategies | `load_strategies` on the first tick |
| data budget cap (`max_tickers`) | worked out again after the strategies load (and alerted again if it caps) |
| tradable list for the screens (`tradable`) | the next tradable sync; until then a screen asks Alpaca itself |
| screen quality alert | forgotten: a mostly failed run after a restart alerts again |
| calendar | Alpaca, first tick |
| watchlist | `restore_watchlist`: today's saved hits + the same popular fill, and the runs done (`watchlist_screened` rows); only the runs missed are screened, as one |
| open / close status | open status sent again if the market is open; close status only after a session the bot saw |
| cycle memory (`CycleState`) | see `docs/guides/engine.md` section 2 |
| audit (`audit_ran_at`, `audit_retry_at`, `audit_watch`) | runs again on the first tick (it finds only the days that still need one); open failures are read back from `audit_log` |

---

## 4. Settings

The app-wide settings, each checked at startup with a fallback (section 3a), are in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `CYCLE_SECONDS` | `60` | One tick |
| `OVERRUN_ALERT_COUNT` | `3` | Overruns in a row before an alert (section 3c) |
| `SHUTDOWN_POLL_SECONDS` | `1` | How often the wait checks the stop flag |
| `FORCE_STOP_AFTER_SECONDS` | `30` | How long after the first Ctrl+C a second one quits at once (section 3d) |
| `PREMARKET_JOB_TIME` | `"09:00"` | The calendar refresh and tradable sync, New York time |
| `CALENDAR_MARGIN_DAYS`, `CALENDAR_DAYS_AHEAD` | `10`, `40` | How far back past the lookbacks, and forward, the calendar reaches |
| `NOTIFY_FAILED_REPORT_TIME` | `"16:30"` | The daily report of Discord messages that couldn't be posted |
| `HEALTH_ROLLUP_TIME` | `"02:00"` | The nightly archive |
| `AUDIT_RETRY_MINUTES` | `15` | The wait before a stopped audit batch or a failed labeler run is tried again |

The full list with each fallback is the table in section 3a; the screener's settings are in `docs/guides/watchlist.md`.

**Where the log files go: `NOCTIS_LOG_DIR`.** The logger opens its files when it's first imported, before any settings file is read, so the folder comes from an environment variable, like `NOCTIS_ENV`, never from a settings file:

| `NOCTIS_LOG_DIR` | Logs go to |
|---|---|
| Not set, or blank | `logs/` in the repo folder |
| A relative path, e.g. `var/logs` | That folder under the repo folder, wherever the process was started from |
| An absolute path | That folder |
| A folder that can't be created or written, or that takes no new files | `logs/`, with a warning in the console and `errors.log`; the bot and fill stream list it in their startup alert, the watchdog in its settings alert. The warning names only the variable and the error type, never the path |

**Each process has its own folder inside it**, named after the program: `bot/`, `fill_stream/`, `watchdog/`, `scheduler/`, and one per script (`predeploy_check/`). Each holds that process's `trades.log`, `health.log`, `errors.log` and so on, created at the first line written. Two processes writing one file would lose lines when it's full and rotates. If a process's folder, or a log file already in it, can't be written, the process writes to the log folder itself. The bot and fill stream list that in their startup alert and the watchdog in its settings alert; the scheduler and the scripts only log it. The guides name a log by its file (`health.log`): look in the folder of the process they're about. `watchdog.log` and the failed-message logs stay in the log folder itself, one writer each. Running the same script twice at once still shares its files.

Every process on a machine (bot, fill stream, watchdog, scheduler) should see the same value: `watchdog.log` and the failed-message logs are read back by later runs. Every log file hides masked values, wherever the folder is, and is written as UTF-8, so a line with a character outside the Windows code page (like `→`) is kept whole on every machine. The tests set it to `noctis_test_logs` in the system's temporary folder before anything is imported (`tests/__init__.py`), so a test run never writes into `logs/`.

---

## 5. What it saves

The app writes only `bot_events` rows; everything else is saved by the modules its jobs call.

### `bot_events` rows

| `event_type` | Written by |
|---|---|
| `bot_started` | `start_process`: "started on dev (paper)", with `git_commit` (the full hash; NULL when git couldn't say) |
| `restart_reason` | `start_process`, before `bot_started`: "deploy (aaaaaaaaaaaa → 1a2b3c4d5e6f)" (`docs/guides/monitoring.md` section 3f) |
| `bot_stopped` | `stop_process`: what asked for the stop, e.g. "SIGINT" |
| `bot_crashed` | `report_crash`, when an error escapes a process's `main` after its environment was entered: "RuntimeError: boom" (the watchdog's too, once a day); `FillStream.run` when its listener stops |
| `settings_problem`, `notifications_problem` | `start_process`, one per problem (a missing secret or a secret left in the settings file included); the watchdog saves its own as `settings_problem` when it first alerts them |
| `startup_step_failed` | `run_startup` (settle or catch-up failed) |
| `fill_catch_up` | `catch_up_fills` (at startup and before each audit) when the catch-up found anything: "1 missed fills, 2 status changes, 0 fills retried, 0 fills kept raw only"; the fill stream's catch-up writes the same row under its own process (`docs/guides/fill_stream.md`) |
| `job_failed`, `job_recovered` | `run_job`, once per outage |
| `digest_sent` | the digests and summaries jobs, before their messages go out: "trades 2026-11-25 10:00-11:00 ET: day", "summary_trades 2026-11-25: day" |
| `mode_changed` | the modes job, with `strategy_id`: "momentum: shadow -> live" ("none -> shadow" the first time) |
| `watchlist_screened` | `build_watchlist`, one per screener run with its hits: "2026-11-25 run 15: 3 hits, skipped yfinance 2, screener 1.0.0" |
| `strategy_loaded` | the loaded job (`save_loaded`), one per runnable strategy each trading day, with `strategy_id`: its `VERSION`, "1.0.0" (`docs/guides/strategies.md` section 5) |
| `entry_model_loaded` | the loaded job, each trading day: the entry model's "name:version", "pass_all:1.0.0" |
| `risk_limits` | the loaded job, each trading day: `risk.limits_in_effect` as JSON, read in SQL with `OPENJSON` (`docs/guides/risk.md` section 5) |
| `data_budget_capped` | the strategies job, when the data API budget caps the watchlist (`docs/guides/watchlist.md` section 3g) |

The rows of the bot and its fill stream carry their **`process`** (`bot`, `fill_stream`, `watchdog`; migration 017), so the details hold only what the columns don't. Rows saved before 017 have no process.

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| An identity check fails | The process refuses to start: exit 78, nothing written (`docs/guides/credentials.md` section 3b) | one critical alert, if the token can be read | The settings file is fixed |
| A bad or missing setting | Its fallback is used and the bot runs on (section 3a) | one critical alert listing every problem; `settings_problem` rows | The setting is fixed and the bot restarted |
| A strategy class that can't be built | It's skipped; the rest run | health, critical when it holds open positions or a working buy | It's fixed and the bot restarted |
| Missing Alpaca keys | The bot waits, checking every minute, before building its clients | the startup problems alert | The keys are in the keyring |
| A startup step (settle, fill catch-up) fails | The bot runs on; a `startup_step_failed` row | critical | The next audit job settles and catches up |
| A job raises | Logged, alerted on its channel, `job_failed` row; tried again every tick; the other jobs still run (section 3b) | once, and once on recovery (`job_recovered`) | The job works again |
| A statement waits on another connection's lock for over `DB_LOCK_WAIT_SECONDS` | It fails with error 1222; its step is rolled back and skipped, tried again next tick. A close whose rows are held stops before cancelling anything; other positions still close | a cycle step's alert once, once on recovery; a fill's alert once per run, no recovery message | The lock is released |
| The database reads without row versioning | The bot runs; reads wait on writes, and a held lock fails them after `DB_LOCK_WAIT_SECONDS` | health, once per start | Migration 027 is run |
| A tick overruns the next boundary | The next tick is skipped (section 3c) | critical after `OVERRUN_ALERT_COUNT` in a row, once on recovery | A tick ends on time |
| An error escapes `main` | `report_crash`: one alert and a `bot_crashed` row, then the process exits | critical | The process is restarted |

Nothing the bot needs lives only in memory: a restart rebuilds everything (section 3e).

---

## 7. Known limits

- **`.env.dev` must hold every setting** (`TRADING_MODE=paper`, `SECRETS_SOURCE=keyring`, the `DB_*` settings): it's no longer layered over `.env`.
- **A job that's failing when the market closes stays failing overnight** (its alert says "tried again each tick", but e.g. the watchlist isn't tried again until the next open).
- **The fill stream also runs the settings check**, so a bad setting is alerted by both processes.
- **Dev and test never run at the same time while prod runs.** `DATA_CALL_SHARES` only checks prod's share with each other one (0.7 + 0.3), and nothing stops a dev bot and a test bot from running together: all three would ask for 126 + 54 + 54 of the delayed plan's 180 calls a minute, past Alpaca's limit (429s on candles).
- **A fill stream stop cuts off the update its listener is handling at that moment**; the next catch-up finds it.
- **Restart watchlist drift:** a ticker switched off by the tradable sync since the open is left out of the rebuilt list (the open's list had it).
- **A screen is part of the tick**: it can add up to `SCREENER_MAX_SECONDS` (FMP's retries included, and kept under `CYCLE_SECONDS`) plus the relative volume download running when the limit passes (about `YFINANCE_TIMEOUT_SECONDS`) to the tick it runs in; the cycle runs first, so that tick's exits are never late, but a slow tick can make the next one skip (section 3c). Screening stops early enough that the longest screen ends before the end-of-day close, so it never delays the sweep.

---

## 8. Checking it

- `pytest tests/unit/test_app_boot.py tests/unit/test_app_build.py tests/unit/test_app_clock.py tests/unit/test_app_entry_points.py tests/unit/test_app_environment.py tests/unit/test_app_loop.py tests/unit/test_app_settings.py`: the start, the identity checks, the settings check, the clock rules and the loop, without a database.
- `pytest tests/integration/test_app_jobs.py tests/integration/test_app_startup.py tests/integration/test_app_heartbeat.py tests/integration/test_app_stream_upkeep.py tests/integration/test_app_digests.py tests/integration/test_app_summaries.py tests/integration/test_app_modes.py tests/integration/test_app_labels.py` (SQL Express): each job against a real database.
- `scripts/tools/paper_cycle_check.py` runs the real cycle on paper (the owner runs it).
