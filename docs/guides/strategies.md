# How Noctis Strategies Work

A guide to the Strategy base class: what a strategy declares, how `check_settings` decides whether it can run, and how the bot works out how many candles a strategy needs. Real messages and numbers in the examples come from `tests/unit/test_strategy_base.py` and `tests/unit/test_indicators.py`.

**Words used here:**

- **Strategy:** a set of rules that reads closed candles and says buy, sell or nothing. It only decides: no database, no orders, no clock.
- **Signal:** a strategy's answer for one ticker: buy or sell, with its entry price, stop and target.
- **Indicator:** a number worked out from candles, such as a moving average (EMA) or RSI.
- **Lookback window:** how many closed candles a strategy gets each cycle.
- **Seed:** the starting guess an EMA or RSI begins from; it fades with every candle (section 3b).
- **Mode:** `off`, `shadow` or `live`, set by you in the `strategies` table.

**Files:**

| File | Job |
|---|---|
| `strategies/__init__.py` | The front door. The rest of the bot imports only from here. |
| `strategies/base.py` | `Strategy`: the base class and `check_settings`. |
| `strategies/momentum.py` | `Momentum`: the example strategy (section 3e). |
| `strategies/signals.py` | `Signal`: what a strategy returns. |
| `strategies/registry.py` | `check_classes`, `check_strategies`, `load_strategies`, `skip_alert`: startup (section 3c) and the pre-deploy check (section 3d). |
| `scripts/tools/predeploy_check.py` | The pre-deploy check (section 3d). |
| `storage/strategies.py`, `storage/events.py` | Database reads and writes for startup. |
| `patterns/patterns.py` | The chart patterns `Momentum` trades (`docs/guides/patterns.md`). |
| `indicators/indicators.py` | `candles_needed` (`docs/guides/indicators.md`). |
| `config/constants.py` | The settings in section 4. |

---

## 1. The big picture

```
 a strategy class (e.g. RSI 14 on 15Min)
   │  declares its settings: NAME, TIME_FRAME, INDICATORS, LOOKBACK_WINDOW, ...
   ▼
 ┌──────────────────────────────────────────────┐
 │ startup                                      │
 │   check_settings(profile)                    │
 │     ok      → register / compare with its    │
 │               strategies row (section 3c)    │
 │     problem → skip this strategy only,       │
 │               bot_events row + Discord alert │
 └──────────────────┬───────────────────────────┘
                    ▼
 every cycle: get_candles(LOOKBACK_WINDOW candles) → generate_signal(ticker, candles, position)
                    ▼
            Signal or None  →  engine adds quantity, time, source ...  →  risk → order
```

A failed check never stops the bot. Only that one strategy sits out until you fix it, because you're not home at startup to fix a crash.

---

## 2. The front door

Other code imports only from `strategies`:

| Name | What it does | Called by |
|---|---|---|
| `Strategy` | The base class every strategy extends: its settings, `check_settings`, `make_signal`, and the `generate_signal` it must write | each strategy |
| `Signal` | What `generate_signal` returns; checks itself when it's made | the engine, `ml`, `risk` |
| `check_classes(strategies, profile)` | Checks every class on its own, without the database; returns one `StrategyCheck` each | `check_strategies`; the pre-deploy check when the database is down |
| `check_strategies(conn, strategies, profile)` | Checks every class and matches it with its `strategies` row, writing nothing (section 3c) | `load_strategies`, the pre-deploy check |
| `load_strategies(conn, strategies, profile)` | At startup: `check_strategies`, then registers new strategies and saves the skips (section 3c) | the `STRATEGIES` job |
| `ALL` | Every strategy class the bot runs. A class that isn't listed here never runs | `main.py`, the pre-deploy check |
| `skip_alert(skipped)` | The one message listing every strategy skipped at startup | the `STRATEGIES` job |

The rest of this section is what a strategy class declares and returns.

### What a strategy declares

