# How Noctis Gets Its Data

A guide to `src/data/`: where candles come from, every step they go through, and what strategies receive at the end. Real numbers in the examples come from Alpaca requests made on Oct 9-10, 2026, or from the tests.

**Words used here:**

- **Candle:** one time window's trading summed up: open, high, low, close and volume (section 3a).
- **Time frame:** the length of one candle: `15Min`, `1Hour`, `1Day`.
- **Feed:** where Alpaca's prices come from. **SIP** is every US exchange; **IEX** is one exchange.
- **Lag:** how far behind real time the data plan lets the bot see (15 minutes on the free plan).
- **Data clock:** real time minus the lag: the newest moment the bot can see (section 3b).
- **Lookahead bias:** using something that wasn't known yet when a decision was made (section 3g).

**Files:**

| File | Job |
|---|---|
| `data/__init__.py` | The front door. The rest of the bot imports only from here. |
| `data/candles.py` | `get_candles` and its helpers: closed candles from Alpaca (section 3e). |
| `data/time_frames.py` | Time-frame rules and the data clock (sections 3b and 3c). |
| `data/market_calendar.py` | The trading calendar and session times (section 3d). |
| `data/quality.py` | `check_candles`: the `data_health` checks (section 3f). |
| `data/prices.py` | `get_latest_trades`: the latest real trade per ticker. |
| `data/budget.py` | `estimate_data_calls`, `fit_tickers`: the data API budget (`docs/guides/watchlist.md` section 3g). |
| `config/constants.py` | The settings in section 4. |

---

## 1. The big picture

Every cycle, for each time frame an active strategy uses:

```
                    settings (constants.py)
                    MARKET_DATA_PLAN, PRICE_ADJUSTMENT, DATA_HEALTH_THRESHOLDS
                              │
   now ──► data clock ────────┤
           (now − lag)        ▼
                     ┌──────────────────┐     one request,      ┌──────────┐
   calendar ───────► │   get_candles    │ ◄── every ticker ───► │  Alpaca  │
   (trading days)    └────────┬─────────┘                       └──────────┘
                              │ {ticker: table of closed candles}
                 ┌────────────┴────────────┐
                 ▼                         ▼
          check_candles               strategies
          (one data_health row        get a copy of each table
           per ticker)
```

Candles live **in memory only**. Nothing is saved to files or the database except the data_health results.

---

## 2. The front door

Code outside `data` imports only from `data` (`tests/unit/test_front_doors.py` checks it):

| Name | What it does | Called by |
|---|---|---|
| `get_candles(data_client, tickers, time_frame, lookback, profile, now, calendar, preferred=)` | Closed candles for every ticker in one request (section 3e) | `engine/strategies.py` |
| `get_candles_between(...)` | One day's regular-hours closed candles for several tickers | `labels/labeler.py` |
| `lookback_only(...)` | Cuts a longer answer back to what the strategies asked for | `engine/strategies.py` |
| `check_candles(...)`, `should_save(...)` | One `data_health` row per ticker; whether to save it (section 3f) | `engine/strategies.py` |
| `count_missing`, `lag_seconds` | Two of the checks, for the features | `ml/features.py` |
| `get_calendar(client, start, end)` | The trading calendar (section 3d) | `app/state.py` |
| `session_times`, `is_market_open`, `NEW_YORK` | Today's open and close; whether the market is open now; the New York time zone | many modules |
| `data_now`, `latest_close`, `to_minutes`, `kind`, `is_allowed`, `TIME_FRAMES` | Time-frame rules (section 3c) | the engine, strategies, labels, risk |
| `get_latest_trades(...)`, `PriceUnavailable` | The latest real trade per ticker | `order_review/builder.py` |
| `estimate_data_calls`, `fit_tickers` | The data API budget (`docs/guides/watchlist.md` section 3g) | `app/jobs.py` |
| `trading_days_needed` | How far back the calendar must reach for a lookback | `app/clock.py` |

### Using the data (for strategies)

- Strategies receive `{ticker: table}` and must work on a **copy** (`df.copy()`), so no strategy can change another's data.
- Columns are always `COLUMNS`; rows are oldest first; the last row is the newest **closed** candle.
- An empty table means no data: skip the ticker; the quality check has already flagged it.
- The engine skips a buy on a ticker whose data_health status is `bad` (saved with the skip code `bad_data`); sells still go through.
- Need a longer history? Raise the strategy's lookback; `request_start` and the calendar handle the rest.

