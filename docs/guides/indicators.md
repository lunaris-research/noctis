# How Noctis Calculates Its Indicators

A guide to `src/indicators/`: what each indicator measures, the formula, how many candles it needs before its values are real, and a small worked example. Every number in the examples comes from `tests/unit/test_indicators.py`.

**Words used here:**

- **Candle:** one time window's trading summed up: open, high, low, close and volume (`docs/guides/data_pipeline.md` section 3a).
- **Indicator:** a number worked out from candles, one value per candle, such as a moving average.
- **Window:** how many candles an indicator looks at. Every indicator calls it `window`, never period, span or lookback.
- **Warm-up:** the first candles, before the window is full. The indicator returns NaN ("not a number": no value yet) there.
- **Seed:** the starting guess an EMA-style average begins from; its influence fades with every candle (section 3b).
- **Alpha:** the weight an EMA-style average gives the newest candle.
- **Lookahead:** using a candle that wasn't closed yet when a value was worked out. No indicator does.
- **Log return:** `ln(close / previous close)`, the change from one candle to the next.

**Files:**

| File | Job |
|---|---|
| `indicators/indicators.py` | Every indicator, and `candles_needed`. |
| `config/constants.py` | `SEED_TOLERANCE` (section 4). |

---

## 1. The big picture

```
closed candles (oldest first)
        │
        ▼
 calculate_<indicator>(candles, window)
        │
        ▼
 one value per candle, on the candles' index
 NaN during warm-up · only that candle and earlier ones used
```

Every indicator is a plain function: candles in, a Series out (a DataFrame for MACD, which has three lines). Each value uses only its own candle and the ones before it, so adding a new candle never changes an earlier value. Too few candles isn't an error: the answer is NaN, because "not enough data yet" is normal.

Strategies get the whole lookback every cycle (`docs/guides/strategies.md`), so the indicators are recalculated from scratch each time; nothing is kept between cycles.

---

## 2. The front door

`indicators` has no front door yet: its `__init__.py` exports nothing, and callers import from `indicators.indicators` (section 7).

| Name | What it does | Called by |
|---|---|---|
| `calculate_sma(candles, window)` | Simple moving average of the close (section 3a) | no strategy yet |
| `calculate_ema(candles, window)` | Exponential moving average of the close (section 3a) | `strategies/momentum.py` |
| `calculate_rsi(candles, window)` | Relative strength index, 0 to 100 (section 3a) | no strategy yet |
| `calculate_macd(candles, fast_window, slow_window, signal_window)` | MACD line, signal line and histogram (section 3a) | no strategy yet |
| `calculate_average_volume(candles, window)` | Average volume (section 3a) | `ml/features.py` (`relative_volume_20`), `patterns/patterns.py` |
| `calculate_volatility(candles, window)` | Historical volatility (section 3a) | `ml/features.py` (`volatility_20`) |
| `calculate_vwap(candles)` | Volume-weighted average price of each New York day (section 3a) | no strategy yet |
| `check_window(window, name)` | Raises `ValueError` unless a window is a whole number of 1 or more | every indicator with a window, `patterns/patterns.py` |
| `check_number(value, name, above, below)` | Raises `ValueError` unless a setting is a number between two limits | `patterns/patterns.py`, `strategies/momentum.py` |
| `candles_needed(indicator, tolerance)` | How many candles an indicator needs before it can be trusted (section 3b) | `strategies/base.py` (`check_settings`) |

A strategy names the indicators it uses in `INDICATORS`, for example `[("ema", 9), ("rsi", 14)]` (`docs/guides/strategies.md` section 2).

---

## 3a. The indicators

Most examples use these six candles:

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| close | 10 | 20 | 30 | 40 | 50 | 60 |
| volume | 100 | 200 | 300 | 400 | 500 | 600 |

### SMA: simple moving average

The plain average of the last `window` closes.

```
SMA = (close[t] + close[t-1] + ... + close[t-window+1]) / window
```

Warm-up: the first `window - 1` values are NaN. Window 3:

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| SMA 3 | NaN | NaN | 20 | 30 | 40 | 50 |

### EMA: exponential moving average

An average that weights the newest close most, with alpha = `2 / (window + 1)`. It starts from the first close (the seed) and then moves part of the way toward each new close:

```
EMA[0] = close[0]
EMA[t] = alpha × close[t] + (1 − alpha) × EMA[t-1]
```