| setting | required | example | meaning |
|---|---|---|---|
| `NAME` | yes | `"rsi_reversal"` | unique name; matches the `strategies.strategy` column. 1 to 50 lowercase letters, digits and `_` |
| `TIME_FRAME` | yes | `"15Min"` | candle size, a key in `TIME_FRAMES` |
| `DEFAULT_HOLDING_TYPE` | yes | `"day"` | `"day"` or `"swing"`; must be in `ENABLED_HOLDING_TYPES` |
| `LOOKBACK_WINDOW` | yes | `65` | how many closed candles the strategy gets each cycle |
| `VERSION` | yes | `"1.0.0"` | three parts, 20 characters at most; bump it whenever a setting or rule changes (which part: below) |
| `INDICATORS` | no (default `()`) | `[("ema", 9), ("rsi", 14)]` | every indicator the strategy uses, with its windows |
| `TRADING_WINDOW` | no (default `None`) | `(time(9, 45), time(11, 30))` | New York hours when the strategy may **buy** |
| `ASSET_CLASS` | no (default `"stock"`) | `"stock"` | what it trades; must be in `ENABLED_ASSET_CLASSES` (`["stock"]` until options are supported) |
| `STOP_PERCENT_FROM_ENTRY` | no (default `0.02`) | `0.02` | stop 2% below a buy's entry; above 0 and below 1 |
| `TARGET_PERCENT_FROM_ENTRY` | no (default `0.04`) | `0.04` | target 4% above a buy's entry; above 0 |
| `ENVIRONMENTS` | no (default `None`: every environment) | `("dev", "test")` | the environments it may load in; anywhere else it's left out at startup and never registered. A tuple of different environments from `dev`, `test`, `prod`. Part of the class, so no setting can undo it |
| `TICKERS` | no (default `()`) | `("F", "BAC")` | tickers the strategy runs on every cycle beside the watchlist; a tuple of different upper-case symbols of at most 10 characters. They're fetched each cycle (the data API budget leaves room for them) and their signals' features say `fixed` |

**What a strategy returns:** a `Signal` from `make_signal`, which keeps the `entry_price` it was built from (risk sizes at it; buys save it as `order_reviews.signal_price`). A `Signal` checks itself when it's made: an unknown side, an entry / stop / target that's NaN, infinite, 0 or negative, or a ticker over 10, `reason` over 256 or `strategy_version` over 20 characters raises `ValueError` (the column sizes; `TICKER_LENGTH`, `REASON_LENGTH`, `VERSION_LENGTH`). The engine catches it as that strategy's error on that ticker (one alert), never as a failed database write. A missing stop or target is allowed (sells have none); a buy without them is skipped by the pre-order review. **A sell needs no price:** one whose `entry_price` is missing, NaN, infinite, 0 or negative is kept with `entry_price = None` (one `signals.log` warning) instead of raised, so a bad last candle can never lose a sell. A sell's `reason` longer than 256 characters is cut to fit (logged); a buy's still raises.

**Stop and target:** a buy gets them from the two percent settings, unless the strategy passes its own: `make_signal(..., stop_price=10.60, target_price=12.40)`. `Momentum` does, because its stop belongs under the pattern. A sell ignores both. A buy must have stop < entry < target, or `make_signal` raises `ValueError`.