---

## 3a. What a candle is

A candle summarizes all trades in one time window:

| column | meaning |
|---|---|
| `timestamp` | when the window **starts**, in UTC |
| `open` | first trade price in the window |
| `high` | highest trade price |
| `low` | lowest trade price |
| `close` | last trade price |
| `volume` | number of shares traded |

Every table in the bot uses exactly these six lowercase columns (`COLUMNS` in `candles.py`), in this order.

**The timestamp is the start, not the end.** A 15Min candle stamped `10:00` covers 10:00-10:15. Its close isn't final until 10:15. This matters for everything below.

---

## 3b. The data clock

On the delayed plan, the bot can't see the last 15 minutes. So every "what's the latest data?" question uses the **data clock**, not the real clock:

```
as_of = data_now(now, profile) = now − lag_minutes

real time   10:20
data clock  10:05   ← the newest moment Alpaca will show us
```

Every check that asks "has this candle finished?" compares against `as_of`. If code used `now`, the bot would wait for candles it can never get.

---

## 3c. Time frames (`time_frames.py`)

`TIME_FRAMES` lists every supported time frame. Each has a **kind**, which decides how it's fetched and when a candle counts as finished:

| time frame | kind | fetched as | candle ends |
|---|---|---|---|
| 1Min, 5Min, 15Min, 30Min | intraday | itself | start + length |
| 1Hour, 4Hour | built | 30Min, then combined | start + length, or the day's close if earlier |
| 1Day, 1Week, 1Month | session | itself | close of the last trading day in the period |

### Why 1Hour and 4Hour are built, not fetched

Alpaca's hour candles line up with clock hours. Its 4Hour candles start at **04:00, 08:00, 12:00, 16:00** New York time, so the 08:00 candle mixes pre-market (8:00-9:30) with the open. The bot builds its own from regular-hours 30Min candles, starting at the open:

```
4Hour:  09:30-13:30   13:30-16:00 (shorter: the market closes)
1Hour:  09:30  10:30  11:30  12:30  13:30  14:30  15:30-16:00
```

### Functions

