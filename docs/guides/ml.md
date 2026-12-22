# How Noctis Builds Features and Screens Signals

A guide to the `ml` package: what the bot saves about every signal so a model can learn from it later, and the entry slot every buy passes through (section 3f). The labels a model learns from are in `docs/guides/labels.md`. Examples come from `tests/unit/test_ml_features.py` (the builder), `test_ml_feature_values.py` (each feature), `test_ml_feature_list.py` and `tests/integration/test_engine_features.py`.

**Words used here:**

- **Feature:** one number describing a signal at the moment it fired, such as "stop is 2% below entry" or "it's 47 minutes after the open". A model learns which numbers go with winning trades.
- **Training-serving skew:** the model is trained on features calculated one way and then, live, fed features calculated another way. It then quietly makes worse decisions. One shared builder for live trading, backtests and training prevents it.
- **Lookahead:** a feature that uses something not yet known when the signal fired, such as the next candle or today's final P/L. It makes a model look brilliant in training and useless live. Every input here is known at decision time.
- **Model:** a program trained on past signals (their features and their labels) that guesses how a new signal will turn out. In Noctis a model only **filters**; it never makes signals itself.
- **Slot:** the place in the bot's code where a model plugs in: a fixed point in the cycle, a fixed question, a fixed kind of answer. The slot doesn't learn; it asks whatever model is plugged in.
- **Entry model / exit model:** two separate models in two separate slots. The **entry model** answers "take this buy?" once, when a buy fires (section 3f). An **exit model** would answer "sell this open position now?" every cycle, from the position's state; it comes after the live data plan, in its own slot, with its own features and labels, and it may only make an exit sooner, never hold one back.
- **Classifier:** a model that sorts things into classes (here: win = 1, not a win = 0) and gives a probability for each.
- **Probability:** the model's guess, from 0 to 1, that a signal will be a win (a label of 1). `0.7` means "7 in 10 signals like this one won".

**Files:**

| File | Job |
|---|---|
| `ml/__init__.py` | The front door: `build_features`, `MarketInputs`, `BotInputs`, `FeatureSet`, `FEATURE_NAMES`, `FEATURE_VERSION`, `MARKET_TICKER`, `WATCHLIST_SOURCES`, `feature_candles`; `screen_entry`, `Verdict`, `ENTRY_MODELS`, `PassAll`. |
| `ml/entry.py` | **The entry slot**: `screen_entry`, `Verdict`, `PassAll`, `ENTRY_MODELS`. |
| `ml/inputs.py` | `MarketInputs` and `BotInputs`: what a feature may read besides the signal. |
| `ml/features.py` | **The feature list**: every feature function, the windows, `FEATURES`, `FEATURE_VERSION`. The only file a new feature touches. |
| `ml/builder.py` | `build_features`: runs each feature, cleans its value, adds the strategy's own features. |
| `engine/strategies.py` | Fetches enough candles (SPY's too), builds `MarketInputs` (the bot's numbers from the risk snapshot, how the ticker got on the list) and calls `build_features` right after each `generate_signal`. |
| `data/candles.py` | `get_candles(..., preferred=)`: more candles than the strategies need, as far back as the calendar goes. `lookback_only`: cuts them back to what the strategies would have got without the features. |
| `engine/features.py` | `FeatureWatch`: which features are failing; the cycle's last step (`features`) alerts on change. |
| `app/clock.py` | `calendar_range(feature_candles=...)`: the calendar reaches back far enough for the features' candles. |
| `engine/saving.py`, `storage/signals.py` | Save the features (`insert_signal_features`) in the signal's own transaction. |
| `sql/migrations/014_feature_version.sql` | `signals.feature_version`; `signal_features` made append-only. |

---

## 1. The big picture

```
strategy.generate_signal(ticker, its candles, shares held)  ->  Signal
                                   |
ml.build_features(signal, MarketInputs)  v                   ->  FeatureSet(outcomes, version)
                                   |
Candidate(strategy, strategy_id, signal, features=that FeatureSet)
                                   |
risk -> order review -> save_signal: signals row + one signal_features row per feature, one commit
```