**Features:** `make_signal(..., features={...})` takes the values the strategy used to decide (an EMA, a pattern's levels). They're saved with the signal as `strategy.<name>` rows; numbers and True / False only, names up to 41 lowercase letters, digits and `_`. A bad one is dropped with one alert and never costs the signal. The shared features every signal gets (stop distance, time of day, ...) are built outside the strategy, in `ml/` (`docs/guides/ml.md`).

Money isn't a strategy setting. A strategy's budget lives in the `strategies` table, and a new strategy is registered in **`shadow` mode** with `budget = 0`: it runs and its signals are saved, sized and reviewed, but no order goes out until you set it to `live` and fund it.

**Modes** (`strategies.mode`, set by you, never by the bot):

| mode | what it does |
|---|---|
| `off` | no new signals; it still runs its sells on positions it holds, until they're closed |
| `shadow` | runs every cycle; its buys are saved and labeled later (`docs/guides/labels.md`), never sent |
| `live` | trades for real within its budget |

#### Example

```python
from datetime import time

class RsiReversal(Strategy):
    NAME = "rsi_reversal"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    INDICATORS = [("ema", 9), ("rsi", 14)]
    LOOKBACK_WINDOW = 65                       # RSI 14 needs 65 (section 3b)
    TRADING_WINDOW = (time(9, 45), time(11, 30))
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        ...
```

### Things to remember

- **Brackets around `INDICATORS`.** `("rsi", 14)` alone is read as two entries, `"rsi"` and `14`, and both are rejected. Write `[("rsi", 14)]`.
- **The lookback check is a minimum.** A strategy that compares against the previous candle (`.shift(1)`, e.g. a volume spike) needs one more.
- **`TRADING_WINDOW` is New York time** and limits buys only. Sells can happen any time, so a position is never stuck.
- **Bump `VERSION`** when any setting changes. Signals store it, so results can be traced to the exact settings. Which part (`docs/code_style.md`, "Versions"): **major** when the signals mean something else (a rule, an indicator, a stop or target formula); **minor** when only something is added that leaves every earlier signal the same (a new strategy feature in `features`); **patch** for a bug fix (a signal its own rules shouldn't have made). A changed number (a window, a threshold) changes which signals fire, so it's a major.
- **A failed check skips only that strategy.** The bot keeps running the others.
- **A skipped strategy stops selling too.** Even a mistake in a setting only buys use (the stop or target percent) keeps the whole strategy off until it's fixed and the bot restarted, so its own sell signals don't run. Its stop and target orders at Alpaca and the end-of-day close still do, and the alert is critical when it holds a position. Run the pre-deploy check (section 3d) after every change to a strategy.

---

## 3a. `check_settings(profile)`

`profile` is the market data profile (`get_market_data_profile`), so switching `MARKET_DATA_PLAN` automatically changes which time frames are allowed.

It works in two rounds:

**Round 1: missing settings.** Any required setting still `None` stops the check right away, because the other checks can't run on `None`:

```
IncompleteStrategy is missing required settings: NAME, VERSION
```

**Round 2: everything else**, collected and reported in **one** error. This is a real message from a strategy with five problems:

```
Messy has invalid settings: INDICATORS entry ('vwap',) is invalid: Unknown indicator 'vwap'. Expected one of ['sma', 'ema', 'rsi', 'average_volume', 'volatility', 'macd'];
  LOOKBACK_WINDOW 30 is too short. ('rsi', 14) needs 65 candles at SEED_TOLERANCE 0.01;
  Invalid TRADING_WINDOW (datetime.time(11, 0), datetime.time(10, 0)). start_time datetime.time(11, 0) cannot be at or after end_time datetime.time(10, 0);
  TIME_FRAME '5Min' is shorter than the market data plan's minimum of 15 minutes;
  DEFAULT_HOLDING_TYPE 'swing' isn't enabled. Expected one of ['day']
```

(Line breaks added; the real message is one line joined with `; `.)

| check | fails when | why |
|---|---|---|
| name | `NAME` isn't 1 to 50 lowercase letters, digits and `_` | a longer one doesn't fit its column; the database treats `RSI_TEST` and `rsi_test` as one name but Python doesn't, so the cycle would never find the strategy |
| version | `VERSION` isn't three parts like `1.0.0`, or is over 20 characters | a longer one would make every signal fail, sells included |
| stop and target | the stop percent isn't above 0 and below 1, or the target percent isn't above 0 | typing `2` for 2% would put the stop below 0, so every buy would fail |
| indicators | an entry isn't a tuple, or `candles_needed` rejects it | catches typos like a missing outer `[ ]` |
| lookback | `LOOKBACK_WINDOW` isn't a whole number ≥ 1, or is smaller than the largest indicator need | otherwise indicators are still warming up when the strategy reads them |
| trading window shape | not exactly two `time` objects | strings like `"09:45"` can't be compared with times |
| trading window on session candles | `TIME_FRAME` is `1Day` / `1Week` / `1Month` | one candle covers the whole day, so hours mean nothing |
| trading window order | start ≥ end | an empty window would never buy |
| trading window hours | before 09:30 or after 16:00 (both edges allowed) | regular hours only |
| time frame known | not a key in `TIME_FRAMES` | e.g. `"15MIN"` typo |
| time frame allowed | shorter than the plan's `min_time_frame_minutes` | the delayed plan can't serve 1Min or 5Min candles |
| holding type enabled | not in `ENABLED_HOLDING_TYPES` (now `["day"]`) | swing has no risk rules or screen yet |

---

## 3b. How many candles a strategy needs

### The problem: the seed

An EMA has to start somewhere, so it uses the first candle's value as a starting guess, the **seed**. Each new candle, the seed's leftover influence is multiplied by `(1 − alpha)`, where **alpha** is the weight each new candle gets (EMA: `2 / (window + 1)`; RSI's Wilder smoothing: `1 / window`). It shrinks every candle but never hits zero.

You can see it by feeding pandas a `1` followed by zeros: the output **is** the seed's weight. EMA 14:

| candle (row) | 1 (0) | 14 (13) | 21 (20) | 33 (32) | 34 (33) |
|---|---|---|---|---|---|
| seed's weight | NaN (warming up) | 0.1556 | 0.0572 | 0.0103 | **0.0089** ← first ≤ 1% |

So with `SEED_TOLERANCE = 0.01`, EMA 14 is trusted from candle **34**.

### The rules (`candles_needed(indicator, tolerance)`)

| indicator | candles needed |
|---|---|
| `("sma", w)`, `("average_volume", w)` | `w` (no seed) |
| `("volatility", w)` | `w + 1` (the first candle has no return) |
| `("ema", w)` | the candle where the seed's weight drops to the tolerance (never less than `w`) |
| `("rsi", w)` | same idea with alpha `1 / w`, + 1 (the first candle has no change) |
| `("macd", fast, slow, signal)` | slow EMA's candles + signal EMA's candles − 1 (the signal line is an EMA of the MACD line) |
| VWAP | not listed: it has no window and restarts every day |

### Real numbers

| `SEED_TOLERANCE` | EMA 9 | EMA 14 | EMA 200 | RSI 14 | MACD 12/26/9 |
|---|---|---|---|---|---|
| 0.05 (5%) | 15 | 22 | 301 | 43 | 54 |
| **0.01 (1%, current)** | **22** | **34** | **462** | **65** | **82** |
| 0.001 (0.1%) | 32 | 50 | 692 | 96 | 122 |

Stricter tolerance = more accurate indicators, but bigger data requests and more chances of a gap.

### The check

`check_settings` takes the **largest** need across `INDICATORS` and compares it with `LOOKBACK_WINDOW`:

```
INDICATORS = [("ema", 9), ("rsi", 14)]   → needs 22 and 65 → largest 65
LOOKBACK_WINDOW = 65                     → ok (equal is enough)
LOOKBACK_WINDOW = 30                     → "LOOKBACK_WINDOW 30 is too short. ('rsi', 14) needs 65 candles at SEED_TOLERANCE 0.01"
```

`LOOKBACK_WINDOW` stays a number you write in the class, not something worked out automatically, so one `VERSION` always gets the same candles. If you tighten `SEED_TOLERANCE` later, strategies that fall short are skipped with an alert until you raise their `LOOKBACK_WINDOW`.

---

## 3c. Startup: registering and matching strategies

The logic is in `strategies/registry.py`; the database reads and writes in `storage/strategies.py` and `storage/events.py`. Real behavior below comes from `tests/integration/test_strategy_registry.py` and `test_strategy_storage.py`.

### What `load_strategies(conn, strategies, profile)` does

`check_strategies` makes every decision below and writes nothing; `load_strategies` then registers the new strategies and saves the skips. The pre-deploy check (section 3d) calls the same `check_strategies`, so the two can't disagree.

```
 for each strategy class instance:
   ENVIRONMENTS leaves this one out? ── yes ───────────────────► left out, only logged (never registered)
        │ no
   check_settings(profile)  ── fails ──────────────────────────► skip
        │ ok
   NAME used by another class? ── yes ─────────────────────────► skip (both)
        │ no
   has a strategies row?
        ├── no  → register_strategy (shadow, budget = 0) ──────► runnable
        └── yes → compare NAME's spelling / TIME_FRAME / DEFAULT_HOLDING_TYPE
                     ├── same      ────────────────────────────► runnable
                     └── different ────────────────────────────► skip

 then: any row no class uses that is shadow / live,
       or off with an open position or a working buy ──────────► skip

 every skip = one bot_events row (strategy_skipped) + a health.log warning
```

It returns two things:

| | what it is | example |
|---|---|---|
| `runnable` | `{name: strategy}` for every strategy that passed, **in any mode** | `{"ema_test": <EmaStrategy>}` |
| `skipped` | one dict per skip: `name`, `reason`, `open_positions`, `working_buys` (its buys not done yet) | `[{"name": "rsi_test", "reason": "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table", "open_positions": 0, "working_buys": 0}]` |

`runnable` includes off strategies on purpose. Each cycle the bot asks `get_active_strategies` which rows to run and looks each one up in `runnable`. So:

- changing a strategy's **mode** in the database takes effect next cycle, no restart (the change posts one routine message)
- switching it **off** stops new buys, but the strategy still runs its sells on positions it holds: `get_active_strategies` returns an off strategy while it holds open positions, and the cycle runs it only on those tickers, not the watchlist
- a table row no class has is skipped when it's shadow or live, or off while it holds positions or has a buy working; the seeded `manual` and `unknown` rows never are

### Why nothing crashes

You're never home at startup. One broken strategy only takes itself out. The rest keep trading, and you get one Discord message listing everything that was skipped (`skip_alert(skipped)`). This is a real one:

```
2 strategy(s) skipped at startup. The others are running. @you
- rsi_reversal: TIME_FRAME is '15Min' in the class but '30Min' in the strategies table. It holds 1 open position(s): its sells won't run until this is fixed.
- BrokenStrategy: BrokenStrategy has invalid settings: TIME_FRAME '5Min' is shorter than the market data plan's minimum of 15 minutes
Fix the strategy class or its strategies row, then restart.
```

`load_strategies` doesn't commit or send anything itself. The `STRATEGIES` job (`app/jobs.py`) commits, then sends `skip_alert(skipped)` if it isn't `None`: to critical when a skipped strategy holds open positions or has a buy still working (its sells won't run; the `@you` mention is added there), to health otherwise.

### The six reasons a strategy is skipped

| reason | example | how you fix it |
|---|---|---|
| `check_settings` failed | `TIME_FRAME '5Min' is shorter than ...` | fix the class (it never got a row, so its event has no `strategy_id`) |
| `check_settings` raised a bug | `check_settings raised KeyError: 'lookback'` | fix the strategy's code (it's skipped and its traceback is in `health.log`; the others run) |
| class and row disagree | `TIME_FRAME is '15Min' in the class but '30Min' in the strategies table` | the bot can't UPDATE `strategies`: change the row by hand if the class is right, or fix the class. A row made by hand in other capitals (`RSI_TEST` for `rsi_test`) counts as a disagreement too. A broken class never takes a row spelled exactly like another class's `NAME`, so a healthy strategy's positions are never reported as stuck |
| two classes share a `NAME` | `NAME 'rsi_test' is used by more than one strategy class` | rename one (both are skipped, so they can never share a budget or mix their signals) |
| limited to other environments, and holds a position or a working buy here | `ENVIRONMENTS lets it run only in dev, test, not in prod` | close the position by hand or add the environment to the class's `ENVIRONMENTS`. Holding nothing, it isn't a skip: it's only logged, with no row and no alert. Its settings aren't checked where it can't run |
| a row with no class | `is in shadow mode in the strategies table but no strategy class has this name` | set the row's `mode = 'off'` (e.g. you deleted the strategy's code); an off one is skipped only while it still holds a position or has a buy working |

### The storage functions

| function | file | what it does |
|---|---|---|
| `register_strategy(conn, name, time_frame, holding_type)` | `storage/strategies.py` | INSERT in `shadow` mode with `budget = 0`; returns `False` if the name already exists |
| `get_strategy_rows(conn)` | `storage/strategies.py` | every row, active or not, as `{name: {...}}` |
| `get_active_strategies(conn)` | `storage/strategies.py` | shadow and live rows, and off ones while they hold open positions, sorted by name; called every cycle |
| `count_open_positions(conn, strategy_id)` | `storage/strategies.py` | open positions from `v_open_positions`, for the alert |
| `insert_bot_event(conn, event_type, details, strategy_id)` | `storage/events.py` | one `bot_events` row; `occurred_at` is filled in by the database |

None of them commit; the caller does.

### Why skipped days matter later

A skipped strategy has **no signals** that day. For the ML model, that day is **missing data** (we don't know what happened), not "ran and found nothing". The `strategy_skipped` events are how training code will tell the two apart, and the `strategy_loaded` events say which version ran each day (a day with a `strategy_loaded` row and no signals did run and found nothing).

### Turning on a new strategy (what you do by hand)

A new strategy starts in `shadow`. Once its shadow results convince you, set it live and give it a budget (made-up amount):

```sql
UPDATE strategies SET mode = 'live', budget = 5000 WHERE strategy = 'rsi_reversal';
```

---

## 3d. The pre-deploy check (`scripts/tools/predeploy_check.py`)

Startup finds a broken strategy only after it's deployed. This script finds it before. It runs the same checks, prints the result and changes nothing.

| Command | When |
|---|---|
| `python scripts/tools/predeploy_check.py --env dev` | On your computer, before deploying |
| `python scripts/tools/predeploy_check.py --env prod` | On the server, before the bot starts (the prod password is only there) |

It checks the app settings first (`check_app_settings`), because the market data plan decides which time frames are allowed, then that every secret the bot and the fill stream need is set (never showing one), then every strategy. It also compares the database with the SQL files: a table or column of `sql/schema.sql`, a view of `sql/views.sql` or a skip reason that's missing (or that the bot isn't allowed to see) means a file wasn't run, and exits 1. It doesn't see a missing constraint or an old version of a view. If the comparison itself fails, one line says so and the script exits 3.

Last come the connections, read-only, so no order is placed and no message is posted:

- **Alpaca:** the trading client asks for the account. That proves the keys match `TRADING_MODE`, since paper keys are refused on live. It also checks that the account is active and nothing is blocked. Then the bot's own data code (`data.get_calendar`, `get_candles`, `get_latest_trades`) asks for one candle of the market ticker at the plan's smallest time frame and for its latest trade. That proves the subscription serves `MARKET_DATA_PLAN`: on the `live` plan without paid SIP data, Alpaca refuses the candles. Both clients are built through `alpaca_client` with the bot's share of the trading-call limit and the plan's data limit. The calendar is fetched the way the bot fetches it (`calendar_range`), so it always holds the trading days one candle needs. When the keys are refused, the data isn't asked for. An answer that can't be read is "not checked", and an Alpaca check that breaks becomes one `MISSING` line, so Discord's lines and any earlier problem still count.
- **Discord:** `notifications.check_connection` asks Discord for the bot itself, which proves the token. Then it reads each channel set in `DISCORD_ROUTES` for the environment. A channel several routes share is asked once. An unset channel is skipped, except `critical`: without it, critical alerts would be saved but never sent. The routes and the `critical` channel are checked even when the token is missing or refused. Whether the bot may post isn't checked. `scripts/tools/discord_check.py` posts a test message to every channel, and the "Noctis bot started" message proves it at each start.

```
Pre-deploy check: dev (paper)

Settings and secrets
OK       data plan delayed

Strategies
OK       rsi_reversal  15Min  live
OK       ema_cross  15Min  new: will be registered in shadow mode
BLOCKED  exerciser  15Min  no row: ENVIRONMENTS lets it run only in dev, test, not in prod
PROBLEM  gap_fill  15Min  shadow: TIME_FRAME is '15Min' in the class but '30Min' in the strategies table

Connections
OK       Alpaca paper keys: account active, trading allowed
OK       Alpaca data (delayed plan): SPY 15Min candles on sip, 1 candle
OK       Alpaca data (delayed plan): SPY latest trade on iex, found
OK       Discord token (dev): accepted
OK       Discord critical: channel 111111111111111111 visible
PROBLEM  Discord health: channel 222222222222222222 refused (404): wrong channel ID
SKIP     Discord trades/swing: no channel set up yet

Result: fix the problems above before deploying
```

No candle or trade yet (a weekend or a holiday) isn't a problem; only a refusal is. A strategy blocked in this environment (`BLOCKED`) isn't one either, unless it still holds a position or has a buy working there: then it's a `PROBLEM`, because its sells wouldn't run.

| Exit code | Meaning |
|---|---|
| `0` | Everything was checked and passed |
| `1` | A bad setting, a missing secret, a strategy startup would skip (except one blocked in this environment that holds nothing), a missing table, column, view or skip reason, a database that refuses a read (a missing grant or table: no strategy would load), Alpaca refusing the keys or the data plan, an account that isn't active or is blocked, Discord refusing the token or a channel, or no critical channel |
| `3` | No problem found, but not everything could be checked: the database didn't answer (the settings and classes still are; a class that passes shows `CLASS OK`), its tables couldn't be compared with the SQL files, `strategies.ALL` is empty, Alpaca or Discord didn't answer (a timeout, a server error or a rate limit) or sent an answer that couldn't be read, the Alpaca check itself broke, or the check itself broke (`logs/health.log` has the details) |
| `78` | The environment didn't load, so nothing was checked |

It never prints a budget, money, the account number or a secret. It doesn't check the FMP key: a wrong key shows at the first screen, which is alerted and retried. An options data check comes with options.

---

## 3e. The momentum strategy (`strategies/momentum.py`)

An example strategy: buy a rising stock when it breaks out, and leave at the first sign of weakness.

| When | Rule |
|---|---|
| **Buy** | It holds nothing in the ticker, the last candle rose (closed above its open) and closed above its EMA 20, and that candle broke out of a bull flag or a flat top (`docs/guides/patterns.md`). The bull flag is checked first |
| **Stop** | The pattern's low (`flag_low` or `window_low`), but never more than 10% below the entry (`MAX_STOP_PERCENT`) |
| **Target** | Entry + 2 × (entry − stop) |
| **Sell** | It holds the ticker and the last candle closed below its open (a **red candle**), at any time of day |

It can buy all day (`TRADING_WINDOW = None`), but the pre-order check refuses a day trade's buy in the last 30 minutes before the close (`LAST_BUY_MINUTES_BEFORE_CLOSE`).

The stop and target are orders at Alpaca, so the strategy doesn't watch them.

**Example** (a bull flag): the breakout closes at 11.20 and the flag's low is 10.60. The risk is 0.60 per share, so the stop is 10.60 and the target is 11.20 + 2 × 0.60 = 12.40.

**Example of the 10% limit** (an overnight jump): the buy is at 8.20 and the pattern's low is 4.98, from the day before. The stop is 8.20 × 0.90 = 7.38 instead, and the target is 8.20 + 2 × 0.82 = 9.84. The low itself is still saved as `window_low`.

| Setting | Value | What it changes |
|---|---|---|
| `TIME_FRAME` | `"15Min"` | The candle size: the shortest the delayed data plan allows |
| `LOOKBACK_WINDOW` | `48` | Enough for EMA 20; the patterns need 16 and 11 |
| `EMA_WINDOW` | `20` | The average the close must be above |
| `POLE_WINDOW`, `MIN_POLE_GAIN` | `10`, `0.08` | The bull flag's pole: 10 candles, rising 8% or more |
| `FLAG_WINDOW`, `MAX_PULLBACK` | `5`, `0.5` | The flag: 5 candles, giving back half the pole at most |
| `FLAT_TOP_WINDOW`, `FLAT_TOP_TOLERANCE`, `MIN_TOUCHES` | `10`, `0.005`, `2` | The flat top: 2 highs within 0.5% of the highest, in 10 candles |
| `VOLUME_MULTIPLIER` | `1.5` | The breakout's volume against the average before it |
| `MAX_STOP_PERCENT` | `0.10` | The furthest the stop may be below the entry |
| `REWARD_TO_RISK` | `2` | How many times the risk the target is away |

Each buy saves `close`, `ema_20`, `bull_flag` and `flat_top` (which ones matched), and the levels of the pattern it used. Each sell saves `open` and `close`.

The sell is checked before anything else and reads only the last candle, so an indicator or a pattern that fails on a ticker can't stop it. If that candle has no open or close, the strategy raises an error and you get a critical alert, because it can't tell whether to sell.

**Its startup check** (`check_settings`) also covers these settings: a mistyped one, or a lookback too short for a pattern, skips the strategy with an alert. A skipped strategy's own sells stop too (section 2).

## 3f. The exerciser (`strategies/exerciser.py`), dev and test only

A strategy for testing the bot, not for making money. It sends orders on purpose, so every order path runs on the paper account: brackets, signal sells, the end-of-day close and the pre-order skips. Its `ENVIRONMENTS = ("dev", "test")` keeps it out of prod.

**Its tickers** are its own (`TICKERS`), three of each size, so the skip counts can be compared by size:

| Size | Tickers | Bracket (`BRACKET_PERCENT`) |
|---|---|---|
| small | SNDL, CLOV, KSS | ±3% |
| mid | AAL, GAP, LUMN | ±2% |
| large | F, BAC, PFE | ±1% |

They have to stay under about $150 a share: on paper, risk counts equity as at most $1000 (`RISK_EQUITY_CAP`) and one ticker may hold 15% of it (`MAX_TICKER_FRACTION`). Watchlist tickers are ignored.

**Scenarios.** Each ticker runs one scenario a day, rotated by the date, so every scenario runs every day and each ticker goes through all six in six days. The strategy reads only the last candle's close time (New York), never the clock:

| Scenario | Buys | Sells | Path it tests |
|---|---|---|---|
| `bracket` | at the 10:00 close, size bracket | Alpaca's stop or target | `take_profit` or `stop_loss` fill |
| `signal_sell` | at the 10:30 close, ±8% (`WIDE_PERCENT`) | a sell signal from the 11:30 close | the legs cancelled, then the sell |
| `end_of_day` | at the 11:00 close, ±8% | never | the end-of-day close |
| `rebuy` | whenever it holds nothing, 10:00 to 13:00, size bracket | Alpaca's stop or target | buying again; after a stop loss the next buy is skipped as `cooldown` |
| `stacked` | at 12:00, 12:15 and 12:30, even while holding, ±8% | end of day | two positions on one ticker; the third buy is skipped as `max_positions_per_ticker` |
| `late_buy` | at the 15:30 close | — | skipped as after the last buy time (the bot sees that candle at 15:45) |

The brackets aren't closer because the pre-order review allows a price move of half the stop's distance (`price_moved`), and the candles are 15 minutes old on the delayed plan: a 1% stop still allows a 0.5% move.

Each buy saves `close`, `scenario` (its place in `SCENARIOS`), `size` (0 small, 1 mid, 2 large) and `bracket_percent`; its `reason` says both in words (`"bracket small_cap"`). Skips by size: join `signals` to `signal_skip_reasons` where the strategy is the exerciser.

**Turning it on (dev):** its first start registers it in shadow mode; set `mode = 'live'` and a budget. Each order is `position_fraction` (20%) of the budget, so with about $750 each order is about $150 and up to five positions are open at once; more buys are skipped as `budget_exhausted` or `max_positions`, which are paths too.

---

## 4. Settings

All in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `MARKET_DATA_PLAN` | `"delayed"` | The shortest time frame a strategy may use (15 minutes on the delayed plan) |
| `ENABLED_HOLDING_TYPES` | `["day"]` | The holding types a strategy may use; swing has no risk rules or screen yet |
| `ENABLED_ASSET_CLASSES` | `["stock"]` | The asset classes a strategy may trade, until options are supported |
| `SEED_TOLERANCE` | `0.01` | How small an indicator's seed must be before it's trusted; sets the candles each indicator needs (section 3b) |

A strategy's own settings are class attributes (section 2). Its money (`budget`) and `mode` are in the `strategies` table, set by you.

---

## 5. What it saves

Strategies save nothing themselves. At startup `load_strategies` writes:

- **A `strategies` row** for a new strategy, in `shadow` mode with `budget = 0` (`register_strategy`).
- **A `strategy_skipped` row** in `bot_events` for each skip, with its reason.
Each trading day (and again after a restart; never on a day the market is closed) the app's loaded job calls `save_loaded`, which writes:

- **A `strategy_loaded` row** in `bot_events` for each strategy that can run (an `off` one kept for its sells included), with `strategy_id` and its `VERSION` as the details ("1.0.0"). Power BI counts the days each version ran from the distinct Eastern dates of these rows (a restart can add a second row that day); the mode that day comes from `mode_changed`. A strategy whose row was removed while the bot runs is left out, logged and alerted once (health). `scripts/tools/paper_cycle_check.py` loads its own test strategy, so its runs on paper save rows for that strategy too: they are test runs, never on prod.

Each signal is saved by the engine (`docs/guides/engine.md`) with the strategy's `VERSION` as `signals.strategy_version` and its own features as `strategy.<name>` rows. The storage functions are listed in section 3c.

---

## 6. When things go wrong

**One broken strategy only takes itself out**; the rest keep running.

| Failure | What happens | Alert |
|---|---|---|
| A bad setting, a class that disagrees with its row, a shared `NAME`, a row with no class, or `check_settings` raising | Skipped at startup (the five reasons in section 3c) | health; critical when it holds open positions or has a buy working |
| A strategy class whose constructor raises | Skipped by `build_strategies` and reported with the startup problems (`docs/guides/app.md`) | critical, at startup |
| `generate_signal` raises or returns something that isn't a `Signal` or `None` | That ticker's failure, handled by the engine (`docs/guides/engine.md` section 3b) | health; critical when the ticker is held |
| `make_signal` gets a bad value (a NaN price, a long reason) | `Signal` raises `ValueError`, handled like the line above; a sell's bad price is kept as `None` instead | as above |
| A bad strategy feature | Dropped; the signal is kept | health, once |

---

## 7. Known limits

- **Skips are checked once, at startup:** a strategy that starts holding a position after it was skipped isn't alerted again until a restart.
- **A class that disagrees with its row** is fixed by hand: the bot can't UPDATE `strategies`.
- **The lookback check is a minimum:** a strategy that compares with the previous candle needs one more than its indicators (section 2).
- **Momentum's patterns reach into the day before until the early afternoon.** On 15-minute candles a flat top fits inside one day from the candle closing at 12:15, and a bull flag from 13:30. Before that, a stock that opens far above the day before's highs, on enough volume, can therefore count as a flat top breakout on its first candle. `MAX_STOP_PERCENT` limits the loss, not the buy. Shorter candles fix it, and they need the live data plan.
- **Momentum acts late on delayed data.** Every candle arrives 15 minutes after it closed. A buy fills after the move, and the first candle that can trigger the sell had traded entirely before the buy filled.
- **The exerciser's `late_buy` doesn't fire on an early-close day:** there's no 15:30 candle, so that day's late-buy tickers do nothing.
- **The exerciser's ticker sizes and prices drift:** they're checked by hand, not by code. A ticker above about $150 can't be bought on paper (`max_per_ticker`).
- **Swing isn't enabled yet** (`ENABLED_HOLDING_TYPES`), and neither are options (`ENABLED_ASSET_CLASSES`).

---

## 8. Checking it

- `pytest tests/unit/test_strategy_base.py tests/unit/test_strategy_signals.py tests/unit/test_indicators.py`: `check_settings`, `Signal`'s checks, `candles_needed`.
- `pytest tests/unit/test_momentum.py tests/unit/test_patterns.py`: when momentum buys and sells, its stop and target, and the patterns behind it.
- `pytest tests/integration/test_strategy_registry.py tests/integration/test_strategy_storage.py` (SQL Express): registering, matching and skipping at startup.
- `pytest tests/unit/test_exerciser.py`: the exerciser's tickers, scenario rotation and each scenario's buys and sells.
- `pytest tests/unit/test_predeploy_check.py tests/unit/test_notifications_check.py tests/integration/test_predeploy_rows.py` (the last needs SQL Express): the pre-deploy check's exit codes and output, its Alpaca and Discord connection checks with fakes, and that it writes nothing.