| function | example |
|---|---|
| `to_minutes("15Min")` | `15` (session kinds return approximate trading minutes, only for comparing) |
| `kind("4Hour")` | `"built"` |
| `fetch_as("4Hour")` | `"30Min"` |
| `to_alpaca("4Hour")` | Alpaca's 30-minute `TimeFrame` |
| `is_allowed("5Min", delayed)` | `False` (below the plan's 15-minute minimum) |
| `data_now(now, profile)` | now minus the lag |
| `candle_end(start, tf, calendar)` | when the candle finishes |
| `is_closed(start, tf, as_of, calendar)` | `True` if it finished by `as_of` |
| `latest_close(tf, as_of, calendar)` | when the newest candle that has finished by `as_of` ended (walks back over holidays and weekends; `None` if the calendar is too short). The engine's due rule uses it |

A strategy whose time frame isn't allowed on the current plan is skipped and alerted at startup, never crashed (`docs/guides/strategies.md` section 3a).

---

## 3d. The trading calendar (`market_calendar.py`)

Markets close on weekends and holidays, and some days close early. Instead of guessing, the bot asks Alpaca once a day:

**What Alpaca returns** (a list, one item per trading day, New York times):

```
date=2026-11-25  open=09:30  close=16:00
                                          ← Nov 26 missing: Thanksgiving
date=2026-11-27  open=09:30  close=13:00  ← early close
```

**What `get_calendar` turns it into** (a dict keyed by date, times in UTC):

```python
{date(2026, 11, 25): {"open": 14:30 UTC, "close": 21:00 UTC},
 date(2026, 11, 27): {"open": 14:30 UTC, "close": 18:00 UTC}}
```

`tz_localize(NEW_YORK)` labels a time as New York time without changing the clock. `tz_convert("UTC")` translates it to the same moment in UTC.

| function | answers |
|---|---|
| `get_calendar(client, start, end)` | the dict above |
| `last_trading_day(day, "1Week", calendar)` | the week's last trading day (Fri Nov 27 for Thanksgiving week) |
| `trading_days_between(start, end, calendar)` | trading dates in a range, oldest first |

**The calendar must cover:**
- **far enough back:** about 4.5 years for 50 monthly candles. `request_start` raises a clear error if it doesn't.
- **days ahead** (`CALENDAR_DAYS_AHEAD`, 40): `last_trading_day` only sees days in the dict. A calendar ending today would end this week's candle today.

---

## 3e. Getting candles (`candles.py`): step by step

`get_candles(data_client, tickers, time_frame, lookback, profile, now, calendar)` runs these steps. The example: 15Min, live plan, now = Nov 25 10:20.

**Step 1. Data clock.** `as_of = data_now(now, profile)` gives 10:20 (live: no lag).

**Step 2. How far back.** `request_start` converts "N candles" into "N trading days":

```
trading days = lookback × candle minutes ÷ 390   (390 minutes in a trading day)
             + one candle's worth of margin
```

| 50 candles of | trading days | start |
|---|---|---|
| 15Min | 2 + 1 = 3 | 3 trading days back, midnight New York |
| 1Day | 50 + 1 = 51 | |
| 1Month | 1050 + 21 = 1071 | about 4 years back |

It starts at midnight New York because daily candles are stamped at midnight.

The features may want more candles than the strategies (`preferred=`): the request then starts earlier, as far as the calendar goes. `lookback_only` cuts the answer back by both date and count, so strategies and data checks read exactly what they'd get without the features.

**Step 3. One request for every ticker.** `fetch` builds one `StockBarsRequest` (tickers, time frame, start, end = `as_of`, feed, split adjustment) and splits Alpaca's answer by ticker.

Alpaca's answer is one table with two labels per row:

```
symbol  timestamp          open    ...  trade_count  vwap
AAPL    2026-10-09 19:15   338.57  ...  23830        337.77
        2026-10-09 19:30   336.84  ...
NVDA    2026-10-09 19:15   229.80  ...
```

`split_by_ticker` turns that into one table per ticker with only `COLUMNS`:

```python
{"AAPL": table, "NVDA": table, "ZZZZ": empty table with COLUMNS}
```

A requested ticker Alpaca had nothing for still gets an empty table, so the quality check reports it instead of it disappearing.

**Step 4. Regular hours only** (intraday and built kinds). `regular_hours_only` keeps candles that start between that day's open and close from the calendar:

```
08:00 pre-market   ✗
09:30              ✓
15:45              ✓
16:00 after-hours  ✗
```

Session kinds skip this step; their candles start at midnight and would all be dropped.

**Step 5. Build** (1Hour, 4Hour only). `build_candles` combines 30Min candles. Each day is built separately so the bins don't shift when daylight saving time changes (one combined pass would start every candle at 8:30 after Nov 1).

| column | combined as |
|---|---|
| open | first |
| high | highest |
| low | lowest |
| close | last |
| volume | sum |

**Step 6. Daily volume** (1Day only). Alpaca's daily prices are regular hours, but its volume includes pre-market and after-hours (AAPL Oct 9: 38.0M total vs 29.6M regular). After-hours news would put the volume spike on one day and the price move on the next. `regular_hours_volume` makes a second request for 30Min candles and replaces each day's volume with its regular-hours total. A day with no 30Min candles gets `NaN` (missing), never `0` (section 3g).

**Step 7. Closed candles only.** `closed_only` keeps candles whose end is at or before `as_of`:

```
data clock 10:20
10:00 candle ends 10:15  ✓ closed
10:15 candle ends 10:30  ✗ still forming → dropped
```

**Step 8. Keep the newest `lookback`** with `.tail(lookback)`.

**Result:**

```python
{"AAPL": timestamp                  open    high    low     close   volume
         0  2026-11-25 14:30 UTC   ...
         1  2026-11-25 14:45 UTC   ...
         2  2026-11-25 15:00 UTC   ...,
 "ZZZZ": empty table with COLUMNS}
```

Oldest first, numbered 0..n, at most `lookback` rows. A `debug` line in `api.log` records how many candles came back and which tickers were empty.

### What it costs

One request per time frame for every ticker (two for 1Day: the second, `VOLUME_SOURCE`, fetches 30Min bars to rebuild volume), plus one call per 10,000-row page. A request covers whole trading days with extended hours (04:00-20:00), so it returns far more rows than the candles kept; `rows_fetched` counts them. The rate limiter counts every call; the data client's limit is the plan's `data_max_calls`. Day, Week and Month candles can't change during the day, so the engine fetches them once a day, not every cycle. `data.estimate_data_calls` / `fit_tickers` turn this into the busiest minute's calls for the startup budget check (`docs/guides/watchlist.md` section 3g).

### What it does on errors

Nothing. If Alpaca fails, the error goes up to the engine, which decides what to do. The data module never hides a failure.

---

## 3f. Checking the data (`quality.py`)

`check_candles` runs these checks on each ticker's table and returns one `data_health` row.

`count_missing` and `lag_seconds` are also on the `data` front door: the `missing_candles_20` and `lag_seconds` features call them on the features' own candles, so a feature never depends on which strategies were due (`docs/guides/ml.md` section 3e).

### Which candles should exist?

`expected_starts` lists every candle that should exist between two days, from the calendar. Then:

```
expected  09:30  09:45  10:00  10:15
present   09:30    —    10:00  10:15     → missing_candles = 1
```

Weekends, holidays and nights aren't in the calendar, so they never count as missing. For Day, Week and Month, `period_key` compares which day, week or month a candle belongs to, because Alpaca's session timestamps can vary (the August monthly candle was stamped on a Saturday).

### The checks

| column | counts | example |
|---|---|---|
| `missing_candles` | expected − present, between the first and last candle | the gap above = 1 |
| `stale_last_timestamp` | last candle's time if more than `stale_after_candles` newer closed candles are missing, else empty | last 10:00, data clock 10:50 → 10:15 and 10:30 missing → stale |
| `zero_volume` | candles with volume 0 | |
| `duplicates` | repeated timestamps | |
| `empty_values` | rows with any `NaN` | |
| `lag_seconds` | real now minus the last candle's end | ~900+ on the delayed plan is normal |
| `market_data_plan` | which plan was active | read lag together with this |

Friday's last candle isn't stale on Monday morning: staleness counts *expected* candles from the calendar, not hours on the clock.

### Grades

| status | when |
|---|---|
| `bad` | no candles, any duplicates, any empty values, or stale. The engine skips buys on it (`bad_data`); a stale ticker's buy is dropped even earlier, as an old candle (`docs/guides/engine.md` section 3). |
| `warn` | more missing than `max_missing_candles` (2), or more zero-volume than `max_zero_volume` (0) |
| `ok` | everything else |

`should_save` decides whether the row goes to the database: with `DATA_HEALTH_SAVE = "failures"`, only `warn` and `bad` rows.

### Saving a row (`storage/health.py`)

`insert_data_health(conn, ticker, row)` saves one row from `check_candles`:

1. `get_or_create_ticker` finds the ticker's id, or creates the ticker with `first_seen` = the New York date of `checked_at`.
2. One INSERT with every column. `[status]` is in brackets because `status` is a SQL keyword.
3. It doesn't commit. The caller saves the cycle's rows together in one transaction.

**Times go through `to_db_time` first** (`storage/connections.py`). pyodbc drops the timezone and stores the clock reading as-is:

```
15:00 UTC               → stored 15:00   ✓
10:00 New York (-05:00) → stored 10:00   ✗ same moment, should be 15:00
```

`to_db_time` converts to UTC first, then removes the label. A time with no timezone at all raises an error, because there's no way to know which zone it was. Every future storage file uses this helper for every timestamp column.

---

## 3g. Concepts behind the design

**Missing is not zero.** A missing day's volume is `NaN`. Replacing it with `0` invents a day with no trading and drags every average down. `.mean()` skips `NaN` by default: (100, NaN, 200) → 150, while (100, 0, 200) → 100.

**Split adjustment.** NVDA split 10-for-1 in June 2024:

```
           Jun 6     Jun 7     Jun 10    Jun 11
raw        1209.98   1208.88   121.79    120.91    ← looks like a 90% crash
split       121.00    120.89   121.79    120.91    ← what really happened
```

With raw prices, a 20-day moving average would slide down for 20 days and produce false signals. `PRICE_ADJUSTMENT = "split"` rescales history to today's terms.

**Look-ahead bias.** Using information that wasn't available yet at decision time. A still-forming candle's "close" is just the latest trade, and a backtest would see the final close instead, so the two would disagree. The data clock and `closed_only` guarantee every candle a strategy sees had really finished by then.

**UTC everywhere.** All timestamps are stored and compared in UTC. New York time is only used to find a candle's trading date and to line up bins with the 9:30 open.

---

## 4. Settings

Change a setting in `constants.py` and everything below adjusts by itself. No code changes.

| setting | value | what it controls |
|---|---|---|
| `MARKET_DATA_PLAN` | `"delayed"` | which profile below is used |
| `MARKET_DATA_PROFILES["delayed"]` | feed `sip`, lag 15 min, min time frame 15 min | free Alpaca plan |
| `MARKET_DATA_PROFILES["live"]` | feed `sip`, lag 0, min time frame 1 min | paid real-time plan |
| `PRICE_ADJUSTMENT` | `"split"` | prices adjusted for stock splits (section 3g) |
| `DATA_HEALTH_THRESHOLDS` | missing 2, stale 1, zero volume 0 | when a check turns `warn` / `bad` |
| `DATA_HEALTH_SAVE` | `"failures"` | save only `warn` / `bad` rows, or `"all"` |
| `MARKET_OPEN_TIME` | `"09:30"` | where 1Hour / 4Hour candles start |

`get_market_data_profile` (in `settings.py`) turns the plan name into its profile once at startup. A misspelled name never stops the bot: the startup settings check falls back to `"delayed"` with a critical alert (`docs/guides/app.md` section 3a). After that, code only ever sees the profile dict:

```python
profile = {"feed": "sip", "lag_minutes": 15, "min_time_frame_minutes": 15, "price_feed": "iex",
           "max_price_age_seconds": 120, "data_max_calls": 180}
```

`price_feed` and `max_price_age_seconds` are the pre-order review's (`docs/guides/order_review.md` section 3a), `data_max_calls` the data API budget's (`docs/guides/watchlist.md` section 3g).

### Why SIP on both plans

Alpaca has two feeds. IEX is one exchange; SIP is every US exchange. On Oct 9, AAPL's 19:40 candle had **10,829** shares on IEX and **278,143** on SIP. Volume is a core indicator, so the bot always uses SIP. On the free plan, SIP's last 15 minutes are blocked, which is where the 15-minute lag comes from.

---

## 5. What it saves

Candles live **in memory only**. The only rows the data module produces are `data_health` rows, one per ticker checked, saved by the engine when `should_save` says so (section 3f, "Saving a row").

---

## 6. When things go wrong

**The data module never hides a failure:** it raises, and its caller decides.

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| Alpaca fails or sends an answer that can't be used | The error goes up to the engine: that time frame's strategies skip the tick (`docs/guides/engine.md` section 3b) | health, critical when a strategy of that time frame holds a position; once, and once on recovery | A fetch works |
| Alpaca has nothing for a ticker | The ticker gets an empty table, so the quality check grades it `bad` instead of it disappearing | health, from the engine's data checks | Candles come back |
| The calendar doesn't reach back far enough | `request_start` raises a clear error | as a fetch failure | The calendar is loaded with a longer range |
| A misspelled `MARKET_DATA_PLAN` | The startup settings check falls back to `"delayed"` (section 4) | critical, at startup | The setting is fixed |
| A strategy's time frame isn't allowed on the plan | The strategy is skipped at startup (`docs/guides/strategies.md`) | health, critical when it holds positions | The plan or the strategy changes |

---

## 7. Known limits

- **The data limit is shared by every account of one owner.** Alpaca counts market data calls across all of the owner's accounts, so a dev bot on paper and the prod bot on live would each use the full `data_max_calls` and together could send twice the limit (429s on candles). Don't run the dev bot while prod is live until this is split between environments.
- **`check_candles` needs pandas `Timestamp`s** for `now` and `as_of`: `quality.py` calls `.tz_convert`, so a plain `datetime` raises `AttributeError`. The engine converts (`pd.Timestamp(now)`) before calling it.

---

## 8. Checking it

- `pytest tests/unit/test_candles.py tests/unit/test_time_frames.py tests/unit/test_market_calendar.py tests/unit/test_quality.py tests/unit/test_prices.py tests/unit/test_data_budget.py`: every step above, with made-up Alpaca answers.
- `pytest tests/integration/test_health_storage.py` (SQL Express): saving `data_health` rows.
- `scripts/tools/iex_freshness_check.py` and `scripts/tools/check_rate_limiter.py` check the price feed's age and the rate limiter against Alpaca (the owner runs them).
