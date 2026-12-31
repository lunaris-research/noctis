# How Noctis Decides Risk

A guide to the risk module: how many shares a signal may buy, every rule that can stop it, the halts that lock for the day, and what gets saved for later analysis. The examples use the real settings on a made-up $250 budget; every account number is made up.

**Words used here:**

- **Equity:** what the account is worth right now: cash plus open positions at today's price.
- **Budget:** the most money a strategy may have in positions at once, set by the owner (`strategies.budget`).
- **Slot:** the money one buy gets: a fixed part of the budget.
- **Guardrail:** one rule that can stop a buy (never a sell). Each failed one saves a skip code.
- **Realized P/L:** profit or loss on positions that have closed.
- **Halt:** a guardrail that trips and stays on (a lock) until something specific lifts it.
- **Drawdown:** how far the running total of realized P/L has fallen below its highest point.

**Files:**

| File | Job |
|---|---|
| `risk/__init__.py` | The front door. Other code imports only from `risk`. |
| `risk/snapshot.py` | `build_context`: reads Alpaca and the database once per cycle and works out every halt. |
| `risk/records.py` | The only risk code that writes: `record_risk_events` (lock rows + alerts) and `save_risk_decision`. |
| `risk/manager.py` | `decide`: sizes a buy and runs the guardrails in priority order; sells skip them and go through `decide_sell(mode, held, broker)`, the one sell rule (also used by the engine's sells without a snapshot). |
| `risk/guardrails.py` | One function per rule. Each returns a skip code or `None`. |
| `risk/sizers.py` | `FixedBudgetSizer`: how many shares one slot buys. |
| `risk/parameters.py` | Tunable settings: their provider (static now, a model later) and their bounds. |
| `risk/context.py` | The snapshot's shape (`RiskContext`, `StrategyState`, ...). |
| `storage/risk.py` | Every SQL statement risk runs. |
| `config/constants.py` | Every limit in this guide. |

---

## 1. The big picture

Every cycle, the engine runs (`docs/guides/engine.md`):

```
 1. build_context(conn, broker, now, trading_mode)      reads Alpaca (2 calls) + the database
        → a RiskContext: the snapshot of everything risk knows right now, with every halt worked out
 2. record_risk_events(conn, context)                   saves a row + sends one alert per state that just started
 3. for each signal:  decide(request, context)          → a Decision: how many shares, or why none
 4.                   save_risk_decision(...)           saves what risk knew, next to the signal
```

**Nothing lives in memory between cycles.** A restart runs the same four steps and ends up in the same state, because every halt is read back from the database.

**If step 1 fails** (Alpaca or the database doesn't answer), it raises `RiskStateUnavailable`: no buys this cycle, the bracket stops at Alpaca keep protecting open positions, and the next cycle tries again.

---

## 2. The front door

Other code imports only from `risk`:

| Name | What it does | Called by |
|---|---|---|
| `build_context(conn, broker, now, trading_mode, failed_writes=...)` | Reads Alpaca and the database once and returns the cycle's `RiskContext`, every halt worked out; raises `RiskStateUnavailable` when it can't | `engine/cycle.py` |
| `record_risk_events(conn, context)` | Saves a `bot_events` row and sends one alert for each state that just started (section 3g) | `engine/cycle.py` |
| `decide(request, context)` | Sizes a buy and runs every guardrail; returns a `Decision` (quantity and skip codes) | `order_review/review.py` |
| `decide_sell(mode, held, broker)` | The one sell rule: the smaller of the database's shares and Alpaca's, or a skip | `engine/orders.py` |
| `save_risk_decision(...)` | Saves what risk knew when it decided one signal (section 5) | `engine/saving.py` |
| `limits_in_effect(trading_mode)` | The limits in effect as a plain dict (a copy), saved as the `risk_limits` row each trading day (section 5) | `app/jobs.py` |
| `RiskRequest`, `Decision`, `RiskContext` and its parts | The shapes going in and out | the engine and `order_review` |

A buy goes through `decide` only by way of `order_review.review_order`, which adds the pre-order checks (`docs/guides/order_review.md`). Risk never fetches its own data: everything it needs is in the `RiskContext` the cycle built.

---

## 3a. A real snapshot

`python scripts/tools/risk_snapshot_check.py` builds one from the paper account and prints it, writing nothing:

```
Risk snapshot at 2026-11-06 18:42:01 UTC
  equity used (capped): $1,000.00   start of day (capped): $1,000.00
  today's change at Alpaca: $+0.00   buying power: $100,000.00
  kill switch: off   live budgets scaled to: 100%
  open positions: 0   exits today: 0   Alpaca holds: nothing

  Strategies:
    manual [off]: budget $0.00, effective $0.00, trading $0.00, today {}, drawdown $0.00
    unknown [off]: budget $0.00, effective $0.00, trading $0.00, today {}, drawdown $0.00
    paper_check [off]: budget $0.00, effective $0.00, trading $0.00, today {}, drawdown $1.00

  No new events this cycle.
```

| Line | Where it comes from |
|---|---|
| equity used | Alpaca's `equity` ($25,000.00), capped at `RISK_EQUITY_CAP` ($1,000 on paper, none on live), so paper behaves like the small live account |
| start of day | Alpaca's `last_equity` (yesterday's close), capped the same way: the kill switch's base |
| today's change | `equity - last_equity`, real dollars, not capped |
| buying power | Alpaca's number: 4x equity, because Alpaca lends intraday. Risk never sizes from it (`MAX_LEVERAGE = 1.0`) |
| budget / effective / trading | the admin's `strategies.budget` / after losses and scale-down (section 3c) / what the sizer uses (`SHADOW_BUDGET` in shadow) |
| today | realized P/L today per holding type, from `v_strategy_daily_pnl` |
| drawdown | how far below its peak since the budget was set (section 3e); `paper_check` is $1.00 down from its paper tests, but it's `off`, so no rule looks at it |

---

## 3b. Sizing: how many shares

`shares = floor(trading budget × position_fraction / price)`. `position_fraction` is 20%, so every buy gets the same **slot**: $50 on a $250 budget.

| Price | Shares | Spent |
|---|---|---|
| $10 | 5 | $50 |
| $30 | 1 | $30 |
| $70 | 0 → skipped with `zero_quantity` | $0 |

A `zero_quantity` skip writes one `trades.log` line saying why:

```
zero_quantity: momentum AAPL costs $70.00 a share, more than its slot of $50.00 (budget $250.00, buying power $4000.00)
```

---

## 3c. The effective budget

`strategies.budget` is the **most** a strategy may use. Two things shrink it, every cycle, never stored:

- **Losses since the budget was set** (profits never grow it): lose $20 on $250 → $230.
- **Scale-down to the account:** if the live budgets add up to more than `equity × MAX_LEVERAGE`, all of them are multiplied by the same factor. $250 + $1,000 of live budgets on a $1,000 account → × 0.8, so $250 becomes $200. One critical alert when it starts, one message when it stops. It doesn't lock: it follows the account up and down. The scale-down itself is worked out in the cycle's risk snapshot, so it starts at the open. To warn you sooner, the app's `budget_fit` job runs the same sum (`risk.budget_fit`) every tick, market open or not, whenever the live budgets differ from its last check (a budget or mode change, or a start): a critical message each time a change leaves them over, with the scale rounded down ("The live budgets add up to more than the account allows, so each is scaled down to 80%. Lower a budget to stop it."; the totals are in `health.log`), and one when they fit again (or no strategy is live any more). It saves no row and blocks nothing. A drop in equity alone doesn't trigger it; the open's scale-down covers that.

`effective budget = min(budget + losses since set, budget × scale factor)`, never below 0.

---

## 3d. The guardrails, in priority order

Every buy runs **all** of them; every failure is saved, and the first one is the **primary skip reason** (`failed_checks[0]`). The order is the priority: broadest cause first.

| # | Check | Skip code | Blocks a buy when |
|---|---|---|---|
| 1 | `check_mode` | `shadow` / `strategy_off` | the strategy isn't `live` |
| 2 | `check_kill_switch` | `kill_switch` | the account's kill switch is on today (section 3f) |
| 3 | `check_database_write` | `database_write_failed` | one of the bot's own saves (signal, its features, risk decision, order review, order record) is failing; it clears only when that same save works again, for the order record (`orders`) also when the cycle's orders probe can insert one, and for saved orders that may not match Alpaca (`order_answers`) only once they match (`docs/guides/engine.md` section 6) (`RiskContext.failed_writes`: `build_context(..., failed_writes=...)` copies the cycle's `CycleState.failed_writes`, so a save that fails mid-cycle counts from the next snapshot) |
| 4 | `check_audit_mismatch` | `audit_mismatch` | this ticker's shares at Alpaca and in the database differ this cycle (`docs/guides/reconciliation.md`) |
| 5 | `check_audit_failure` | `audit_failure` | an end-of-day audit failure on this ticker is still open (`docs/guides/audit.md`) |
| 6 | `check_drawdown` | `drawdown_limit` | the strategy is paused for a drawdown (section 3e) |
| 7 | `check_daily_halt` | `daily_halt` | the strategy hit today's limit for the signal's holding type (section 3e) |
| 8 | `check_leverage` | `max_leverage` | all open positions + this buy > equity × 1.0 |
| 9 | `check_buying_power` | `buying_power` | the buy costs more than Alpaca's buying power, less the buys already approved this cycle |
| 10 | `check_budget` | `budget_exhausted` | the strategy's positions + this buy > its trading budget |
| 11 | `check_max_positions` | `max_positions` | the account already holds 10 positions |
| 12 | `check_ticker_exposure` | `max_per_ticker` | more than 15% of equity would be in one ticker |
| 13 | `check_positions_per_ticker` | `max_positions_per_ticker` | the strategy already holds 2 positions in this ticker |
| 14 | `check_cooldown` | `cooldown` | still waiting after the last exit from this ticker (2 candles after a stop-loss) |
| 15 | `check_quantity` | `zero_quantity` | one share costs more than the slot |
| 16 | `check_order_size` | `max_order_size` | one order is over 20% of equity (a bug catcher) |

**Sells never run the guardrails.** No halt can trap a position. A sell is capped at `min(shares the strategy holds in the database, shares Alpaca holds)`, so it can never sell short. If Alpaca shows a short (fewer than 0 shares), the sell is skipped as `nothing_to_sell`, never a negative quantity. A sell isn't sized, so its `RiskRequest` may have no price (`None`, from a sell signal with no usable entry price); a buy without one raises `ValueError`.

---

## 3e. The two strategy brakes

Both stop a strategy's buys; they differ in what they look at and who lets it trade again.

| | Daily halt | Drawdown limit |
|---|---|---|
| Looks at | today's closed trades | every closed trade since the budget was set |
| Trips at | -3% or +10% of the trading budget (day trades) | 5% of the budget below its **peak** |
| On $250 | about -$7.50 / +$25 | $12.50 below the peak |
| Lifted by | nobody: tomorrow is a new day | **you**, by changing the budget |
| Catches | one bad day | a slow slide: the strategy may have stopped working |
| Alert | `health` (look today) | `critical` |

**Realized P/L** means profit or loss on positions that have **closed**. Open positions don't count toward either brake (their bracket stops limit them); they do count toward the kill switch.

**Peak** = the highest the running total of realized P/L has been since the budget was set (never below $0, the starting point). **Drawdown** = peak − running total now.

Example on $250:

| Day | Today's P/L | Running total | Peak | Below peak | What happens |
|---|---|---|---|---|---|
| Mon | +$10 | +$10 | +$10 | $0 | trades normally |
| Tue | -$7.50 | +$2.50 | +$10 | $7.50 | **daily halt** for the rest of Tuesday |
| Wed | -$3 | -$0.50 | +$10 | $10.50 | trades normally |
| Thu | -$2 | -$2.50 | +$10 | $12.50 | **drawdown limit**: paused until you review it |

**Why the daily loss limit (3%) must stay below the drawdown limit (5%):** the drop from the peak is always at least today's loss, so at equal values the drawdown limit would trip on every bad day. A test (`test_daily_loss_limits_stay_below_drawdown_minimum`) fails if a config change ever breaks this, and the drawdown limit's lowest allowed value is 4% so a model can't break it either.

**Small detail:** the daily halt is a % of the *effective* budget, which today's losses also shrink. On a fresh $250 budget, a -$7.50 day makes the effective budget $242.50, so the halt actually trips at about -$7.28.

### Lifting a drawdown pause

Review the strategy first. Then change its budget; the trigger moves `budget_set_at` forward, the losses stop counting and the pause lifts on the next cycle:

```sql
UPDATE strategies SET budget = 200 WHERE strategy = 'momentum';
```

The trigger only fires when the budget **actually changes**. To keep the same budget, change it by a cent and back (two `budget_changed` rows, both fine):

```sql
UPDATE strategies SET budget = budget + 0.01 WHERE strategy = 'momentum';
UPDATE strategies SET budget = budget - 0.01 WHERE strategy = 'momentum';
```

---

## 3f. The kill switch

Account-wide: if the account is down **5% of the capped starting equity** today, every buy from every strategy stops until tomorrow, with a critical alert.

| Account | Starting equity used | Trips at a loss of |
|---|---|---|
| Live, $2,000 | $2,000 | $100 |
| Paper, $25,000 | $1,000 (capped) | $50 |

It uses **Alpaca's numbers** (`equity` vs `last_equity`), so it sees open positions at today's price, every strategy and manual trades at once. A gap down through a stop shows up on the next cycle, before the position is even closed. Two $250 strategies can only lose $7.50 each before their daily halts stop them ($15), so the kill switch only trips when something goes beyond normal losing.

It **only stops buys**. Open positions keep their bracket stops and sells keep running.

---

## 3g. Locks: why a halt stays on

The numbers can recover during the day (a bounce lifts equity, a winning close lifts today's P/L). Without a lock, a halt would switch itself off before anyone knew why it tripped. So when a halt trips, `record_risk_events` writes a `bot_events` row, and every later cycle treats that row as "on":

| State | Row | Counts while | Undone by |
|---|---|---|---|
| Kill switch | `kill_switch` | it's from today (New York date) | the next trading day |
| Daily halt | `daily_halt_day` (per strategy) | it's from today | the next trading day |
| Drawdown limit | `drawdown_limit` (per strategy) | it's after the strategy's `budget_set_at` | you changing the budget |
| Scale-down | `scale_down_started` / `_stopped` | not a lock: the newest row only stops repeat alerts | the account recovering |
| Budget full | `budget_full` / `budget_room` | not a lock: the newest row only stops repeat alerts | a position closing |

The row also means **one alert, not one per cycle**: once it exists, nothing writes another. Alerts go out only **after** the rows are committed.

**Budget full** is on when less than one full slot of room is left ($40 of room with a $50 slot). The alert says "most buys will be skipped" on purpose: `check_budget` checks the real order, so a cheap stock that still fits (1 share at $30) can still buy. Only the alert is approximate; every skip keeps its exact reason code.

Halts apply to **live** strategies with a budget only. A shadow strategy trades no real money, so it's never halted.

---

## 3h. Tunable parameters and their bounds

Some settings are **tunable**: a model may propose them later (switched on by a setting). Today they're static values from `RISK_PARAMETERS`:

| Parameter | Value | Min | Max | Max change per day |
|---|---|---|---|---|
| `position_fraction` | 20% | 5% | 25% | 5 points |
| `drawdown_limit` | 5% | 4% | 10% | 1 point |
| `cooldown_stop_loss` | 2 candles | 0 | 8 | 2 |
| `cooldown_signal` / `cooldown_take_profit` | 0 | 0 | 8 | 2 |

Whatever a provider proposes goes through two bounds:

1. **Clamp** to min / max: the worst case. 0.9 becomes 0.25 ($62.50 on $250).
2. **Rate limit** from the **last value used before today**: how fast it can get there. A broken model that proposes 5% every cycle moves 20% → 15% today and no further, however many cycles run.

If a provider crashes or returns something that isn't a number, the static value is used and the decision is marked `fell_back`. The guardrails themselves (kill switch, daily halt, sanity limits) are never tunable: a model never sets its own limits.

**Rule:** no model provider is switched on for a strategy before it has saved decisions. The rate limit reads "the last value used" from saved decisions, so without them there's nothing to compare against and only the clamp applies.

---

## 4. Settings

Every value is in `config/constants.py`, except the tunable ones (section 3h), which are in `RISK_PARAMETERS` there.

| Setting | Value | What it changes |
|---|---|---|
| `POSITION_SIZER` | `"fixed_budget"` | Which sizer `decide` uses (`risk/sizers.py`, `SIZERS`) |
| `SHADOW_BUDGET` | `250` | The trading budget a shadow strategy is sized with |
| `RISK_EQUITY_CAP` | paper `1000`, live none | The most equity risk sizes from, by trading mode |
| `MAX_LEVERAGE` | `1.0` | Open positions plus the buy may not pass equity × this |
| `MAX_OPEN_POSITIONS` | `10` | Positions the whole account may hold |
| `MAX_POSITIONS_PER_TICKER` | `2` | Positions one strategy may hold in one ticker |
| `MAX_TICKER_FRACTION` | `0.15` | The most of equity in one ticker |
| `MAX_ORDER_FRACTION` | `0.20` | The largest single order, as a part of equity |
| `DAILY_HALT_LIMITS` | `day`: loss `0.03`, profit `0.10` | The daily halt, by holding type (section 3e) |
| `KILL_SWITCH_FRACTION` | `0.05` | The account's daily loss that stops every buy (section 3f) |

`GUARDRAILS` in `risk/manager.py` lists the guardrails for each holding type, in priority order.

---

## 5. What it saves

Risk throws its snapshot away every cycle, so `save_risk_decision` keeps what risk knew at the moment it decided each signal. These columns are the **features** (inputs a model learns from) of a future risk model; the **outcome** (what happened to the trade) is in `trades` / `positions`.

`risk_decisions`, one row per signal:

| Columns | Example | Meaning |
|---|---|---|
| `sizer`, `sized_quantity` | `fixed_budget:1.0.0`, 4 | which sizer, what it wanted before the guardrails |
| `equity`, `buying_power`, `trading_budget` | 1000, 4000, 245.50 | the money picture |
| `account_exposure`, `strategy_exposure`, `ticker_exposure` | 0, 0, 0 | money already in positions |
| `open_positions`, `shares_held`, `broker_shares` | 0, 0, 0 | position counts |
| `strategy_daily_pnl`, `strategy_drawdown` (008) | -4.50, 0 | the strategy brakes' inputs |
| `account_daily_change`, `start_equity` (008) | -10.00, 1000 | the kill switch's inputs |

All in **dollars**, so any % can be worked out later (`strategy_daily_pnl / trading_budget` is the daily halt %), and old rows can be measured against new limits.

`risk_decision_parameters`, one row per parameter used: `position_fraction` always, plus `drawdown_limit` (live strategies) and `cooldown_<reason>` (after an exit from that ticker today), each with what was proposed, what was used, and whether it was clamped, rate limited or fell back.

The decision's time is its signal's `generated_at`.

**The limits in effect**, each trading day (and again after a restart): a `risk_limits` row in `bot_events` whose details are `limits_in_effect(trading_mode)` as JSON. It has the hard limits (`max_leverage`, `max_open_positions`, `max_positions_per_ticker`, `max_ticker_fraction`, `max_order_fraction`, `daily_halt_limits`, `kill_switch_fraction`, `shadow_budget`), the trading mode's `risk_equity_cap`, and `risk_parameters` (each tunable one's provider, value, bounds and daily change). A headroom chart uses the newest row of each day; a restart can add a second one, and a limit changes only with a restart. Each row's top-level limits:

```sql
SELECT e.occurred_at, j.[key] AS limit_name, j.value
FROM bot_events e
CROSS APPLY OPENJSON(e.details) j
WHERE e.event_type = 'risk_limits' AND j.type <> 5;  -- 5 = object: daily_halt_limits and risk_parameters need a second OPENJSON
```

### Example analysis queries (SQL practice)

```sql
-- Every halt and kill switch, newest first
SELECT e.occurred_at, e.event_type, s.strategy, e.details
FROM bot_events e
LEFT JOIN strategies s ON s.strategy_id = e.strategy_id
WHERE e.event_type IN ('kill_switch', 'daily_halt_day', 'drawdown_limit', 'scale_down_started')
ORDER BY e.occurred_at DESC;

-- Each strategy's running P/L and drawdown since its budget was set (the drawdown limit's view)
WITH closed AS (
    SELECT s.strategy, p.closed_at, r.realized_pnl,
           SUM(r.realized_pnl) OVER (PARTITION BY p.strategy_id ORDER BY p.closed_at, p.position_id
                                     ROWS UNBOUNDED PRECEDING) AS running_pnl
    FROM positions p
    JOIN v_position_pnl r ON r.position_id = p.position_id
    JOIN strategies s ON s.strategy_id = p.strategy_id
    WHERE p.closed_at >= s.budget_set_at
)
SELECT strategy, closed_at, realized_pnl, running_pnl,
       MAX(running_pnl) OVER (PARTITION BY strategy ORDER BY closed_at
                              ROWS UNBOUNDED PRECEDING) - running_pnl AS below_peak
FROM closed
ORDER BY strategy, closed_at;

-- How often each guardrail blocked a buy, per strategy
SELECT s.strategy, r.code, COUNT(DISTINCT ssr.signal_id) AS signals
FROM signal_skip_reasons ssr
JOIN skip_reasons r ON r.skip_reason_id = ssr.skip_reason_id
JOIN signals sg ON sg.signal_id = ssr.signal_id
JOIN strategies s ON s.strategy_id = sg.strategy_id
GROUP BY s.strategy, r.code
ORDER BY s.strategy, signals DESC;
```

The second query has a small trap worth spotting: its `below_peak` ignores that the peak is never below $0. Try fixing it (hint: `CASE` or a comparison with 0).

The lock rows `record_risk_events` writes to `bot_events` are in section 3g.

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| The snapshot can't be built (Alpaca or the database doesn't answer) | `build_context` raises `RiskStateUnavailable`: no buys this cycle; exits and sells still run, and the bracket stops at Alpaca keep protecting open positions | `critical`, once when it starts and once when it recovers (sent by the engine) | A later cycle builds the snapshot |
| One of the bot's own saves is failing | Every buy is skipped as `database_write_failed` (section 3d) | `critical`, once when it starts and once when it works again (`docs/guides/engine.md` section 6) | That save works again |
| A tunable parameter's provider crashes or returns something that isn't a number | The static value is used and the decision is marked `fell_back` | none | The provider answers again |
| A buy arrives with no price | `RiskRequest` raises `ValueError` (a sell needs no price) | as any bug in the cycle | the bug is fixed |
| A holding type with no guardrail list | `decide` raises | as any bug in the cycle | the holding type gets its list in `GUARDRAILS` |

A halt or lock is never lost in a restart: every one is read back from `bot_events` (section 3g). Alerts go out only after their rows are committed, so a failed commit can't send an alert for a lock that doesn't exist.

---

## 7. Known limits

- **A deposit or withdrawal during the day moves `equity`**, so the kill switch counts it: a withdrawal looks like a loss. Rare, and you'd know you did it.
- **Budget full is approximate** (section 3g): the alert can say "paused" while a small order still fits. Watch it in the paper run; if it confuses, the alert can switch to firing on an actual `budget_exhausted` skip.
- **Re-setting a budget to the same value does nothing** (the trigger needs a change): change it by a cent and back (section 3e).
- **The daily halt trips slightly early** after losses since the budget was set, because it's a % of the effective budget (section 3e).
- **`risk_decisions` fills once a strategy runs**: every reviewed signal saves one (shadow ones too). Until a strategy has run, the rate limit has no history and only the clamp applies (harmless with static values).
- **A failing `"orders"` write clears only when an order row saves again**; while it's failing every buy is blocked, so a signal sell or an exit sweep sell clears it (or a restart, which empties the in-memory set), or the cycle's orders probe, unless the probe has stopped because `orders` failed again after its last clear (one critical alert says so; then only a real order saved in full or a restart clears it). One alert says so when it starts and one when it clears; see `docs/guides/engine.md` section 6.
- **Swing rules** (overnight exposure limit, swing halt limits) come later; `DAILY_HALT_LIMITS` only has `day`, and a test fails if a holding type is enabled without limits.

---

## 8. Checking it

- `python -m pytest tests/unit/test_risk_contract.py`: the front door's contract (any future redesign must pass these unchanged).
- `tests/integration/test_risk_snapshot.py`: every halt, lock and alert against a real database (`noctis_test`).
- `python scripts/tools/risk_snapshot_check.py`: a real snapshot from the paper account, read-only, any time.