`FeatureSet.outcomes` is one dict: each name tried, with its number, `None` (missing) or the error that stopped it. `.values` (what's saved) and `.problems` are read from it, so a name can never be both. `build_features` **never raises**, so live trading and backtests get the same guarantee.

Every signal gets features: buys and sells, shadow and live, and sells saved without a risk snapshot.

---

## 2. The front door

Other code imports only from `ml`:

| Name | What it does | Called by |
|---|---|---|
| `build_features(signal, inputs)` | Every feature for one signal, as a `FeatureSet`; never raises (section 1) | `engine/strategies.py`; backtests and training later |
| `MarketInputs`, `BotInputs` | What a feature may read besides the signal (section 3a) | `engine/strategies.py` |
| `FeatureSet` | The features tried: values, missing and problems | `engine/candidates.py` |
| `FEATURE_NAMES`, `FEATURE_VERSION` | The shared feature list and its version (section 3d) | the training view's test, saving |
| `feature_candles(asset_class)` | The most candles any feature of that asset class reads | `app/clock.py`, `app/jobs.py` |
| `MARKET_TICKER`, `WATCHLIST_SOURCES` | `"SPY"`; how a ticker got on the list (`screened`, `popular`, `fixed` for the strategy's own `TICKERS`, `held`) | the engine |
| `screen_entry(signal, features, model)` | Asks the entry model about one buy; returns a `Verdict`; never raises (section 3f) | `engine/entry.py` |
| `ENTRY_MODELS`, `PassAll` | The entry models `ENTRY_MODEL` can name; the default, which passes every buy | `app/settings_check.py` |

**Same code everywhere:** live trading, backtests and training build features through `build_features`, so a model is trained on exactly what it will see live.

---

## 3a. What a feature reads: the signal and `MarketInputs`

A feature reads one of two things:

- **Signal features** (`Feature(..., reads_signal=True)`) are called with `(signal, inputs)`: the four that describe the signal itself (`entry_price`, `stop_distance`, `target_distance`, `reward_to_risk`).
- **Every other feature** is called with `(inputs)` only: the ticker, the market, the bot. The future exit slot can reuse these on an open position, with no signal.

```
MarketInputs(
    ticker="AAPL", time_frame="15Min", holding_type="day",   <- the signal's (the exit slot: the position's)
    candles=                       timestamp  open  high   low  close  volume     <- closed candles, oldest first
             0 2026-12-01 14:30:00+00:00   9.9  10.1   9.8   10.0    1000        (UTC timestamps; each is the
             1 2026-12-01 14:45:00+00:00  10.0  10.2   9.9   10.1    1200         candle's START)
    market_candles=<SPY's candles, same time frame>      <- None when the fetch brought none
    bot=BotInputs(open_positions=3, strategy_mode="live", strategy_open_positions=1,
                  strategy_daily_pnl={"day": -50.0}, strategy_budget=1000.0),   <- None without a risk snapshot
    watchlist_source="screened",                         <- "screened", "popular", "fixed" (its TICKERS) or "held" (only for a position)
    now=datetime(2026, 12, 1, 15, 0, tzinfo=UTC),       <- the cycle's generated_at, never the clock
    calendar={date(2026, 12, 1): {"open": Timestamp(14:30 UTC), "close": Timestamp(21:00 UTC)}, ...},
    asset_class="stock",
)
```

**Every field is required**, with `None` for "not known". A backtest (or the exit builder) that forgets one fails at once instead of quietly saving fewer features.

Where the engine gets them: `bot` from the cycle's risk snapshot (`RiskContext`), turned into plain numbers so `ml` never imports `risk`: `open_positions` = every open position plus unfilled buys (`position_count()`, the count risk uses), the strategy's own count, its realized P/L today per holding type (`strategy_pnl_today` picks `holding_type`'s, 0 when none closed) and its `effective_budget` (what risk trades with this cycle). It's built once per strategy per cycle; the per-signal part is only `holding_type`, so nothing in the engine can raise per signal, and a holding type the P/L can't be looked up by is that one feature's problem. `watchlist_source` from the `Watchlist` the cycle is given (`docs/guides/watchlist.md`).

**A feature sees only the newest `candles` rows it declared** (and the newest `market_candles` rows, the same count), as its own copy, however many the engine fetched. So the same signal gets the same features whichever strategies happened to run with it (no skew), and a feature that edits its candles can't change the next one's.

---

## 3b. What a feature returns

| Returns | Saved as |
|---|---|
| a number (`int`, `float`, numpy number) | that number, as a plain float |
| `True` / `False` | `1.0` / `0.0` |
| `None`, NaN, infinity, `pd.NA` | **no row**: the wide training view shows NULL. This is normal ("not enough candles yet"), not a problem. |
| anything else (text, even `"1.5"`; a list) | nothing saved; a **problem** (`TypeError`) |
| it raises | nothing saved; a **problem** (the error) |

**Rule for writing a feature:** return `None` for data you can't use (too few candles, a zero to divide by). Raising is for bugs.

---

## 3c. The strategy's own features

`make_signal(..., features={"ema_20": 9.95, "bull_flag": True})` is saved as `strategy.ema_20 = 9.95`, `strategy.bull_flag = 1.0`. The prefix keeps them from clashing with the shared names, and the signal's `strategy_version` says which version made them. Same value rules as above. A name over 41 characters (50 with the prefix), a name with anything but lowercase letters, digits and `_`, a value that isn't a number, or `features` that isn't a dict is dropped as a problem. (Lowercase only, because the database treats `EMA_20`, `ema_20` and `"ema_20 "` as the same name: two of them would break the UNIQUE rule, lose the signal's save and block every buy.) **The signal is always kept.**

---

## 3d. Versions

`FEATURE_VERSION` ("1.1.0") is saved on every signal (`signals.feature_version`). It names the feature list, each feature's formula, its windows (a name carries its window) and its candle count. Which part to bump (the general rule is in `docs/code_style.md`, "Versions"):

| Change | Bump | Example | For training |
|---|---|---|---|
| An existing feature changes meaning: formula, input, unit, candle count; or one is removed or renamed | **major** (2.0.0) | `gap` from daily candles under the same name; `strategy_pnl_today` as a percent | rows of different majors can't be mixed for that feature; entry models trained on the old major are retrained |
| Only new features | **minor** (1.1.0) | the 11 features of 1.1.0 | rows mix; new columns are NULL on older rows; a 1.0.0 model can score 1.1.0 signals |
| A bug fix: a value that broke its documented formula, or no row where there should be one | **patch** (1.0.1) | `minutes_since_open` wrong on half days | same meaning; the history below says which features, so training can drop the old rows |
| Same outputs | none | renaming a variable | nothing |

Then, in `tests/unit/test_ml_feature_list.py`:

1. add the version to `PINNED` (each feature's candle count),
2. add it to `GOLDEN`: every feature's value on the fixed `golden_inputs()` (print `build_features(*golden_inputs()).values`). Never change `golden_inputs()`' existing values; a new input field may be added,
3. for a patch, name the features it fixed in `PATCHED`.

The guards fail until you do: a formula change shows up in `GOLDEN` even when the name and candle count stay, and within one major each later version must keep every earlier feature with the same candles and values (only `PATCHED` features may change). `GOLDEN` pins what the code does, not whether it's right; the value tests check that. The first real model must save the version it was trained on and refuse another major.

**History:**

| Version | Date | What changed |
|---|---|---|
| 1.0.0 | Dec 3, 2026 | the first 13: signal, ticker and time features |
| 1.1.0 | Dec 5, 2026 (`spy_day_return`'s open check added before any 1.1.0 row was saved) | added `lag_seconds`, `missing_candles_20`, `spy_return_1/5/20`, `spy_day_return`, `open_positions`, `strategy_open_positions`, `strategy_pnl_today`, `screened`, `popular` |

`feature_candles(asset_class)` is the largest count in that asset class's list, never set by hand (options features won't lengthen a stock fetch). The engine fetches at least that many candles per time frame, or as many as the calendar covers: a feature can never fail a strategy's fetch. The calendar itself reaches back far enough for them on every time frame (365/250 calendar days per trading day, which counts holidays). **The extra candles are for features only:** strategies and `data_health` get `data.lookback_only`, the same candles they'd get with no features at all. It limits both how far back a candle is and how many there are, so a thin or halted ticker isn't filled with older candles.

---

## 3e. The features

Distances, returns, the gap and P/L over budget are **fractions**: 0.02 means 2%.

| Name | Formula | Candles | No row when |
|---|---|---|---|
| `entry_price` | the signal's price | 0 | a sell with no price |
| `stop_distance` | (entry - stop) / entry; negative when the stop is above | 0 | no entry or stop (sells) |
| `target_distance` | (target - entry) / entry | 0 | no entry or target (sells) |
| `reward_to_risk` | (target - entry) / (entry - stop) | 0 | any is missing, or the stop isn't below the entry |
| `return_1`, `return_5`, `return_20` | last close / close n candles earlier - 1 | n + 1 | too few candles |
| `volatility_20` | standard deviation of the last 20 log returns | 21 | too few candles |
| `relative_volume_20` | last volume / average of the 20 before it | 21 | too few candles, or those traded nothing |
| `gap` | today's open / the previous trading day's last close - 1 | 27 | the candles don't hold both |
| `time_of_day` | New York hour, 10.5 = 10:30 | 0 | never |
| `minutes_since_open` | minutes since the calendar's open today | 0 | not a trading day, or before the open |
| `weekday` | Monday 0 to Friday 4, New York | 0 | never |
| `lag_seconds` | now - the end of the newest candle, in seconds; includes the data plan's delay, so read it with `signals.market_data_plan` | 1 | no candles |
| `missing_candles_20` | candles the market was open for that are missing between the newest 21 (the span of `return_20` / `volatility_20`) | 21 | fewer than 21 candles |
| `spy_return_1`, `spy_return_5`, `spy_return_20` | SPY's last close / its close n candles earlier - 1 | n + 1 | too few SPY candles; no SPY candles; SPY's newest is older than the ticker's (stale) |
| `spy_day_return` | SPY's last close / its first open today - 1 | 26 | before today's first candle closes; when the 26 candles no longer start at the calendar's open (later in the day on 5Min / 1Min); no or stale SPY candles |
| `open_positions` | every strategy's open positions plus unfilled buys | 0 | no risk snapshot |
| `strategy_open_positions` | the deciding strategy's open positions plus unfilled buys | 0 | no snapshot; the strategy isn't live, or has no budget (a 0 would read as "none") |
| `strategy_pnl_today` | the strategy's realized P/L today (signal's holding type) / its `effective_budget` | 0 | the same as above |
| `screened` | 1 for one of today's screener hits | 0 | never |
| `popular` | 1 for the popular fill; `screened` and `popular` both 0 = on the list only for a position | 0 | never |

The market ticker is `MARKET_TICKER = "SPY"` in `ml/features.py`, and its features are named after it, so changing it renames them (a major bump). The engine adds it to every time frame's existing request (not when the time frame has no tickers), never to a strategy's tickers or `data_health` unless the strategy lists it. When a fetch brings no SPY candles, one alert goes out for that time frame and one when they're back, after the sells (`docs/guides/engine.md`). A running strategy missing from the risk snapshot alerts the same way and saves no bot features.

**`strategy_pnl_today` is hidden from Claude's reader** (migration 016, a row filter on `signal_features`): it's a strategy's P/L over its budget, like the hidden `risk_decisions.strategy_daily_pnl`. The bot and the admin see it; the reader sees every other feature, and in `v_feature_missing_rates` it shows `strategy_pnl_today` as never saved (the filter applies inside views too).

**Adding one:** write its tests first in `tests/unit/test_ml_feature_values.py` (a known value from a small hand-made table, and no row with too few candles), then the function (a window is an argument, filled in with `partial`) and its `FEATURES` line in `ml/features.py`, then bump the version and pin it (section 3d). Say how many candles it reads: it gets exactly that many.

---

## 3f. The entry slot

Every **buy** passes through one spot just before its risk review. Whatever entry model sits there may stop the buy. **Sells never reach it**: they're reviewed and sent first, and the model is never asked about them, so even a slow model can't delay an exit.

```
strategy ─Signal─▶ build_features ─▶ signals step: sells reviewed + sent first
                                              │
                                              ▼ then, for each buy in BUY_ORDER:
                                      ml.screen_entry(signal, features, entry_model) ─Verdict─▶ risk + review ─▶ save ─▶ order
                                              │
                               ENTRY_MODEL picks the entry model, built once at startup
```

`ml.screen_entry` returns a `Verdict(passed, probability, model_version, error)`:

| Case | `passed` | `probability` | `model_version` saved | Skip code |
|---|---|---|---|---|
| `pass_all` (today) | True | None | `pass_all 1.0.0` | none |
| the entry model says yes | True | its guess | `<name> <version>` | none |
| the entry model says no | False | its guess | `<name> <version>` | `entry_model` (after `shadow`, so a shadow buy stays shadow first) |
| the model raises, or answers something that can't be saved | True | None | **NULL** | none; one alert, one when it scores a buy again |
| a buy on **bad candles** | never asked | None | NULL | `bad_data`, from the engine |
| a **sell** | never asked | None | NULL | none: sells are never blocked |

So a **buy** with an empty `model_version` means "the entry model failed", unless it was skipped as `bad_data`. The `model_version` and `probability` columns on `signals` are the entry model's. A rejected buy keeps its risk decision and doesn't hold back the next buy.

An entry model is any class in `ml.ENTRY_MODELS` with a `NAME`, a `VERSION` (together at most 20 characters, the column; **major** when it's retrained on other features or labels, **minor** when retrained on more of the same rows, **patch** for a bug fix around the model) and `predict(signal, features) -> (passed, probability)`, where `features` is the saved `{name: value}`. An answer that isn't `(True/False, a number from 0 to 1 or None)` counts as a failure. What it will predict: the probability that the buy's whole trade ends with `label_pnl > 0` (a classifier trained on `v_training_signals`, see `docs/guides/labels.md`). Because that label includes the exit, a change to how positions exit (new stop / target rules, an exit model) means retraining the entry model on labels made under the new exits.

**At startup** `app.check_app_settings` reads `ENTRY_MODEL` and builds that model once. An unknown name, a model whose constructor raises (its file is missing), or one without a text `NAME` and `VERSION` (both are saved each day as `entry_model_loaded`) falls back to `pass_all`: the problem goes to `bot_events` and one critical alert, and the bot runs on. The cycle gets the same model every tick (`CycleInputs.entry_model`).

**Alerts** go out in the cycle's last step (`entry_model_alerts`), after the sells. A cycle that scored no buy changes nothing, so a failing model is never called "working again" just because no buy came.

**Later:** ranking buys by probability (`BUY_ORDER`), a cut-off `MODEL_MIN_PROBABILITY` the owner sets, and a time limit on `predict` (a model that hangs would still freeze the loop after the sells) come with the first real entry model. The exit slot is its own design, after the live data plan.

---

## 4. Settings

| Setting | Where | Value | What it changes |
|---|---|---|---|
| `ENTRY_MODEL` | `config/constants.py` | `"pass_all"` | The entry model, a key of `ml.ENTRY_MODELS`; checked and built once at startup |
| `ENABLED_ASSET_CLASSES` | `config/constants.py` | `["stock"]` | Which asset classes' feature lists can be used |
| `FEATURE_VERSION` | `ml/features.py` | `"1.1.0"` | Saved on every signal; bumped by the rule in section 3d |
| `MARKET_TICKER` | `ml/features.py` | `"SPY"` | The market features' ticker; changing it renames them (a major bump) |

The windows (20 candles, 5 candles) are part of each feature's name and formula, not settings: changing one is a new feature.

---

## 5. What it saves

| Table / column | What | Rules |
|---|---|---|
| `signal_features` | one row per (signal, feature): `signal_id`, `name` (50), `value` FLOAT NOT NULL | append-only (`DENY UPDATE, DELETE`, 014); UNIQUE (signal_id, name) |
| `signals.feature_version` | `NVARCHAR(20)` NULL | NULL on rows saved before features existed, or when the builder crashed |

Long format (one row per feature) means a new feature needs no migration. Two views read it (migration 015 / `views.sql`):

- **`v_training_signals`**: one row per signal, one column per name in `FEATURE_NAMES` (missing = NULL), with the versions, the model's answer, the primary skip code and the label from `v_signal_labels` (`docs/guides/labels.md`). Strategy features (`strategy.*`) are left out. A test pins its feature columns to `FEATURE_NAMES`, so **a new feature needs this view updated** (and a new `FEATURE_VERSION`). It shows P/L, so Claude's reader can't read it.
- **`v_feature_missing_rates`**: per `feature_version` and feature name, how many signals were built, how many saved the feature and the share missing. The names are listed in the view, so a feature that is never saved shows 1.0 instead of nothing. Sells have no stop / target features by design, so those rates include them.

---

## 6. When things go wrong

Each cycle's problems go out in **one** alert, and its recoveries in another, **after** the signals were handled, so a slow Discord never delays a sell:

```
2 feature problems: gap on AAPL (momentum): ZeroDivisionError: ...; strategy.pattern on MSFT (momentum): TypeError: .... Each is left out of its signal's features.
Features work again: gap on AAPL (momentum).
```

| What | What happens |
|---|---|
| A shared feature raises or returns text | only that feature is left out |
| A strategy feature's value is bad | only that feature is left out |
| A strategy feature's name is bad | left out; all of a signal's bad names are one problem, `strategy.(names)`, so names that change every signal alert once |
| The strategy's features aren't a dict | `strategy.(features)`; the shared ones are saved |
| The builder itself has a bug (`the feature builder`) | the signal has **no** features and `feature_version` NULL |
| The calendar is too short for the features' candles | the fetch takes what the calendar has (`preferred`); features without enough candles save no row |
| A feature row can't be saved (a missing grant) | the whole signal save rolls back; `"signal_features"` goes into `failed_writes`, so buys are blocked until a feature row saves again; sells still go out, and one alert says so (`docs/guides/engine.md` section 6). |

Every problem counts as one error in the cycle's report. `FeatureWatch` remembers (feature, strategy, ticker): each alerts once, with its traceback in `signals.log`, and recovers when the **same** strategy and ticker tries that feature again without an error. It closes silently when the ticker leaves the strategy's list, when the strategy stops running, or when a **complete** build (`FeatureSet.complete`: every feature there is was tried) no longer has that feature, e.g. the strategy stopped sending it. If it comes back broken it alerts again, so a strategy that sends a broken feature only now and then alerts each time it returns. A cycle that loses its connection before this step records nothing, so it alerts next time. It shares its core (`engine.errors.StrategyFailures`) with `ErrorWatch`, so both open and close the same way.

---

## 7. Known limits

- **`gap` needs the previous session in 27 candles:** always on 15Min and longer intraday time frames, never on 1Day and longer (today's candle hasn't closed when a signal fires), but on 5Min only until about 11:40 and on 1Min until about 9:56, so there a missing `gap` mostly means "later in the day". Fine on the delayed plan (15Min minimum); a version from daily candles must replace it before smaller time frames run.
- **`relative_volume_20` ignores the time of day:** volume is always high near the open and close, so compare it together with `minutes_since_open`.
- **`time_of_day` and `minutes_since_open` move together** on a normal day (they differ only with an unusual open). A linear model should use one of them.
- **Candle-count windows count rows, not clock time:** a thin ticker with missing candles has a `return_20` that spans longer. `missing_candles_20` shows it.
- **If a feature save fails and the builder then breaks too,** nothing can clear `signal_features`, so buys stay blocked (sells don't) until the builder works or a restart.
- **`gap` on a thin ticker uses the first and last trades there are:** with no 9:30 candle, "today's open" is the first candle that traded.
- **The features' candles come in the same fetch:** if the longer request fails, that time frame's strategies skip until the next tick, so a signal sell can be one tick late.
- **A feature that's always missing doesn't alert:** `v_feature_missing_rates` shows it.
- **A feature must treat `inputs` as read-only.** Its candles are its own copy; the signal and the calendar are shared with the rest of the cycle.
- **An asset class with no feature list** (an options strategy) is a problem that closes silently, with no recovery alert. It can't happen yet: startup skips any asset class not in `ENABLED_ASSET_CLASSES`.
- **Daily features** (gap % and relative volume from daily candles, SPY's daily trend) come before any strategy under 15Min runs. `spy_day_return` has `gap`'s limit: 26 candles reach today's open on 15Min and longer; on 5Min / 1Min later in the day it has no row (never a shorter return under its name).
- **Strategy features are empty while every strategy is shadow:** `strategy_open_positions` and `strategy_pnl_today` have no rows, and `open_positions` is 0, until a strategy trades live. Exits happen only on live positions, so a future exit model always has them.
- **SPY is only as fresh as its last candle in this fetch:** a SPY candle older than the ticker's newest leaves the SPY features out instead of using stale numbers; a thin ticker that missed its newest candle still gets SPY's. A stale SPY isn't alerted, only a missing one; `v_feature_missing_rates` shows it.
- **SPY's candles aren't data-checked** (no `data_health` row unless a strategy lists it): a duplicate or bad SPY candle isn't graded. A NaN or infinite close gives no row.
- **The bot features are the snapshot from the start of the cycle:** two buys in one tick see the same `open_positions`; the second doesn't count the first.
- **A model's own files load only at startup:** a model retrained while the bot runs is used after the next restart.

---

## 8. Checking it

- `pytest tests/unit/test_ml_features.py tests/unit/test_ml_feature_values.py tests/unit/test_ml_feature_list.py tests/unit/test_engine_features.py tests/unit/test_ml_entry.py`
- `pytest tests/integration/test_watchlist_selection.py tests/integration/test_app_jobs.py` (the screened set)
- `pytest tests/integration/test_engine_features.py tests/integration/test_engine_saving.py tests/integration/test_append_only.py tests/integration/test_engine_model.py tests/integration/test_label_views.py` (SQL Express)
- Paper check (owner): after a session, shadow signals on dev have feature rows and `feature_version`:
  `read_db.py "SELECT TOP 20 s.signal_id, s.feature_version, f.[name], f.[value] FROM signals s JOIN signal_features f ON f.signal_id = s.signal_id ORDER BY s.signal_id DESC" --db dev`
- Paper check for the entry slot (owner): every buy from the session says who decided:
  `read_db.py "SELECT side, model_version, COUNT(signal_id) AS signals FROM signals WHERE generated_at > '<the session's date>' GROUP BY side, model_version" --db dev`
  (expect buys with `pass_all 1.0.0` and sells with NULL; a buy with NULL means the entry model failed and should have alerted).
- Paper check for 1.1.0 (owner, counts only): after a session, how many signals have each feature:
  `read_db.py "SELECT f.[name], COUNT(f.signal_id) AS signals FROM signal_features f JOIN signals s ON s.signal_id = f.signal_id WHERE s.feature_version = '1.1.0' GROUP BY f.[name]" --db dev`
  (expect no `strategy_open_positions` / `strategy_pnl_today` rows while every strategy is shadow, and `spy_*` rows on most signals; `v_feature_missing_rates` shows the same as rates).
