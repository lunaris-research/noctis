# How Noctis Labels Signals

A guide to the `labels` package and the label views: how each buy signal gets its outcome, so a model can learn which signals were worth taking. Examples come from `tests/unit/test_labels_walk.py`, `tests/integration/test_labels_labeler.py`, `test_label_views.py` and `test_app_labels.py`.

**Words used here:**

- **Label:** the known outcome of a past signal. Noctis keeps two parts: `label_pnl`, the profit or loss after costs, and `label`, 1 for a win (`label_pnl > 0`) and 0 otherwise. A model learns from rows of features plus their label.
- **Actual label:** from a real trade: a live buy's closed position (its profit from `v_position_pnl`, which follows corrected trades).
- **Simulated label:** from a trade that never happened: the labeler replays a shadow buy on the candles after it.
- **Shadow buy:** a buy from a strategy in `shadow` mode. It's saved, sized and reviewed like a live one, but no order goes out (primary skip code `shadow`).
- **Walk:** stepping through candles one at a time, oldest first, until the stop, the target or the close time is reached.

**Files:**

| File | Job |
|---|---|
| `labels/__init__.py` | The front door: `label_shadow_buys`, `label_alerts`, `LabelRun`, `skip_reason`, `simulate`, `SimulatedLabel`, `expired`, `walk`, `label_pnl`, `Exit`, `LABEL_VERSION`. |
| `labels/rules.py` | **The rules, pure**: `skip_reason` (can this buy ever be labeled?), `simulate` (its label and how the simulated trade ended, a `SimulatedLabel`, or None while it can't be known yet), `expired` (given up?). |
| `labels/walk.py` | **The walk** (pure: candles in, exit out) and `label_pnl`. Backtests will reuse it. |
| `labels/labeler.py` | `label_shadow_buys`: picks the buys, fetches each day's candles, applies the rules and writes; `label_alerts`: the run's failures as alerts, for the job to send. |
| `storage/labels.py` | `ShadowBuy`, `get_unlabeled_shadow_buys`, `save_label`, `save_label_status` (each writes once; `bot_role` can update only the label columns of `signals`, 015). |
| `data/candles.py` | `get_candles_between`: one request for a day's tickers, regular hours, closed candles only. |
| `app/jobs.py` | The `LABELS` job: after the audit, at the audit time and once at startup. |
| `sql/views.sql` | `v_signal_labels`, `v_training_signals` (and `v_feature_missing_rates`, see `docs/guides/ml.md`). |
| `sql/migrations/015_model_slot_labels.sql` | `signals.label_version`; the `entry_model` skip code. |
| `sql/migrations/018_label_exit.sql` | `signals.label_exit`: how a simulated trade ended (`stop_loss`, `take_profit`, `end_of_day`), only with a label; for the daily shadow summary. |
| `sql/migrations/024_powerbi_data.sql` | `signals.label_entry_price`, `label_exit_price`, `label_exit_at`, `label_quantity`: the simulated trade behind each label, all four or none, only with a label. |

The labeler lives in its own package, not in `ml/`, on purpose: everything in `ml/` runs at decision time and must never see the future, and the labeler's whole job is to look at candles **after** the signal. Keeping them apart means no feature can import code that reads future prices.

---

## 1. The big picture

```
                    ┌───────────── live strategy ─────────────┐
signal (buy) ──save─┤                                          ├──▶ v_signal_labels ──▶ v_training_signals
                    │  order ─▶ fills ─▶ position closes        │      label_source        one row per signal:
                    │                     realized_pnl ─────────┤      'actual'            features + label
                    │                                           │
                    └──────────── shadow strategy ──────────────┤
                       no order                                 │
                       after the close: labeler walks 1Min ─────┘      'simulated'
                       candles, writes signals.label_pnl once
```

- **Live buys:** nothing is stored. `v_signal_labels` reads the closed position (derived values live in views). An open position, a buy that never filled, and every sell have no label.
- **Shadow buys:** the labeler stores `label_pnl`, `label_exit` (how the simulated trade ended), the simulated trade (`label_entry_price`, `label_exit_price`, `label_exit_at` = the start of the exit candle in UTC, `label_quantity` = the shadow size or 1), `label_source = 'simulated'` and `label_version`, because candles can't be re-read from the database. With them a simulated trade has a return %, holding time and exit day. Labels saved before `LABEL_VERSION` 1.1.0 have no `label_exit`, and before 1.2.0 no trade columns. It writes once (`WHERE label_pnl IS NULL`) and never changes a label.
- **`v_signal_labels`** shows both kinds, one row per labeled buy. It shows P/L, so Claude's reader role can't read it.

---

## 2. The front door

Other code imports only from `labels`:

| Name | What it does | Called by |
|---|---|---|
| `label_shadow_buys(conn, data_client, calendar, now, *, profile, asset_classes, time_frame, cost_per_share, retry_days)` | Labels every shadow buy that can be labeled now; returns a `LabelRun` (what it labeled, skipped, gave up and why it stopped) | the `LABELS` job (`app/state.py`) |
| `label_alerts(run, watch)` | The run's failures as alerts, once per cause, and one when no cause is left | `app/jobs.py` |
| `walk(candles, *, time_frame, generated_at, stop, target, ...)`, `label_pnl(outcome, *, quantity, cost_per_share)`, `Exit` | The walk and the label (section 3a); pure, so backtests can reuse them | `labels/rules.py`, tests |
| `skip_reason`, `simulate`, `expired`, `SimulatedLabel` | The rules: can this buy ever be labeled, its label now, has it waited too long | `labels/labeler.py`, tests |
| `LABEL_VERSION` | Saved with every label (section 4) | `labels/labeler.py` |

---

## 3a. The walk

Example (`test_target_reached_first_exits_at_the_target`): a buy fires at 10:15:07 with stop 98.00 and target 104.00 (the 2% / 4% defaults around 100).

```
price
104.00 ┤ target ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┬─ ─ ─ ─      ◀ the 10:16 high reaches 104.20: exit at 104.00
       │                         ┃  │
100.00 ┤ entry ●━━━┓       ┏━━━━━┛
       │           ┃  ...  ┃
 98.00 ┤ stop  ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─
       └────────┬──────────┬──────────────────
              10:15      10:16
```

| What the walk finds | Exit price | `exit_reason` |
|---|---|---|
| a candle's high reaches the target | the target | `take_profit` |
| a candle's low reaches the stop | the stop | `stop_loss` |
| **both** in the same candle | the stop (cautious: we can't see which came first) | `stop_loss` |
| a candle **opens** past the stop (a gap down) | that open, worse than the stop | `stop_loss` |
| a candle **opens** past the target (a gap up) | that open, better than the target, like a limit order | `take_profit` |
| neither by the bot's end-of-day close time | the close of the candle ending at that time | `end_of_day` |
| the day isn't over yet and nothing was hit | no exit: wait for the next run | |
| no candle after the signal at all | no exit: wait, then give up | |

- **Entry** = the open of the 1-minute candle that **contains** `generated_at` (the cycle runs a few seconds into a minute, so "the next candle" would enter a minute late). A thin ticker with no trade that minute enters at the next candle that traded. Candles before the entry candle never count.
- **Only closed candles count:** a candle that hasn't ended by the data clock (`data_now`, so 15 minutes back on the delayed plan) isn't seen yet.
- **Close time** = the day's close from the calendar (half days right) minus `END_OF_DAY_CLOSE_MINUTES` for the buy's holding type, the same time the live bot sells day positions.

**The label:** `label_pnl = (exit − entry − 2 × LABEL_COST_PER_SHARE) × quantity`, rounded to 4 places. The cost is charged on the buy and the sell. The quantity is the size the risk sizer chose for the shadow buy (`risk_decisions.sized_quantity`), or 1 share when it chose 0 or no decision was saved. Example (`test_label_pnl_takes_the_cost_off_both_sides_per_share`): entry 100.00, exit 98.00, cost 0.01, 3 shares → `(98 − 100 − 0.02) × 3 = −6.06`.

A NaN or infinite price (a bad candle) raises instead of becoming a label.

---

## 3b. When it runs, and what each shadow buy can become

The `LABELS` job runs **once at startup** and **once after the close, at the audit time** (`AUDIT_MINUTES_AFTER_CLOSE`), right after the audit. It **never runs while the market is open** (a long run would delay the cycle and its end-of-day close; a startup at noon labels after the close) and **not before the strategies load** (every buy's asset class would be unknown). If a run stops (Alpaca's data API is down: unreachable, 429 or 5xx; or the database connection is lost), one alert goes out and the job tries again after `AUDIT_RETRY_MINUTES`, not every tick; one alert when it works again.

Each run takes every live shadow buy with no label that wasn't skipped or given up, groups them by New York trading day, and fetches **one** candle request per day for all of that day's tickers.

| A shadow buy… | becomes | recorded |
|---|---|---|
| with an exit | **labeled** (written once, committed on its own) | `signals.label_*` |
| whose day isn't done, or whose candles aren't in yet | **waiting**: tried again next run | nothing |
| from a strategy the bot didn't load (asset class unknown) | **waiting** | nothing |
| still without a label after `LABEL_RETRY_DAYS` | **given up**, never tried again | `label_status = 'given_up'` + a `bot_events` record `shadow_label_given_up` |
| with no exit rule for its holding type (swing today) | **skipped**, never tried again | `label_status = 'skipped'` + a `bot_events` record `shadow_label_skipped` |
| from a strategy that isn't a stock strategy (options) | **skipped** | `label_status = 'skipped'` |
| fired at or after the close time (no candle left) | **skipped** | `label_status = 'skipped'` |
| whose candles can't be read (a NaN, a missing column), whose save is refused (not a lost connection), or whose day's candle request Alpaca refuses (a 4xx) or sends back unreadable | rolled back, counted, tried again next run; given up after `LABEL_RETRY_DAYS`. The other buys (and days) go on | one alert per cause naming the buys, one when the cause is gone (`label_alerts`, sent by the job); then given up |

A buy's state lives on its own row: labeled (`label_pnl`), skipped or given up (`label_status`), or neither (still waiting); a CHECK makes sure it's never two. The labeler picks the rows with neither, so a skipped or given-up buy is never picked twice, and the status is written in the same commit as its `bot_events` record (the reason, for people; nothing reads it back). **Swing:** when swing gets an end-of-day rule, new swing buys label automatically; the ones already skipped stay skipped.

---

## 4. Settings

| Setting | Where | Value | Meaning |
|---|---|---|---|
| `LABEL_TIME_FRAME` | `constants.py` | `"1Min"` | the candles walked; finer candles make "stop and target in one candle" rare. Intraday or built only. Not held to the plan's `min_time_frame_minutes`: the labeler reads past candles after the close, when the delayed plan's lag is over |
| `LABEL_COST_PER_SHARE` | `constants.py` | `0.01` | placeholder slippage per share, charged on each side |
| `LABEL_RETRY_DAYS` | `constants.py` | `3` | how long a buy waits for its exit before it's given up |
| `LABEL_VERSION` | `labels/walk.py` | `"1.2.0"` | saved with every label; change it with any rule in section 3a: **major** for a rule that changes labels (entry price, stop / target order, cost per share, the exit time), **minor** for something new saved beside them (1.1.0: `label_exit`; 1.2.0: the trade columns), **patch** for a bug fix (`docs/code_style.md`, "Versions") |
| `END_OF_DAY_CLOSE_MINUTES` | `constants.py` | `{"day": 10}` | the close time, by holding type; a holding type missing here is skipped |

The three `LABEL_*` settings are checked at startup (`docs/guides/app.md` section 3a): a bad or missing one falls back to the value shown and is alerted, and the `LABELS` job passes the checked values in. **Changing `LABEL_COST_PER_SHARE` or `LABEL_TIME_FRAME` is a major `LABEL_VERSION` bump; move its fallback in `app/settings_check.py` `FALLBACKS` with it,** so a later bad edit falls back to the value the version means.

---

## 5. What it saves

The labeler writes **only** the label columns of `signals`, each once (`bot_role` can update no other column):

| Column | Written when |
|---|---|
| `label_pnl`, `label_exit`, `label_entry_price`, `label_exit_price`, `label_exit_at`, `label_quantity`, `label_source = 'simulated'`, `label_version` | A shadow buy gets its label |
| `label_status` (`skipped`, `given_up`) | A shadow buy can never be labeled, with a `bot_events` row (`shadow_label_skipped`, `shadow_label_given_up`) |

Live buys store nothing: their labels come from closed positions, through `v_signal_labels` (section 1).

### The training table

`v_training_signals` is what a model will be trained on: one row per signal with its versions (`strategy_version`, `feature_version`, `model_version`), the model's `probability`, `taken`, the primary `skip_reason`, one column per feature, and `label_pnl`, `label`, `label_source`, `label_version`. See `docs/guides/ml.md` section 5.

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| Alpaca's data API is down (unreachable, 429, 5xx) or the database connection is lost | The run stops; the job tries again after `AUDIT_RETRY_MINUTES`, not every tick | health, once, and once when it works again | A run works |
| One buy's candles can't be read, its save is refused, or its day's request is refused or unreadable | That buy is rolled back and tried again next run; the others go on; given up after `LABEL_RETRY_DAYS` | health, once per cause naming the buys, once when no cause is left (each cause that ends is in `signals.log`) | The cause is gone, or the buy is given up |
| A NaN or infinite price | The walk raises instead of making a label; handled as an unreadable candle above | as above | as above |
| The strategies haven't loaded | The job doesn't run (every buy's asset class would be unknown) | none | The strategies load |

The full list of what a shadow buy can become is the table in section 3b. A run never changes a label already written.

---

## 7. Known limits

- **The entry candle's high and low include the few seconds before the decision.** A stop or target reached in those seconds counts. Rare on 1-minute candles.
- **Both stop and target in one candle count as the stop,** so simulated labels lean slightly toward losses.
- **A stop fills at the stop** (or the gap's open): slippage past it is only the flat `LABEL_COST_PER_SHARE`.
- **Shadow buys exit only by stop, target or the close time.** A shadow strategy holds no positions, so its sell signals are never simulated.
- **Actual and simulated labels differ slightly:** `realized_pnl` comes from real fills (their slippage included, no extra cost), simulated ones subtract `LABEL_COST_PER_SHARE`.
- **A halted ticker** with no candles after the halt exits `end_of_day` at the last candle before the close time, which may be hours earlier.
- **The label watch is empty after a restart:** a cause still failing alerts once more.
- **A shadow buy that also failed an order check** (`too_late_to_buy`, `not_tradable`, `stale_price`, `zero_quantity` as a second skip reason) is still labeled, as if it had been entered: the label measures the **signal**, not whether the live bot could have taken it. Training can filter on the skip reasons (`signal_skip_reasons`).
- **A shadow buy on bad candles is never labeled:** its first skip reason is `bad_data`, not `shadow`, so the labeler doesn't pick it up. A label from wrong candles would teach a model the wrong thing.
- **A buy given up or skipped sends no message** of its own; the `bot_events` rows and the log have it.
- **A NaN high or low** in a candle is compared as false, so a stop or target in that candle is missed.

---

## 8. Checking it

- `pytest tests/unit/test_labels_walk.py`
- `pytest tests/integration/test_labels_labeler.py tests/integration/test_label_views.py tests/integration/test_app_labels.py` (SQL Express)
- Paper check (owner, counts only, after a session's close on dev):
  - shadow buys by label state: `read_db.py "SELECT s.label_source, s.label_version, s.label_status, COUNT(s.signal_id) AS buys FROM signals s JOIN skip_reasons r ON r.skip_reason_id = s.primary_skip_reason_id WHERE s.side = 'buy' AND r.code = 'shadow' GROUP BY s.label_source, s.label_version, s.label_status" --db dev` (expect `simulated` / `1.2.0` for the day's buys; `skipped` / `given_up` for the ones taken off the list; all NULL only for buys still waiting)