Warm-up: NaN for the first `window - 1` values, but the seed still has weight after that (section 3b). Window 3 (alpha 0.5):

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| EMA 3 | NaN (10) | NaN (15) | 22.5 | 31.25 | 40.625 | 50.3125 |

The numbers in brackets are worked out but hidden until the window is full.

### RSI: relative strength index

How much of the recent movement was up, on a scale from 0 to 100. It uses **Wilder's smoothing**, the charting standard: an EMA-style average with alpha = `1 / window`.

```
change   = close[t] − close[t-1]
gain     = change if it's above 0, else 0
loss     = −change if it's below 0, else 0
RS       = average gain / average loss       (both Wilder-smoothed)
RSI      = 100 − 100 / (1 + RS)
```

- Only gains: RSI = 100. Only losses: RSI = 0. A flat price (no gains and no losses): RSI = 50.
- Warm-up: the first `window` values are NaN (one more than the others, because the first candle has no change).

Closes 10, 5, 30, 2, 47, 0 with window 2:

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| average gain | | | 12.5 | 6.25 | 25.625 | 12.8125 |
| average loss | | | 2.5 | 15.25 | 7.625 | 27.3125 |
| RSI 2 | NaN | NaN | 83.3 | 29.1 | 77.1 | 31.9 |

### MACD: moving average convergence divergence

Whether a short-term trend is pulling away from a longer one. Three lines:

```
macd      = EMA(close, fast_window) − EMA(close, slow_window)
signal    = EMA(macd, signal_window)
histogram = macd − signal
```

- `fast_window` must be less than `slow_window`.
- Warm-up: `macd` is NaN for the first `slow_window - 1` rows; `signal` and `histogram` for the first `slow_window + signal_window - 2`.

Windows 1, 3, 3 on the six candles:

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| macd | NaN | NaN | 7.5 | 8.75 | 9.375 | 9.6875 |
| signal | NaN | NaN | NaN | NaN | 8.75 | 9.21875 |
| histogram | NaN | NaN | NaN | NaN | 0.625 | 0.46875 |

### Average volume

The plain average of the last `window` volumes, **including the current candle**, like every other indicator.

| row | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| average volume 3 | NaN | NaN | 200 | 300 | 400 | 500 |

To compare a candle with the candles before it (a volume spike), shift the result by one: `calculate_average_volume(candles, window).shift(1)`. Without the shift, a spike would raise its own average and hide itself. The `relative_volume_20` feature does this (`docs/guides/ml.md`).

### Volatility (historical)

How much the price jumps around: the standard deviation of the last `window` log returns. Log returns add up across candles and treat up and down moves the same. It isn't annualized, so it's "per candle" of the strategy's time frame.

```
log return[t] = ln(close[t] / close[t-1])
volatility    = standard deviation of the last `window` log returns   (sample: divides by window − 1)
```

- `window` must be 2 or more (one return has no spread).
- Warm-up: the first `window` values are NaN (the first candle has no return).
- A flat price gives 0.

Closes 100, 200, 100, 200, 100, 200 with window 2: every return is ±ln 2, so from row 2 on the volatility is `√(((ln 2)² + (ln 2)²) / (2 − 1))` ≈ 0.98.

This is volatility measured from past prices. Volatility the market expects (implied volatility, from options prices) is a different data source and isn't here.

### VWAP: volume-weighted average price

The day's average price so far, where each candle counts by its volume. It restarts at each **New York** date (a UTC date would put evening candles into the next day).

```
typical price = (high + low + close) / 3
VWAP          = sum of (typical price × volume) since the day's first candle
                / sum of volume since the day's first candle
```

- No window and no warm-up; NaN only while the day's volume so far is 0.
- It needs `timestamp`, `high`, `low`, `close` and `volume`.
- Candles are regular hours only (`docs/guides/data_pipeline.md` section 3e), so VWAP covers the regular session.
- It only makes sense on intraday candles: on daily candles every candle starts a new day, so VWAP equals the typical price.

Two days, two 15-minute candles each:

| candle | high | low | close | volume | typical | VWAP |
|---|---|---|---|---|---|---|
| day 1, 09:30 | 12 | 8 | 10 | 100 | 10 | 10 |
| day 1, 09:45 | 15 | 9 | 12 | 300 | 12 | (10×100 + 12×300) / 400 = 11.5 |
| day 2, 09:30 | 21 | 15 | 18 | 200 | 18 | 18 (restarts) |
| day 2, 09:45 | 24 | 18 | 21 | 200 | 21 | (18×200 + 21×200) / 400 = 19.5 |

