# How Noctis Runs One Trading Cycle

A guide to the `engine` package: what happens every tick, in what order, and what each step does when something breaks. The loop that calls it every `CYCLE_SECONDS`, `BotState` and startup are the app package's (`docs/guides/app.md`). Examples come from `tests/integration/test_engine_cycle.py` (the skeleton), `test_engine_buys.py` and `test_engine_sells.py`; their shared helpers are in `cycle_samples.py`.

**Words used here:**

- **Tick / cycle:** one run of the bot's loop, once a minute (`CYCLE_SECONDS`). The engine's part of a tick is the cycle.
- **Candle:** one time frame's summary of trading (open, high, low, close, volume), named by when it ended.
- **Signal:** a strategy's answer for one ticker on one candle: buy or sell, with its entry price, stop and target.
- **Snapshot:** risk's `RiskContext`, everything risk knows, read once per cycle.
- **Step guard:** the wrapper around each step that catches a bug, alerts once and lets the next step run.
- **Watch:** an object that remembers what is failing, so each failure is alerted once when it starts and once when it ends.
- **Shadow:** a strategy mode where signals are decided and saved but no order is sent.

**Files:**

| File | Job |
|---|---|
| `engine/__init__.py` | The front door: `run_cycle`, `CycleInputs`, `CycleState`. The rest of the bot imports only these. |
| `engine/cycle.py` | `run_cycle`: one connection; a per-tick `_Cycle` holds the connection, inputs, state, counts and alert sink, with each step as a method behind its step guard. |
| `engine/keys.py` | `SignalKey`, `TimeFrameKey`, `StrategyKey`, `FeatureKey`: what the watches track, so a failure is closed by its fields, never by its shape. |
| `engine/due.py` | `is_due`: which strategies run this tick (section 3a). |
| `engine/strategies.py` | `run_strategies`: one candle fetch per time frame, `data_health`, each strategy on its own copy, then each signal's features (`docs/guides/ml.md`). |
| `engine/features.py` | `FeatureWatch`: which features are failing for which strategy and ticker. |
| `engine/entry.py` | The entry slot: `score` (each buy, just before its review) and `EntryWatch` (is the entry model failing). |
| `engine/errors.py` | `Failures`: the one core that remembers what is failing (alert once, recover once), under `ErrorWatch` (a strategy on a ticker), `DataCheckWatch` (a ticker's data check), `FeatureWatch` and `EntryWatch`. |
| `engine/ordering.py` | `order_buys`: the order buys are reviewed in (`BUY_ORDER`, `STRATEGY_PRIORITY`). |
| `engine/review.py` | `review_candidates`: each signal through risk + the pre-order checks, saved, then acted on. |
| `engine/saving.py` | `save_signal`: a signal, its features, its risk decision and its order review in one transaction (and the failed writes, section 6). |
| `engine/orders.py` | Buys through `place_order`, sells through `close_position`, and sells with no risk snapshot (section 3c, decided by risk's `decide_sell`, `data.is_market_open` and `order_review.merge_failures`). |
| `engine/candidates.py` | `Candidate`: one signal plus the strategy's name and id, its `FeatureSet`, and the skip codes already known before its review (`skips`). |
| `storage/signals.py` | `insert_signal`: one `signals` row and its `signal_skip_reasons`; `insert_signal_features`: its feature rows. |

---

## 1. The big picture

```
run_cycle(inputs, state)
 │
 ├─ start_cycle(clients)                       time it, count Alpaca calls
 ├─ connect()                                  ONE connection for the whole cycle
 │     can't connect (or a bug opening it) → one alert, skip to the end
 │
 ├─ settle_stuck_orders                        orders left at "submitting" / "unknown", and missing legs
 ├─ order_answers                              buys blocked while a saved order may not match Alpaca (section 6)
 ├─ which strategies are due                   active in the table (or off and holding) ∩ runnable ∩ a new candle
 ├─ risk snapshot (build_context)
 ├─ record_risk_events                         its own step: a failed record keeps the snapshot
 │     unavailable → one alert; no buys this cycle
 ├─ reconcile   (or reconcile_failed)          share counts per ticker
 ├─ run_exits                                  end of day, leftovers, closes already started
 ├─ run the due strategies                     candles → data_health → generate_signal per ticker → features
 ├─ signals: review + save + act, one at a time
 │     sells first, then buys in order_buys order
 │     each buy scored by the entry model just before its review; sells never are
 │     approved buy  → place_order → pending for the next buy
 │     approved sell → close_position (exit_reason "signal")
 ├─ remember                                   each run strategy's candle (found when it was due), once its
 │                                              signals were handled
 ├─ features                                   alert features that started or stopped failing (after the sells)
 ├─ entry_model_alerts                         alert the entry model failing or working again (after the sells)
 ├─ share_count_alerts                         where the cycle's share count came from, alerted on change
 ├─ order_facts_check                          only while the order facts fail and no review tried them:
 │                                              database reads only, so the recovery doesn't wait for a signal
 ├─ orders_probe                               last, also after a failed strategies step; only when `orders`
 │                                              was failing as the cycle began and didn't fail again during it:
 │                                              one order row on its own connection, rolled back;
 │                                              inserts → `orders` cleared from the next cycle (section 6);
 │                                              skipped, alerted once, while its last clear failed again
 │
 └─ always: close the connection, retry_failed(), return the CycleReport
```

Every step runs behind a **step guard**: a bug in one step is logged with its traceback, counted in the report's `errors`, alerted **once** ("Part of the bot's cycle failed: comparing shares with Alpaca. Everything else still runs."; `STEP_WORDS` names each step in plain words, and the log has the step's own name and the error) and **once** when it works again, and the next step still runs. That's why `run_exits` always runs: sells are never blocked. Everything between the steps is trivial (no database, no Alpaca), so a bug can't escape `run_cycle` and skip the resend and the report. Only a **lost connection** ends the cycle early: one alert, the connection is still closed, the next tick retries. Every alert on change in the engine goes through `ChangeLog.failed` / `recovered` with a `notify` sink (the alert, or the strategy run's alert list), so logging and alerting can't drift apart; what each watch tracks is a typed key (`SignalKey`, `TimeFrameKey`), so retiring a strategy closes its failures by their fields.

**Where alerts go:** `critical` for what blocks a sell or loses a trade record: the connection, the risk snapshot, a failed step, a signal that couldn't be reviewed or saved, a sell skipped while the market is closed, reconciliation. `health` for what only drops buys or lowers data quality: a strategy failing on a ticker, candle fetches and data checks (**critical instead when the ticker is held**, or for a fetch or time-frame failure when a strategy of that time frame holds a position: its sell signals stop; `run_strategies(urgent=)`; a failure that started on health is escalated to critical once if a position opens while it still fails, and each recovery goes where its failure went: `_route` and each watch's `urgent` set), SPY and snapshot gaps, features, the entry model, the latest-price state and the order facts. Trades themselves aren't alerted: they're counted in the hourly digests (`docs/guides/monitoring.md` section 3i). The full list is in `docs/guides/discord.md`, "Every alert".

---

## 2. The front door

Other code imports only from `engine`:

| Name | What it does | Called by |
|---|---|---|
| `run_cycle(inputs, state)` | Runs one tick (section 1) and returns its `CycleReport`; never raises for a failed step | `app/state.py`, once per tick |
| `CycleInputs` | What one tick is given, built new every tick | `app/jobs.py` |
| `CycleState` | What the engine remembers between ticks, kept for the life of the process | `app/state.py` (`BotState`) |
| `ANSWER_WRITE` | The `failed_writes` name for saved orders that may not match Alpaca (`order_answers`), for the failed-save alert | `app/jobs.py` |

`CycleInputs` is built new every tick (by `app.jobs`); `CycleState` lives as long as the process (in `app.BotState`).

| `CycleInputs` | |
|---|---|
| `trading_client`, `data_client`, `broker` | built in `main.py` through `alpaca_client.py` |
| `calendar`, `watchlist` | today's, from the premarket job |
| `runnable` | `{name: Strategy}` that passed `load_strategies` at startup |
| `now` | the cycle's real time, stamped once; every signal's `generated_at` |
| `git_commit`, `profile`, `trading_mode` | read once at startup |
| `buy_order`, `strategy_priority`, `market_data_plan` | from the startup settings check (`app.check_app_settings`): a bad `BUY_ORDER` or `MARKET_DATA_PLAN` falls back to a safe value there, so the engine never imports these constants; `market_data_plan` is the name saved on `signals` and `data_health` rows |
| `notify`, `connect`, `retry` | `notifications.send`, `get_connection`, `retry_failed` by default; tests pass fakes |
| | `connect` must open a **new** connection on every call: the cycle calls it once, and the orders probe once more while `orders` is failing (section 6), with `login_seconds` and `log_failure=False` (`get_connection`'s options); the probe refuses one that's the cycle's own |
| `orders_probe_seconds` | `ORDERS_PROBE_SECONDS`, checked at startup |
| `entry_model` | the entry model built once at startup from `ENTRY_MODEL` (`app.check_app_settings`); `pass_all` by default |

| `CycleState` | Lost on a restart? |
|---|---|
| `exit_watch` | mostly no: closes that started cancelling come back from the database with their clocks (`docs/guides/exits.md` section 3c); alerts already sent may go out once again |
| `reconciliation_watch` | yes: its clocks restart (its guide says why that's safe) |
| `error_watch` | yes: a pair still failing alerts once again |
| `fetch_watch`, `snapshot_watch`, `connection_watch`, `step_watch`, `check_watch`, `feature_watch`, `entry_watch` | yes: an outage still going on alerts once again |
| `probe_watch` | yes: a probe still failing is logged once again (it's only a log line; `failed_writes` restarts empty anyway) |
| `failed_writes.probe_cleared_orders` | yes: the probe runs again after a restart, so a failure tied to one order's data is alerted once more |
| `last_candle` | yes: see "due rule" below |
| `failed_writes` | yes: buys are allowed again until a save fails again, except `order_answers`, which every cycle reads from the database |
| `settle_watch` | yes: an order that still can't be settled, or a buy with no legs at Alpaca, alerts once again (shared with the startup step and the audit job) |

---

## 3a. The due rule

A strategy runs when its time frame has closed a candle it hasn't run on. A candle is named by **when it ended** (`data.latest_close`, on the data clock: now minus the plan's lag).

```
15Min, live plan                    last_candle["momentum"]     due?
10:15:30  newest close 10:15         10:00                       yes → runs, remembers 10:15
10:16:30  newest close 10:15         10:15                       no
10:30:20  newest close 10:30         10:15                       yes
```

**After a restart** there's no memory, so the candle that's current then is **skipped**: the tick before the restart may already have handled it (and bought), and running it again could double a buy. The cycle remembers that candle, so the next one is due (a restart costs one candle per strategy). `last_candle` moves forward only once the candle's signals were handled (reviewed and saved, or sent through the no-snapshot path): a failed candle fetch or a failed `signals` step leaves it where it was, so the next tick runs the same candle again. The one exception: a strategy whose buy is about to go out has its candle remembered just before the send, so a rerun can't buy twice (a sell's rerun can't sell twice, so it's never remembered early). One signal that failed inside the step isn't retried: it waits for the strategy's next signal.

**At the open, yesterday's last candle doesn't count for a day strategy.** The 15:45-16:00 candle closes after the last tick of the day, so a bot that runs overnight hasn't run on it yet. A strategy whose holding type is in `TODAY_CANDLES_ONLY` skips every candle that ended by today's open and starts with the day's first one (9:45 on the live plan, 10:00 on the delayed one, for 15Min). A strategy that holds overnight (swing) does run on it, and so does any strategy on daily or longer candles, whose newest finished candle is always an earlier day's.

---

## 3b. Running the strategies

For each time frame with due strategies:

1. **One fetch** for every ticker any of them needs: the watchlist plus each strategy's own `TICKERS` (none for an `off` strategy, which runs only to sell) and its own open positions, and the market ticker (`ml.MARKET_TICKER`, SPY) for the features, at the largest lookback (or `ml.feature_candles`, if that's larger, as far as the calendar goes; strategies and `data_health` get only `data.lookback_only`, what they'd get without the features). SPY goes only to the features: no strategy gets it and it's not checked or saved in `data_health` unless a strategy lists it.
   **No SPY candles** in a fetch that worked: one alert per time frame ("No SPY 15Min candles came, so signals are saved without the market's numbers."), one when they're back ("SPY 15Min candles are back."). Sent in the cycle's last step, after the sells (`report_gaps`), so it never delays one. Not an error: the signals still run, without the SPY features. A failed fetch changes nothing here, and a retired time frame closes it silently. A time frame with no tickers doesn't fetch SPY at all.
   **A running strategy missing from the risk snapshot** (it was switched on after the snapshot was read): its signals are kept without the bot features, one error per cycle, one alert after the sells ("buyer isn't in the risk snapshot: ...") and one when it's back; a cycle without a snapshot changes nothing (the snapshot step alerts that), and a retired strategy closes it silently.
2. **If the fetch fails** (Alpaca down, or an answer it can't use; the traceback is logged when it starts): those strategies skip this tick, `errors + 1`, one alert per time frame ("Couldn't get 15Min candles, so momentum can't run. Positions still close on time."), one when it's back ("15Min candles are back. momentum runs again.").
3. **Data checks:** one `check_candles` per ticker; the rows `DATA_HEALTH_SAVE` asks for are saved and committed. A ticker with no candles gets a bad row and isn't given to any strategy; a buy signal on a ticker graded `bad` (repeated or empty candles; a stale ticker's buy is already dropped as an old candle, step 4) is kept but marked `bad_data` (`Candidate.skips`): it's saved as skipped with its features, never scored by the entry model and never sent. A sell still goes through; a ticker whose check raises is counted bad and as an error, logged, and skipped.
   A ticker whose check starts raising is alerted once, naming only the tickers new this cycle ("15Min price data checks failed on MSFT, so they're skipped. The others still run."), so a second ticker breaking while the first still fails is alerted too; one alert when every check works again ("15Min price data checks work again."). A failing ticker that's no longer checked is closed silently: nobody looked, so it isn't called working. A failed `data_health` save (a data error or a bug) drops the rows, counts one error and alerts once until it saves again.
   Every alert here is sent **as it's raised** (and kept in `StrategyRun.alerts`), so a connection lost later in the step can't drop one the watch already counts as sent.
   **One time frame's bug** (anything but a fetch outage) skips only that time frame: one alert ("Couldn't run the 15Min strategies (momentum). The others still run."), one when its strategies really run again (not when the next run stopped at a failed fetch).
4. **Each strategy, each ticker**, in its own try: `generate_signal(ticker, its own copy cut to its LOOKBACK_WINDOW, shares it holds)`. Anything but a `Signal` or `None` is that ticker's failure, like an error it raised. A strategy can scribble on its copy; the next strategy never sees it. A sell of a ticker it doesn't hold is dropped. **A buy on an old candle is dropped too:** when the ticker's last candle isn't the one the strategy is due on (`data.latest_close`, from the calendar), for example a ticker one candle behind after a short halt or a quiet candle, the strategy has judged that candle before or skipped it (after a restart, or a late bar on the live plan), so a buy on it would be late: it's logged and not saved. The check reads the engine's candles, not the strategy's copy. A sell is never dropped this way. Every signal kept then gets its features (`ml.build_features(signal, MarketInputs)`), with SPY's candles, the bot's numbers from this cycle's risk snapshot (none when it failed; built once per strategy), the signal's holding type and how the ticker got on the list (from the `Watchlist` in `CycleInputs.watchlist`; `docs/guides/ml.md` section 3a): a feature problem is counted and never loses the signal; the cycle's last step, `features`, alerts it once on change through `feature_watch`, after the sells (`docs/guides/ml.md` section 6).
5. **Errors:** a ticker that raises goes to the `ErrorWatch`. Its alerts are grouped per strategy: "momentum failed on AAPL, MSFT. Its other tickers still run." (3 names at most, then "+2 more"; the errors are in `signals.log`) and later "momentum works again on AAPL.". A failure whose ticker leaves the list is closed silently.

---

## 3c. Reviewing, saving and acting on each signal

```
for each signal (sells first, then order_buys):
    review = review_order(signal, snapshot, facts)        risk + pre-order checks (one answer)
    save_signal(...)                                      signals + risk_decisions + order_reviews, one commit
    approved buy?   place_order(decision's quantity, review's price, stop, target, signal_id)
                    → snapshot.with_pending_buy(...)      so the next buy sees it (not if rejected)
    approved sell?  close_position(... "signal", signal_id, book=the cycle's ShareBook) for each position
                    of that strategy in the ticker
```

**Sells come first and can't be blocked by the buy side:** sells are ordered by strategy and ticker (never through `BUY_ORDER`), reviewed and sent before any buy. A sell whose signal can't be saved still goes out, with no `signal_id` on its order. If the pre-order facts (open orders, tradable tickers) can't be built, because the database didn't answer or building them hit a bug, buys are skipped (one alert, "The checks before a buy can't run, so buys are skipped. Sells still work.", one when they're back) and the sells go through the no-snapshot path below. A lost connection there ends the cycle. A latest trade Alpaca sends that can't be read only leaves that ticker without a price, so its buy is skipped as `stale_price`. A failed latest-price record alerts once ("Couldn't save whether latest prices work. Signals are still checked.") and once when it's saved again.

**One share count per cycle (`exits.ShareBook`):** Alpaca's share count doesn't drop until a sell fills, so reading it fresh for each position could sell the same shares twice and leave a short. The cycle builds **one** book right after the snapshot and hands it to the exit sweep and to every signal sell. It reads Alpaca once, the first time a count is needed (a sale by hand after the snapshot is seen), else, if Alpaca can't answer, uses the snapshot's (read earlier this cycle), and every `close_position` lowers it. Example: two 10-share positions, Alpaca holds 15: the first sells 10, the second only 5. With a snapshot there's always a count. **A close that fails while its sell may be out** (its order row or Alpaca's answer couldn't be saved after sending, or a bug there) leaves that ticker **spent** for the rest of the cycle: `close_position` marks it `sending` before `place_order` and counts the sell once it returns, so the mark only stays when a sell may be out uncounted. Its count is then unknown (not zero), so no other close touches its positions (their stop and target stay) and nothing can go short; they go to the exit sweep (exit reason `signal`, with the signal's id), which sells them next cycle from a fresh count. A close that fails **before** anything was sent leaves the count right: it's handed to the sweep and the other positions still close. The sweep and the engine share the book, so a ticker spent in one is spent in the other.

- **The entry slot:** each **buy** is scored by `ml.screen_entry` just before its own review, after every sell of the cycle was sent; its `Verdict` is saved on the signal (`model_version`, `probability`). A buy the entry model rejects gets the `entry_model` skip code (after `shadow`, so a shadow buy stays shadow first and the labeler still judges it) and no order. Sells are never scored (saved with `model_version` NULL). A failing model passes every buy with `model_version` NULL; the failure is counted and alerted once (and once when it scores a buy again) in the cycle's last step. Details: `docs/guides/ml.md` section 3f.
- **Shadow strategies** are reviewed and saved like live ones: skipped with `shadow`, `quantity = 0`, with their risk decision and price check. They never reach `place_order`.
- **`taken = 1`** means "approved by risk and the pre-order checks". What happened next is in `orders` (joined by `signal_id`); a signal row is never updated.
- **One bad signal** (a bug in review, or in a no-snapshot sell) is logged, alerted once per (strategy, ticker), and the others still go through. A **sell** whose review hit a bug before its order step goes out through the no-snapshot path ("A signal failed: seller sell AAPL. The sell goes out without its checks."). Any other bad signal **isn't retried** that candle ("... It waits for the strategy's next signal."): rerunning the candle would rerun its buys too. Only a failure of the whole `signals` step leaves the candle to run again, and not for a strategy whose buy already went out: its candle is remembered just before its first buy is sent, so a connection lost later in the cycle can't send the same buy twice. A sell's candle isn't remembered early (a rerun can't send a sell twice), so a sell whose connection dropped before it went out runs again next tick. A sell sent without its review that can't save its order blocks the rest of the cycle's buys, as a reviewed one does. Any signal whose order step failed (buy or sell: an order may be out) blocks the rest of the cycle's buys; its alert says what happens ("The bot retries the sale." for a sell). A reviewed sell that works also closes that sell's failure without a snapshot (one recovery alert). When its strategy runs again without that signal, the failure is closed silently (as `ErrorWatch` does for a ticker), so its next failure alerts again.
- **Order facts** (prices, open orders) are built once per cycle; if the database can't give them, nothing is reviewed this cycle (one alert through the step guard). While they're failing, a cycle whose review didn't get as far as building them (`ReviewRun.facts_tried`) checks them again in its `order_facts_check` step, through the same `engine.review.build_facts` (database reads only, Alpaca not asked; one error while still failing, a bug included), so the recovery ("The checks before a buy work again.") doesn't wait for the next signal. The latest-price state is different: it's only known when a buy asks for prices, so a failure to record it is checked again at the next buy signal (the log says so).

### Without a risk snapshot

- **Buys** are dropped (they can't be decided; one `trades.log` line says how many).
- **Sells** of tickers the strategy holds skip the snapshot and the pre-order facts but are decided by the same rules as a reviewed sell (risk's `decide_sell`, `is_market_open`, merged by `merge_failures`, alerted by `alert_closed_sell`), and are saved with no risk decision or order review. Alpaca isn't asked when the sell can't go out anyway (shadow, or market closed):

| Case | Saved | Sent |
|---|---|---|
| shadow strategy (its mode from the cycle's strategies read) | skipped `shadow` (plus `market_closed` after hours, alerted, as a reviewed sell is) | no |
| outside regular hours | skipped `market_closed` | no |
| Alpaca holds none of the ticker | skipped `nothing_to_sell` | no |
| otherwise | taken, `min(database shares, Alpaca's count)` | yes, through `close_position` |
| Alpaca can't give a count, or the ticker is spent | **not saved** (nothing could decide it, like a dropped buy) | not now: its positions go to the exit sweep (`signal`), which sells them from a fresh count |

**Off strategies:** an `off` strategy runs while it holds open positions, on the tickers it holds only (`run_strategies(held_only=)`), so its sell signals go out like any other; a buy signal there is saved skipped `strategy_off`.

**Where the share count came from:** the cycle's `share_count_alerts` step reads `ShareBook.source` (`alpaca`, `snapshot` or `none`; nothing when no sell needed a count) and alerts the change once (`engine.errors.ShareCountWatch`): selling from the snapshot's count on health, no count at all (no sell can go out; no snapshot, or a bug reading Alpaca's, which leaves the snapshot's unused too, so the alert doesn't say which) on critical; when Alpaca answers again every channel that alerted gets its recovery. While a count failure is open and no sell read a count this cycle, the step asks Alpaca once (`ShareBook.check`), so the recovery doesn't wait for the next sell. A bug reading Alpaca's positions still counts as no count.

**Held tickers in failure alerts:** the first alert of a strategy, data-check, fetch or time-frame failure that involves held tickers names them and says they get no sell signal until it works (`engine.errors.held_note`); their stop and target still work and day positions still close at the end of the day.

A no-snapshot sell skipped as `market_closed` alerts with the same message as the reviewed path (`order_review.alert_closed_sell`: "seller couldn't sell AAPL: the market is closed. ...").

**A sell needs no price.** A sell signal with a missing or bad `entry_price` keeps `entry_price = None`; its order is saved at the position's entry price, as exits are.

---

## 4. Settings

| Setting | Where | Default | Meaning |
|---|---|---|---|
| `CYCLE_SECONDS` | `constants.py` | 60 | one tick; also the due rule's window after a restart |
| `TODAY_CANDLES_ONLY` | `constants.py` | `["day"]` | holding types whose strategies never run on an earlier day's last candle (section 3a) |
| `BUY_ORDER` | `constants.py` | `"strategy_priority"` | how buys are ordered; a probability rule later changes only `order_buys` |
| `STRATEGY_PRIORITY` | `constants.py` | `[]` | names, highest first; unlisted strategies go after, by name |
| `ENABLED_ASSET_CLASSES` | `constants.py` | `["stock"]` | `check_settings` refuses a strategy with another `ASSET_CLASS` |
| `ENTRY_MODEL` | `constants.py` | `"pass_all"` | the entry model, a key of `ml.ENTRY_MODELS`; checked and built once at startup |
| `ORDERS_PROBE_SECONDS` | `constants.py` | 5 | the orders probe's login limit and query timeout (section 6); checked at startup (1 to `ORDERS_PROBE_MAX_SECONDS`, 15, so a slow probe can't hold up the next cycle's exits for long) |

---

## 5. What it saves

The engine saves only what a cycle decides; orders, fills and exits are saved by their own modules.

| Table | Row | Saved by |
|---|---|---|
| `signals`, `signal_skip_reasons` | One per signal kept, with its skip codes; `taken = 1` when approved | `engine.saving.save_signal` |
| `signal_features` | The signal's features (`docs/guides/ml.md`) | the same transaction |
| `risk_decisions`, `risk_decision_parameters` | What risk knew (`docs/guides/risk.md`); not for a sell sent without a snapshot | the same transaction |
| `order_reviews` | The pre-order checks (`docs/guides/order_review.md`); not for a sell sent without a snapshot | the same transaction |
| `data_health` | The data checks `DATA_HEALTH_SAVE` asks for (`docs/guides/data_pipeline.md`) | `engine/strategies.py`, committed on its own |

A signal and everything decided about it are saved in **one transaction**: either all of it is kept or none, and no order goes out for a signal that wasn't saved (except a sell, section 3c). A signal row is never updated afterwards; what happened next is in `orders`, joined by `signal_id`.

---

## 6. When things go wrong

**Each step is guarded** (section 1): a bug in one step is alerted once, counted, and the next step still runs. **A lost connection** ends the cycle early with one alert; the next tick retries. Failures inside the strategies step are kept per strategy, ticker and time frame (section 3b), and failures of one signal per strategy and ticker (section 3c). This section covers the bot's own saves.

### When a save fails

`CycleState.failed_writes` names the bot's own saves that are failing: `signals`, `signal_features`, `risk_decisions`, `order_reviews`, `orders` (an order row couldn't be saved while the database still matched Alpaca: no order sent, and any cancels of a close already saved), `order_answers` (what Alpaca answered couldn't be saved after something was done there: an order's answer, legs, rejection or "unknown", raised by `place_order`, or a close's cancelled legs, raised by `exits.close_position`; both raise `execution.AnswerNotSaved`, and the database may not match Alpaca). While any is in it, the **next** snapshot blocks every buy (`database_write_failed`); sells and exits still run.

| What failed | What happens |
|---|---|
| A data or permission error (a missing grant) | rolled back, the step's name added, no order for that signal |
| A lost connection | rolled back, the cycle ends, `failed_writes` unchanged |
| A bug | rolled back, alerted as that signal's error, `failed_writes` unchanged |

A name leaves only when **that same** save works again, and **never in the cycle it failed**: `failed_writes` is an `engine.saving.FailedWrites`, a set whose `discard` and `difference_update` leave a name added since the cycle began (`new_cycle`, the first thing `run()` does), so a save that works later in the same cycle (another sell saved in full, another signal saved) can't hide the failure from the failed-save alert, which checks right after the cycle: the cycle job alerts each name once when it enters the set (a slow cancel only if the next cycle still finds it) and once when it leaves (`docs/guides/monitoring.md` section 3d). Every reviewed signal saves `signals` and `risk_decisions`; buys (even skipped ones) save `order_reviews`; `signal_features` clears only when a signal saves at least one feature row. `orders` clears when **any** order is saved in full (a buy, a signal sell, or an exit sweep sell: `run_exits`' results; `engine.orders.saved_in_full`) or through the orders probe (below). `settle_stuck_orders` doesn't count for it: an update working doesn't prove an insert does.

**`order_answers` comes from the database, not from memory.** Right after settling, the cycle's `order_answers` step asks whether the saved orders match Alpaca, and adds or clears the name by the answer. Another order's save never clears it, and neither does the probe. Buys are blocked while there is:

| What | Why the record may be wrong | What ends it |
|---|---|---|
| an order still at `submitting` | Alpaca's answer was never saved: a failed save, a lost connection or a bug after the send | settling it (60 seconds after it was saved) |
| a working or open bot buy with no legs | its stop and target can't be cancelled, so a sell would be refused | settling saves them, the position closes, or Alpaca has no such order and nothing was bought |
| a started close whose cancelled orders aren't all final in the database | the legs may be gone at Alpaca but look alive here | the next close of that position, or the fill stream, saves them, or the position closes |

All three are read from the database (`execution.orders_blocking_buys`), so they survive a restart. The check also counts `ExitWatch.unsaved_cancels`, which covers a close whose start couldn't be saved (`docs/guides/exits.md` section 3a); only that one is lost on a restart, and it's alerted when it happens. An `unknown` order doesn't block every buy: it's saved as what it is and counts as a working order. When unfinished cancels are the only cause, the check sets `FailedWrites.cancels_only`, so the alert can wait a cycle; an answer that couldn't be saved later in that cycle turns it off. When the check itself fails, that cycle's buys are blocked and the step is alerted like any other.

**The orders probe.** Buys are blocked while `orders` is failing, so without a sell nothing would save an order row to clear it. The cycle's **last** step, `orders_probe` (after the sells and the alerts, also when the strategies step failed, so no exit or sell ever waits on it), runs `probe_orders` only when `orders` was already in `failed_writes` as the cycle began **and** didn't fail again during it (`FailedWrites.added_this_cycle`): a failure is left for the failed-save alert, which checks right after the cycle, and the next cycle's probe sends the "works again" alert (buys come back two cycles after the failure, not one). A failure **during** an outage already alerted sends no second alert (each outage is alerted once), but it keeps the outage open for another cycle, so "works again" never follows a cycle in which an order save failed. It opens a **new** connection through `inputs.connect` (one that's the cycle's own is refused and left untouched), refuses one with autocommit on (closed without inserting, since the row would be committed), limits its login and its one query to `ORDERS_PROBE_SECONDS` each (so a database that won't log in or a lock can't hold it long; its failed connect isn't logged by `get_connection`, only once by the probe), and inserts one order row in one statement, `insert_probe_order` (a buy of 1, status `probe`, `client_order_id` `probe-<hex>`, under the lowest `strategy_id` and `ticker_id`, borrowed in the same `INSERT ... SELECT`). It always rolls back and closes: it never commits, and closing rolls back even if the rollback failed. When the row inserts, `orders` leaves `failed_writes`, so the **next** cycle's buys can go out; the failed-save alert sends the one "works again". It never clears `order_answers`. A failed connect (a database error, or the connection can't be built: `CONNECT_ERRORS`), an autocommit connection, a failed insert (a missing grant, a full database, a timeout, a lost connection) or no row to borrow leaves `orders` failing and raises nothing; it's logged to `db.log` once when it starts failing and once when it works (`CycleState.probe_watch`), never alerted (the failed-save alert already said buys are blocked). Anything else (a bug) reaches the step guard, which alerts "Part of the bot's cycle failed: testing whether orders can be saved" once; `orders` stays failing. While `orders` isn't failing the probe forgets that it was failing, without a line, so the next outage is logged again. A connection that won't close is logged; the insert still counts. Only a real insert counts, never a write to another table, for the same reason as settle's update. **A failure the probe can't clear:** a failure tied to one order's own data before the send (say a value one strategy always gets wrong) clears with the probe and fails again at that buy. So once the probe clears `orders`, `FailedWrites.probe_cleared_orders` stays set until a real order saves in full (`saved_in_full`: a buy, a signal sell or an exit sweep sell). If `orders` fails again before that, the failure is likely tied to that order's data: the probe stops running and alerts critical once (`orders_probe_off` in `step_watch`), and buys stay blocked until a real order saves in full or a restart (with no open positions, only a restart). An order saved in the cycle `orders` failed doesn't lift the mark, since it can't clear `orders` either. The next probe forgets that alert without a message; the failed-save alert's "works again" is the recovery. Only the probe's own clear sets the mark (`probe_orders` returns True); a real order clearing `orders` never does.

**The sweep can't read positions:** a database error reading the open positions (not a lost connection) counts one error and alerts critical once ("The bot couldn't read which positions to close. It retries every minute."), in any market hour, since closes already started wait on it; one recovery when it reads them again. A lost connection there, or while a close runs (the sweep stops at that position), is left to the cycle's connection alert and its one error (`ExitReport.lost_connection`), so one outage counts once. The exits' own once-a-day alert at the close stays. A sweep close that failed on the database counts one error, as a bug does.

**Within a cycle:** a sell whose order row or answer can't be saved blocks the rest of that cycle's buys too, and so does an exit sweep close that failed on the database, `AnswerNotSaved` included (that cycle only, as `database_down`; it can't tell a failed write from a failed read), and any close cut off between its cancels, on every sell path (the sweep, a reviewed sell, a sell sent without its review). A sweep close that hit a bug counts one error in the cycle's report. A buy Alpaca answered without its stop and target (`OrderResult.legs_missing`) still counts as pending, and `order_answers` is added to the snapshot so the rest of that cycle's buys are blocked (not to `CycleState.failed_writes`: the save worked; from the next cycle the `order_answers` check blocks it from the database). A buy whose order step fails after it was approved (its order row or Alpaca's answer couldn't be saved, or a bug) may already be at Alpaca, so it can't be counted as pending; instead the rest of that cycle's buys are blocked (`orders` is added to the snapshot's `failed_writes` for the cycle; `CycleState.failed_writes` gets `orders` or `order_answers`, by where the save failed). A failed step or signal is rolled back, so the next step's commit can't save half of it.

---

## 7. Known limits

- **The orders probe needs a row to borrow:** with no `tickers` row for the probe to borrow (`strategies` always has the seeded `manual` and `unknown`), it can't insert, so `orders` stays failing until a real order saves or a restart (only after the very first order ever fails; logged as "no strategies or tickers row to borrow"). A probe row takes an identity value even though it's rolled back, so `order_id` has gaps while `orders` is failing (one per cycle); nothing reads `order_id` as a count.
- **The probe's rollback and close have no time limit:** only its login and its query are limited, so a probe takes about 2 × `ORDERS_PROBE_SECONDS` at most, plus its rollback and close. A limit enforced by a thread would leave a connection open behind the bot's back.
- **A restart skips one candle per strategy** (section 3a).
- **On the live data plan a late bar drops that candle's buys:** with no lag and ticks on the minute, Alpaca may not have published the bar that just closed, so the ticker looks a candle behind, its buy is dropped as an old candle and the candle counts as handled. The delayed plan's lag rules it out; a short wait for the bar comes with the live plan.
- **A signal that hits a bug isn't retried that candle** (section 3c), except a sell whose review failed, which goes out through the no-snapshot path (if the bug came after its signal saved, it gets a second signal row); a strategy switched off or no longer loaded has its open failures closed silently, so they alert again if it comes back failing (its feature failures too).
- **A skipped strategy that buys after startup isn't seen:** the skip alert counts positions and working buys once, at startup; a later change needs a restart to be alerted.
- **A step that keeps failing logs its traceback only when it starts failing**; later failures are counted in the report, not logged again.

---

## 8. Checking it

- `pytest tests/unit/test_engine_due.py tests/unit/test_engine_ordering.py tests/unit/test_engine_errors.py tests/unit/test_engine_features.py tests/unit/test_engine_config.py`
- `pytest tests/integration/test_engine_cycle.py tests/integration/test_engine_buys.py tests/integration/test_engine_sells.py tests/integration/test_engine_strategies.py tests/integration/test_engine_features.py tests/integration/test_engine_saving.py tests/integration/test_engine_orders.py tests/integration/test_signal_storage.py` (SQL Express)
- Paper check: `scripts/tools/paper_cycle_check.py` runs the real cycle on paper against `noctis_dev` with a test-only strategy in shadow (market hours; the owner runs it).
