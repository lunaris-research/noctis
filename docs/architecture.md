# Noctis Architecture

How the whole system fits together: the processes, the path from a candle to an order, where the data lives, and the rules that decide where code goes. Each part has its own guide in `docs/guides/`; this page shows how they connect.

**Words used here:**

- **Candle:** one time frame's summary of trading: open, high, low, close and volume.
- **Signal:** a strategy's answer for one ticker on one candle: buy or sell.
- **Fill:** one execution of an order: some shares at one price.
- **Bracket:** a buy sent together with its stop (sells at a loss limit) and its target (sells at a profit goal).
- **Tick:** one run of the bot's loop, once a minute (`CYCLE_SECONDS`).
- **Shadow:** a strategy mode where signals are decided and saved, but no order is sent.
- **Front door:** the names a package exports in its `__init__.py` for other code to use.

---

## 1. The system at a glance

```
  FMP, yfinance            Alpaca: candles, prices, orders, positions, fills
        │                       ▲                              │
        │ gainers               │ orders, questions            │ every order update
        ▼                       ▼                              ▼
 ┌──────────────────────────────────────┐   ┌──────────────────────────────────────┐
 │ the bot (main.py)                    │   │ the fill stream (fill_stream.py)     │
 │ watchlist, strategies, risk, orders, │   │ saves every order update and books   │
 │ exits, end-of-day audit              │   │ each fill exactly once               │
 └──────────────────┬───────────────────┘   └──────────────────┬───────────────────┘
                    │                                          │
                    ▼                                          ▼
 ┌─────────────────────────────────────────────────────────────────────────────────┐
 │ the database (SQL Server, Azure SQL in production): tables → views              │
 └──────────────────▲──────────────────────────────────────────┬───────────────────┘
                    │ heartbeats                               │ report views
 ┌──────────────────┴───────────────────┐                      ▼
 │ the watchdog (watchdog.py)           │                  Power BI
 └──────────────────────────────────────┘

 All three processes send their own messages to Discord.
```

| Process | Job | If it stops |
|---|---|---|
| The bot | Decides and trades, once a minute | No new buys, strategy sells or end-of-day close. Stops and targets already at Alpaca still work |
| The fill stream | Records what Alpaca reports | Fills are late, not lost: it asks Alpaca for what it missed when it starts again |
| The watchdog | Alerts when either process stops sending heartbeats | Nobody is told that a process stopped |

**The bot and the fill stream never talk to each other.** They share only the database. **Why two processes:** listening for fills blocks forever, and a crash in the trading loop must not stop fills from being recorded.

In production the three run as systemd services on an Ubuntu VM in Azure (`docs/guides/vm.md`). Azure watches the VM itself, because the watchdog can't report that its own machine is down.

---

## 2. From candle to order

```
 watchlist          which tickers to look at today; tickers the bot holds are always included
     ↓
 data               closed candles from Alpaca, checked for gaps and bad values
     ↓
 strategies         candles in, a buy or sell signal out
     ↓
 entry model        buys only: take it or skip it (ml)
     ↓
 risk               buys: how many shares, then the guardrails; sells are never blocked
     ↓
 order review       last checks at the latest price: market open, price not stale, price not moved too far
     ↓
 save               the signal, its features, the risk decision and the review, in one transaction
     ↓
 execution          the order row is saved first, then the order goes to Alpaca
     ↓
 fills              the fill stream books the trade and opens or closes the position
```

**No buy reaches Alpaca before it is in the database.** If the save fails, no buy goes out. A skipped signal is saved too, with every reason it was skipped, so the record shows what a strategy wanted and not only what was traded.

**The cycle handles sells first.** In this order, it:

1. Settles orders with no clear answer yet.
2. Reads the account into one risk snapshot.
3. Compares share counts with Alpaca.
4. Closes positions that are due.
5. Runs the strategies whose time frame just closed a candle.
6. Sends the strategies' sells, then reviews their buys one at a time.

A bug in one step is caught, alerted once, and the next step still runs. A lost database connection ends the cycle, and the next tick tries again. Details: `docs/guides/engine.md`.

### Around the cycle

The cycle is one job of the bot's tick. The other jobs build the watchlist after the open, run the end-of-day audit after the close, label shadow buys, send the digests and summaries, and save a heartbeat. Each job has its own guard, so one that fails doesn't stop the others. Details: `docs/guides/app.md`.

---

## 3. The packages

Everything is under `src/`. Each package does one thing.