## 3b. How many candles an indicator needs

A value exists once the window is full, but an EMA-style average (EMA, RSI, MACD) still carries some of its seed. Each candle the seed's weight is multiplied by `(1 − alpha)`: it shrinks but never reaches zero. `candles_needed(indicator, tolerance)` returns the first candle where the seed's weight is at most `tolerance` (`SEED_TOLERANCE`, 1%):

| indicator | candles needed | at 1% |
|---|---|---|
| `("sma", w)`, `("average_volume", w)` | `w` | SMA 20 → 20 |
| `("volatility", w)` | `w + 1` | volatility 20 → 21 |
| `("ema", w)` | `ceil(ln(tolerance) / ln(1 − alpha)) + 1`, never less than `w` | EMA 14 → 34, EMA 200 → 462 |
| `("rsi", w)` | the same with alpha `1 / w`, + 1 for the first candle's missing change | RSI 14 → 65 |
| `("macd", fast, slow, signal)` | slow EMA's candles + signal EMA's candles − 1 | MACD 12/26/9 → 82 |

VWAP isn't accepted: it has no window and restarts every day.

`check_settings` compares the largest need in a strategy's `INDICATORS` with its `LOOKBACK_WINDOW` and skips a strategy that's too short. The seed in pictures, other tolerances and the check itself: `docs/guides/strategies.md` section 3b.

---

## 4. Settings

| Setting | Value | What it changes |
|---|---|---|
| `SEED_TOLERANCE` | `0.01` | The largest weight a seed may keep before an indicator is trusted; sets `candles_needed` (section 3b) |

Windows aren't settings here: each strategy writes its own in `INDICATORS` and in the code that calls the functions, under its `VERSION`, and no function has a default window.

---

## 5. What it saves

Nothing. Indicators are worked out in memory every cycle. A strategy's indicator values reach the database only as its features (`docs/guides/ml.md`).

---

## 6. When things go wrong

| what | what happens |
|---|---|
| A window that isn't a whole number of 1 or more (0, -1, 2.5, `True`) | `ValueError` naming the window. In `INDICATORS` it's caught at startup by `check_settings`, and the strategy is skipped with an alert (`docs/guides/strategies.md` section 6) |
| A volatility window of 1 | `ValueError`: one return has no spread |
| MACD's fast window not below its slow window | `ValueError` |
| An unknown name or the wrong number of windows in `INDICATORS` | `candles_needed` raises `ValueError`; the strategy is skipped at startup |
| Too few candles | NaN, not an error. Any comparison with NaN is False, so a strategy that doesn't check for it simply doesn't signal |
| No losses in RSI's window | RSI is 100 (no gains either: 50) |
| A day with no volume yet (VWAP) | NaN |

---

## 7. Known limits

- **No front door:** `__init__.py` exports nothing, so `ml/features.py`, `patterns/patterns.py`, `strategies/base.py` and `strategies/momentum.py` import from `indicators.indicators`, and `tests/unit/test_front_doors.py` doesn't cover the package.
- **Recalculated every cycle:** each call works through the whole lookback. Cheap at today's lookbacks; there's no update-one-candle version.
- **Volatility is per candle and not annualized**, so values from different time frames can't be compared directly.
- **VWAP on daily candles** is only the typical price.

---

## 8. Checking it

`pytest tests/unit/test_indicators.py`:

| what | tests |
|---|---|
| Known values from small hand-worked tables (not another library) | every `..._matches_hand_calculation` |
| Warm-up NaN until the window is full | `test_indicator_is_nan_until_window_is_full` |
| One value per candle, on the candles' index | `..._keeps_candle_index` |
| No lookahead: the first N values are the same on N candles and on all of them | `..._does_not_look_ahead` |
| RSI 100 when the price only rises, 50 when flat; volatility 0 when flat | `test_rsi_is_100_when_price_only_rises`, `test_rsi_is_50_when_price_is_flat`, `test_volatility_is_zero_when_price_is_flat` |
| VWAP restarts each New York day | `test_vwap_resets_each_new_york_day` |
| Bad windows raise | `test_indicator_rejects_bad_window`, `test_macd_rejects_fast_not_below_slow`, `test_macd_names_the_bad_window`, `test_volatility_rejects_window_of_one` |
| `candles_needed` counts, and that they match pandas' own seed weight | `test_candles_needed_matches_known_counts`, `test_ema_seed_weight_falls_to_tolerance_at_candles_needed` |
