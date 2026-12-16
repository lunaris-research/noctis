# How Noctis Finds Chart Patterns

A guide to `src/patterns/`: which candlestick patterns the bot can find, the exact rules of each, and what a strategy gets back. Every number in the examples comes from `tests/unit/test_patterns.py`.

**Words used here:**

- **Candle:** one time window's trading summed up: open, high, low, close and volume.
- **Pattern:** a shape made by several candles in a row that traders read as a sign of what comes next.
- **Breakout:** the candle that closes above the top of a pattern. It confirms the pattern.
- **Pole:** the strong rise that starts a bull flag. **Flag:** the small pullback after it.
- **Resistance:** a price the stock keeps reaching but doesn't close above.
- **Touch:** a candle whose high comes close to the resistance.
- **Volume ratio:** the breakout's volume divided by the average volume of the candles just before it.
- **Lookahead:** using a candle that wasn't closed yet when a value was worked out. No pattern does.

**Files:**

| File | Job |
|---|---|
| `patterns/__init__.py` | The front door. Other code imports only from `patterns`. |
| `patterns/patterns.py` | Every pattern. |
| `indicators/indicators.py` | `calculate_average_volume`, `check_window` and `check_number`, which the patterns use. |

---

## 1. The big picture

```
closed candles (oldest first)
        │
        ▼
 detect_<pattern>(candles, settings ...)
        │
        ▼
 one row per candle: match (True / False) and the pattern's prices
        │
        ▼
 the strategy reads the last row and decides
```

Every pattern is a plain function: candles in, a DataFrame out, on the candles' index. `match` is True only on the breakout candle. The other columns hold the pattern's levels on that candle and NaN everywhere else.

**A pattern never decides to buy.** It says what it found, and the strategy decides what to do. Too few candles isn't an error: there's just no match.

---

## 2. The front door

| Name | What it does | Called by |
|---|---|---|
| `detect_bull_flag(candles, pole_window, flag_window, min_pole_gain, max_pullback, volume_multiplier)` | Finds breakouts from a bull flag (section 3a) | `strategies/momentum.py` |
| `detect_flat_top(candles, window, tolerance, min_touches, volume_multiplier)` | Finds breakouts from a flat top (section 3b) | `strategies/momentum.py` |

```python
from patterns import detect_flat_top

last = detect_flat_top(candles, window=10, tolerance=0.005, min_touches=2, volume_multiplier=1.5).iloc[-1]
if last["match"]:
    stop = last["window_low"]
```

No setting has a default value, so every number a strategy relies on is written in its class and covered by its `VERSION`.

Patterns may use indicators; indicators never use patterns.

---

## 3a. The bull flag

A strong rise, a short rest, then a new push up.

```
          pole high ─┐            ┌─ breakout: closes above the flag's high
                     ▼          ▲ │
                    ╱╲╱╲╱╲_____╱
                   ╱  flag
                  ╱
     pole start  ╱
```

A candle matches when every rule holds:

| Rule | Worked out as | Example (3-candle pole, 2-candle flag) |
|---|---|---|
| The pole is a real rise | (pole's last close − its first close) ÷ its first close ≥ `min_pole_gain` | (10.9 − 10.0) ÷ 10.0 = 0.09, at least 0.08 |
| The flag is under the pole | flag's highest high ≤ pole's highest high | 10.9, at most 11.0 |
| The flag is shallow | (pole's highest high − flag's lowest low) ÷ (pole's highest high − its lowest low) ≤ `max_pullback` | (11.0 − 10.5) ÷ (11.0 − 9.9) = 0.45, at most 0.5 |
| It broke out | close > the flag's highest high | 11.1 > 10.9 |
| Buyers showed up | volume ÷ the flag's average volume ≥ `volume_multiplier` | 200 ÷ 100 = 2.0, at least 1.5 |

**Why close to close:** one spike can make a very high high and fall straight back. Comparing closes means the price has to stay up.

Levels on a match: `pole_gain`, `flag_high`, `flag_low` (where a strategy can put its stop) and `volume_ratio`. It needs `pole_window + flag_window + 1` candles.

---

## 3b. The flat top

The price hits the same ceiling several times, then closes above it.

| Rule | Worked out as | Example (4-candle window) |
|---|---|---|
| The ceiling was tested | candles whose high is at least resistance × (1 − `tolerance`) ≥ `min_touches` | resistance 10.00, so a touch is 9.95 or more: highs of 10.00 and 9.96 make 2 |
| It broke out | close > resistance (the window's highest high) | 10.2 > 10.0 |
| Buyers showed up | volume ÷ the window's average volume ≥ `volume_multiplier` | 200 ÷ 100 = 2.0, at least 1.5 |

Levels on a match: `resistance`, `touches`, `window_low` (where a strategy can put its stop) and `volume_ratio`. The candle that made the resistance counts as a touch, so `min_touches = 1` always passes. It needs `window + 1` candles.

**Why the average stops one candle before the breakout:** the breakout's own volume is usually large. Counting it would raise the average and hide the jump the rule looks for.

---

## 4. Settings

The package has none of its own. Every number is passed in by the strategy, from its class (`docs/guides/strategies.md` section 3e lists momentum's).

---

## 5. What it saves

Nothing is saved here. A strategy puts the levels it used in its signal's `features`, and the engine saves them as `strategy.<name>` rows.

---

## 6. When things go wrong

| Failure | What happens |
|---|---|
| A bad setting: a window or `min_touches` that isn't a whole number of 1 or more, `min_touches` above `window`, a fraction that isn't between 0 and 1 (`8` typed for `0.08`), or a `volume_multiplier` that isn't above 0 | `ValueError` naming it. `Momentum` runs the patterns in its startup check, so it's skipped with an alert (`docs/guides/strategies.md` section 3e) |
| Too few candles | No match, not an error |
| A low is missing in a flat top's window | No match: there's no price for the stop |
| The candles before the breakout traded nothing | No match: there's no average to compare with |

---

## 7. Known limits

- **Patterns don't know where a day starts.** A window that reaches into the day before mixes both days, so an overnight price jump can look like a breakout.
- **The base class's lookback check doesn't count patterns.** It knows only the indicators a strategy lists, so a strategy that uses patterns checks their candles in its own `check_settings`, as `Momentum` does.
- **Recalculated every cycle** for the whole lookback, not only the last candle. Cheap at today's lookbacks.

---

## 8. Checking it

- `pytest tests/unit/test_patterns.py`: hand-calculated levels, each rule failing on its own and at its exact limit, no lookahead, and bad settings.
- `pytest tests/unit/test_front_doors.py`: the rest of the bot imports only from `patterns`.