| Package | Job | Guide |
|---|---|---|
| `app` | Starts a process, checks its environment and settings, runs the tick's jobs | `app.md` |
| `engine` | Runs one trading cycle, step by step | `engine.md` |
| `watchlist` | Screens for gainers and builds the day's ticker list | `watchlist.md` |
| `data` | Candles, latest prices, the trading calendar, quality checks | `data_pipeline.md` |
| `indicators`, `patterns` | Shared math on candles: averages, chart patterns | `indicators.md`, `patterns.md` |
| `strategies` | The base class, one file per strategy, and the registry that loads them | `strategies.md` |
| `ml` | The features saved with each signal, and the entry model's slot | `ml.md` |
| `risk` | Sizes buys and checks them against the limits | `risk.md` |
| `order_review` | Joins risk's decision and the last checks into one answer | `order_review.md` |
| `execution` | Places, finds and cancels orders at Alpaca | `execution.md` |
| `exits` | Closes positions safely, for a signal or the end of the day | `exits.md` |
| `fills` | Books every fill exactly once | `fill_stream.md` |
| `audit` | Compares the database with Alpaca, every cycle and after the close | `reconciliation.md`, `audit.md` |
| `labels` | Works out how a shadow buy would have ended | `labels.md` |
| `monitoring` | Heartbeats, restart reasons, digests and daily summaries | `monitoring.md` |
| `notifications` | Sends messages to the right Discord channel | `notifications.md` |
| `credentials` | The only way to read a secret | `credentials.md` |
| `storage` | The bot's SQL, one file per group of tables | In each module's guide |
| `config` | Settings and constants | In each module's guide |

### How they depend on each other

- **`main.py` builds, `app` schedules, `engine` runs the cycle.** No other package imports `app`, and only `app` imports `engine`.
- **Strategies know nothing about trading.** A strategy class gets candles and the shares it holds, and returns a signal. It has no database, no API and no clock.
- **Other code should use a package through its front door,** so its inside can be rewritten without touching the callers. A test enforces this for `data`, `patterns`, `strategies` and `watchlist`. Packages that work closely together (`execution`, `exits`, `fills`, `audit`, `risk`, `order_review`) still import some of each other's files directly, and `storage` has no front door: its files are imported by name.
- **Importing a file never connects to anything.** Clients are built in `main.py` and `fill_stream.py` and passed in, so tests run without keys.

---

## 4. Where the data lives

**Alpaca is the source of truth.** When the database and Alpaca disagree on a ticker's shares, the bot stops buying that ticker and says so. It never changes its own records to make the difference go away.

| What | Tables |
|---|---|
| What the strategies wanted | `signals`, `signal_features`, `signal_skip_reasons` |
| What was decided, and why | `risk_decisions`, `risk_decision_parameters`, `order_reviews` |
| What was traded | `orders`, `trades` (one row per fill), `positions` (one row per buy, until it's sold) |
| What Alpaca said, word for word | `broker_events`, `account_activities` |
| Whether the records match | `audit_log`, `audit_failures`, `cash_adjustments` |
| What the bot looked at | `watchlist_history`, `data_health`, `tickers` |
| How the bot is doing | `bot_events`, `health_status`, `health_status_hourly`, `fill_catch_up` |

- **Raw first.** A message from Alpaca is saved untouched before it changes an order, trade or position, so a handling bug never loses a fill.
- **Records are only added to.** `trades`, `broker_events` and `account_activities` are never changed or deleted. A correction is a new row, and the bot's database role isn't allowed to do anything else.
- **Derived values live in views.** Share counts and profit are calculated in `sql/views.sql`, never stored, so they can't drift. Power BI gets only the views in the `report` schema.
- **Nothing important lives only in memory.** After a restart the bot rebuilds what it knows from the database and Alpaca.
- **Times are stored in UTC.** Eastern time is used only for the market's schedule and for display.

Each environment (`dev`, `test`, `prod`) has its own database and settings file. A process that finds the wrong combination refuses to start (`docs/guides/credentials.md`).

---

## 5. Design rules

When it isn't clear where code goes, check it against these.

| Rule | Meaning |
|---|---|
| One job per package | Get data, decide, check risk, place orders, save or watch: never two of them in one place |
| Settings, not code | A value that may change lives in `config`, and one change reconfigures everything that depends on it |
| Strategies only decide | Data in, signal out |
| Same code everywhere | Live trading, backtests and model training share the strategies, features, sizing and risk rules |
| Sells are never blocked | The kill switch, halts, limits and audit blocks stop buys only |
| People set the hard limits | A model may tune a value inside its bounds, never the bounds or a hard limit |
| Chosen by type, not assumed | What differs between day and swing trades, or stocks and options, is looked up by holding type or asset class |
| Never crash at startup | A bad strategy or setting is skipped and alerted. Only a wrong environment or trading mode stops the process |
| Alert on change | One message when something breaks and one when it works again |

`docs/protections.md` lists every call that can move money or change a trade record, and the only code allowed to make it.

---

## 6. Made to be swapped

Each of these can change without touching its callers. Some have only one version so far; the slot is there on purpose.

| Part | Chosen by | Available |
|---|---|---|
| Market data plan | `MARKET_DATA_PLAN` | `delayed` (15 minutes behind), `live` |
| Position sizing | `POSITION_SIZER` | `fixed_budget` |
| Entry model | `ENTRY_MODEL` | `pass_all` (takes every buy) |
| Tunable risk values | `RISK_PARAMETERS` (a provider and bounds per value) | `static` |
| Secret store | `SECRETS_SOURCE` in the settings file | `keyring`, `keyvault` |
| A strategy's state | `strategies.mode` in the database, no restart needed | `off`, `shadow`, `live` |
| Paper or live account | `TRADING_MODE` in the settings file | `paper`, `live` |
