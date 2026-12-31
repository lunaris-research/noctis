# How Noctis Picks Its Tickers

A guide to the daily watchlist: where tickers come from, how popular tickers are ranked, how a ticker gets blacklisted, and what's saved. Real behavior in the examples comes from the tests in `tests/integration/test_watchlist_selection.py`.

**Words used here:**

- **Watchlist:** the tickers the strategies look at today, at most `MAX_TICKERS`.
- **Screener:** the search for today's big movers: FMP's list of gainers, each checked with yfinance against `DEFAULT_FILTERS`.
- **Hit:** a gainer that passed every filter.
- **Popular fill:** tickers the screener found on earlier days, ranked, filling the slots the hits leave (section 3a).
- **Relative volume:** today's volume so far divided by the usual volume up to the same time of day (section 3e).
- **Float:** the shares available for the public to trade.
- **Blacklist:** a ticker left out of the popular fill, by you or by its losses (section 3b).
- **Tradable:** Alpaca allows the ticker to be traded (`tickers.is_active`).

**Files:**

| File | Job |
|---|---|
| `watchlist/__init__.py` | The front door. The rest of the bot imports only from here. |
| `watchlist/screener.py` | `screen`: asks FMP for the day's gainers and checks each with yfinance. |
| `watchlist/timing.py` | `due_run`: which screener run is due. |
| `watchlist/builder.py` | `build_watchlist`, `restore_watchlist`, `combine`: the list itself. |
| `watchlist/tradable.py` | `sync_tradable`, `mark_not_tradable`: keeps `tickers.is_active` in step with what Alpaca can trade (`docs/guides/order_review.md` section 3e). |
| `storage/watchlist.py` | Database reads and writes. |
| `data/budget.py` | `estimate_data_calls`, `fit_tickers`: the data API budget (section 3g). |
| `sql/views.sql` | `v_ticker_stats`. |
| `sql/migrations/003_ticker_fill_override.sql`, `019_watchlist_runs.sql`, `024_powerbi_data.sql` | `fill_override`; which run found a hit, and the screener version; the `fill_override_changed` trigger. |
| `config/constants.py` | The settings in section 4. |

---

## 1. The big picture

```
screener (FMP)              database (everything the bot has seen before)
   │ 1-5 tickers a day         │ ranked popular tickers
   ▼                           ▼
 ┌─────────────────────────────────────────┐
 │ build_watchlist                         │
 │   1. screener hits first                │
 │   2. popular tickers fill the rest      │
 │   3. leave out anything not tradable    │
 │   4. cap at MAX_TICKERS (20)            │
 │   5. save every screener hit            │
 └──────────────────┬──────────────────────┘
                    ▼
        today's watchlist → get_candles → strategies
```

Example: the screener finds 2 tickers, so 18 slots are filled from the database:

```
screener:  KTTA, SOBR              ← always first: today's movers
popular:   GME, AMC, RIVN, ...     ← fill the remaining 18
final:     KTTA, SOBR, GME, AMC, RIVN, ...  (20)
```

---

## 2. The front door

Other code imports only from `watchlist`:

| Name | What it does | Called by |
|---|---|---|
| `screen(filters, max_seconds, float_workers)` | One screen: FMP's gainers checked with yfinance; returns `Screened` (hits, skipped counts and every `Candidate` with its values and the filter that removed it) or raises `ScreenerUnavailable` (section 6) | `main.py` builds it into the services; the watchlist job calls it |
| `due_run(...)` | Which screener run is due now, or None (section 3d) | `app/jobs.py` |
| `build_watchlist(conn, screened, today, ...)` | Today's list after one run; saves the run's hits and its `watchlist_screened` row (section 3c) | `app/jobs.py` |
| `restore_watchlist(conn, today, ...)` | Today's list rebuilt from what was saved, after a restart | `app/jobs.py` |
| `combine(screened, popular, inactive, max_tickers)` | The list from hits and popular tickers; pure | `build_watchlist`, `restore_watchlist` |
| `Watchlist`, `Restored` | What the two builders return | `app/state.py`, `engine/cycle.py`, `engine/strategies.py` |
| `sync_tradable(conn, tradable, notify)` | Once a day: sets `is_active` both ways from Alpaca's tradable list | `app/jobs.py` |
| `is_not_tradable_rejection`, `mark_not_tradable` | An order Alpaca refused as not tradable switches the ticker off | `execution/orders.py` |

The data API budget (section 3g) lives in `data` (`docs/guides/data_pipeline.md`).

---

## 3a. How popular tickers are ranked

`get_popular_tickers` sorts by two things, in order:

1. **Days appeared in the screener**, most first. A ticker the screener keeps finding is one that keeps moving.
2. **Profitable trades**, but **only counted once the ticker has 3 closed trades.** Below that, it counts as 0, so one lucky trade can't lift a ticker past others.

Ties after both go alphabetically, so the order is always the same.

| ticker | days | trades | profitable | counted | rank |
|---|---|---|---|---|---|
| MANY | 5 | 0 | 0 | 0 | 1st (most days) |
| ZZZ | 2 | 3 | 3 | 3 | 2nd |
| AAA | 2 | 3 | 1 | 1 | 3rd |
| LUCKY | 2 | 1 | 1 | 0 (under 3 trades) | 4th, tied with any 0 and sorted by name |

Ranking is all-time. If tickers that were busy months ago stay on top, a recent-window setting is a later feature.

---

## 3b. Who gets left out of popular fill

| situation | left out? |
|---|---|
| `is_active = 0` | ✗ always (and blocked from the screener list too) |
| `fill_override = 0` | ✗ your blacklist, whatever the numbers say |
| `fill_override = 1` | ✓ your allow, even at a net loss |
| `fill_override` empty, 3+ closed trades, **net loss** | ✗ automatic blacklist |
| `fill_override` empty, under 3 trades | ✓ too early to judge |
| never appeared in the screener | ✗ nothing to rank it on |

The automatic blacklist is recalculated every day from the trade history, so it never needs resetting. A blacklisted ticker **is still traded on days the screener finds it**, so it can win its way back.

In SQL, the whole rule is one line:

```sql
ISNULL(fill_override, CASE WHEN closed_positions >= 3 AND total_realized_pnl < 0 THEN 0 ELSE 1 END) = 1
```

"If you set an override, use it; otherwise use the automatic rule."

### Changing a ticker by hand (SSMS, as admin)

```sql
UPDATE tickers SET fill_override = 0    WHERE ticker = 'XYZ';  -- blacklist from popular fill
UPDATE tickers SET fill_override = 1    WHERE ticker = 'XYZ';  -- allow despite losses
UPDATE tickers SET fill_override = NULL WHERE ticker = 'XYZ';  -- back to automatic```

Each change writes a `fill_override_changed` row in `bot_events` with the ticker and the old and new value (for example "XYZ fill override changed from NULL to 0"). Saving the same value writes nothing.

---

## 3c. Building the list

1. **Load** inactive tickers and the ranked popular list. It asks for a full 20 popular tickers, in case some are also today's screener hits.
2. **Combine** (`combine`): screener hits, then popular, skipping repeats and inactive tickers, cut at 20. Screener hits come first in the list, so the cap can only ever cut popular tickers (unless the screener alone finds more than 20).
3. **Save the run** to `watchlist_history` (section 5), each row with its `source`:
   - every screener hit as `screener`, with `selected` = whether it made the final list (a hit cut by the cap is still saved, `selected = 0`) and the values the screener judged it on: FMP's price and gain %, the relative volume and the float;
   - every popular ticker on the list as `popular` (`selected = 1`, no values), so each run's full list can be rebuilt later;
   - every candidate the screen removed as `rejected` (`selected = 0`), with the values known when it was removed and `rejected_by`, the filter that removed it: `price`, `change`, `relative_volume`, `float`, `lookup_failed` (yfinance failed), `out_of_time` or `no_ratio` (no relative volume to compare yet, section 3d; migration 026). FMP's list for a past moment can't be fetched again, so this is the only record of what the screener turned down. A value too big for its column (DECIMAL(19,4), BIGINT) is saved empty and logged, so one odd candidate can't fail the run's save. A rejected candidate Alpaca can't trade is set `is_active = 0` at once (a `ticker_not_tradable` row, no alert), like a hit, so the next morning's sync has nothing to report.
4. **Record the run**: every row is saved with its `run_minute` (which run found it) and `screener_version`, and one `bot_events` row `watchlist_screened` ("2026-11-25 run 15: 3 hits, skipped yfinance 2, screener 1.1.0") is saved even when the run found nothing, in the same transaction as its rows. A restart reads these rows to know which runs are done.
5. **Log** one line to `routine.log`:

```
Watchlist 2026-11-02 run 0: 3 tickers (2 screened, 2 hits saved, 0 duplicates): ['KTTA', 'GME', 'AMC']
```

6. **Return** a `Watchlist`: `tickers` (the list, screener hits first) and `screened` (the hits that made it; the rest are the popular fill). The caller commits and sends the Discord message. The app keeps it for the day and passes it whole to each cycle (`CycleInputs.watchlist`), so the list and its screener hits can never drift apart, where they become the `screened` / `popular` features (`docs/guides/ml.md` section 3e). A ticker a strategy runs on only because it holds it is neither.

**Only `screener` rows count as days found.** Ranking, `v_ticker_stats` and the restart rebuild read only `source = 'screener'`. If popular rows counted, every popular ticker would gain a day just by being popular and rank itself higher forever.

**Popular ranking counts days before today** (`get_popular_tickers(before=today)`), so today's own hits never move a ticker up and a rebuild later in the day ranks the same way.

**After a restart**, the bot doesn't screen the runs already done: the gainers found later in the day would be different tickers. `restore_watchlist` returns a `Restored`: the list rebuilt from what today's runs saved (today's `screener` rows with `selected = 1`, each once in the order first saved, then the same popular fill, cut at the cap) and `runs`, the run minutes done today (from the `watchlist_screened` rows). With nothing saved today it's the popular fill alone and no runs, so the bot screens. A new day starts with an empty `Watchlist` until it's built.

**Running the same run twice on the same day** is harmless: the second time its hits are duplicates (same date, ticker, source and run), so they're logged and skipped (`0 hits saved, 1 duplicates`).

---

## 3d. Screening during the day

The screener runs at each of `SCREEN_RUN_MINUTES` after the open: at the open (on pre-market volume) and again 15 minutes later (on the first 15 minutes too). Relative volume compares the same time of day (section 3e): comparing today's few minutes with whole earlier days would make it near zero at 09:30, and the screen would find nothing.

```
09:30  open's tick: restore (popular fill)  ->  screen run 0  ->  build  ->  "Watchlist: 2 tickers (1 from the screener): MSFT, AAPL"
09:45  screen run 15  ->  build with earlier=today's list  ->  "Watchlist updated: 3 tickers (1 new from the screener): ..." (only if it changed)
```

- **A later run only adds**: the earlier runs' hits keep their places all day, the new hits come next, then the popular fill. So a later run can only push popular tickers out, never an earlier hit. A hit the cap cut stays cut.
- **Which run is due** (`due_run`): the latest run whose minute has passed and that comes after every run done. A start at 11:00 that missed both runs screens **once**, saved as run 15. An earlier run is never done after a later one.
- **No screen from the last buy time** (the latest of the enabled holding types' `LAST_BUY_MINUTES_BEFORE_CLOSE`; a type with none screens until the close): a later screen can't lead to a buy. A start after that time gets the popular fill only. Screening also stops early enough that a screen, with `YFINANCE_INFO_SECONDS` of margin past `SCREENER_MAX_SECONDS`, ends before the earliest enabled `END_OF_DAY_CLOSE_MINUTES` (15:47:30 with day and swing on and the defaults; day trades alone stop at the 15:30 last buy time first), so a screen never delays the end-of-day sweep, even with swing on.
- **One tradable list a day:** each screen filters its hits with the tradable list the premarket sync fetched that morning (`BotState.tradable`); only when that sync hasn't worked today does a screen ask Alpaca itself. If Alpaca doesn't answer then either, the hits are saved without the filter and the run's message and row say `skipped tradable filter`.- **A mostly failed run is alerted:** a run is saved as done even when some candidates failed or ran out of time (a retry would screen a different market). When more than `SCREEN_FAILED_SHARE_ALERT` of the checked candidates failed, or any ran out of time, health gets one alert ("Screener: 12 of 40 stocks couldn't be checked, so the watchlist may miss some."; `health.log` has the run and the counts), and one when a later run is clean again. A run with no candidate to check changes neither (it shows nothing about yfinance). `no_ratio` candidates depend on the run: at the day's first run (the open, when yfinance has no pre-market volume) they're left out of the share, so a first run that's all `no_ratio` neither alerts nor clears an open alert; from the second run on they count like failures, because by then every normal candidate has closed bars today, so a mostly `no_ratio` run means yfinance's bars are stale (the log says how many had no relative volume). The all-failed outage (`ScreenerUnavailable`) compares failures with the candidates that had a ratio to compare: two real failures beside any number of `no_ratio` still raise.
- **A late cap cuts the list:** when the strategies load after the list was built (their load failed at first) and the data API budget caps it lower, the list is cut to the cap right away ("Watchlist shortened to fit the data limit: ..."), not at the next screen.
- **A routine message only when the list changed**, so a run that found nothing new sends nothing.

---

## 3e. Relative volume

Relative volume is today's volume so far divided by the average volume of the last `RELATIVE_VOLUME_LOOKBACK_DAYS` trading days **up to the same time of day** (`relative_volume_from`). It reads yfinance's 5-minute bars with pre-market included, for every candidate in one download (`get_relative_volumes`: yfinance fetches the tickers side by side and the bars are the same as one ticker's own download):

```
today:         04:00 ................ 09:40 | 09:45 (still filling: left out)
earlier days:  04:00 ................ 09:40      (the same slots; a day with no trades by then counts as 0)
ratio = today's sum / average of the earlier days' sums
```

At 09:45 the ratio includes the first 15 minutes. At the open it's almost always None: yfinance's pre-market bars carry no volume (0 on every day), so there's nothing to compare (dev test, Dec 23: every candidate at 09:30). It's None with fewer earlier days than the lookback, no closed bar today yet, no earlier volume, or a volume that isn't a number. A candidate with no ratio is saved as a `no_ratio` rejection with no relative volume, logged by name, and counted as `no_ratio` in the run's skips ("skipped no_ratio 18"), never as a failed lookup, so the 09:30 run is a quiet screen, not a failure (section 3d for the alert from the second run on). The 09:45 run checks the same tickers again. A float that isn't finite (NaN, infinity) is treated like a missing one: filtered out, saved as no float. A float of the wrong type (text, true / false) counts as a failed yfinance read, so a format change is alerted like an outage, not mistaken for a quiet day. A relative volume read before a failed float lookup is still saved. When FMP lists a symbol twice, it's screened if either entry passes price and change. `SCREENER_VERSION` 1.0.0 is this rule; 1.1.0 (minor) adds the saved values and the `popular` and `rejected` rows, with the same filters; 2.0.0 (major) saves a candidate with no ratio as `no_ratio` instead of `relative_volume`, so a `relative_volume` rejection always has a ratio under the minimum. Compare rejection counts only within one major.

---

## 3f. The first weeks (cold start)

On day 1 the database only knows that day's screener tickers, so the watchlist is 1-5 tickers. It grows by about 1-3 a day as the screener finds new ones. That's intentional: no seed list. Popular ranking based on trades starts to matter once tickers reach 3 closed trades.

---

## 3g. The data API budget

Alpaca limits the market data API's calls a minute by plan: about 200 on the free (delayed) plan, about 10,000 on the paid (live) one. Each plan's profile in `MARKET_DATA_PROFILES` holds `data_max_calls`, the calls a minute the bot allows itself (180 delayed, 9,000 live, a margin under Alpaca's), and the data client's rate limiter is built with the environment's share of it (`DATA_CALL_SHARES`, `docs/guides/app.md` section 3a), so switching `MARKET_DATA_PLAN` changes both.

**The estimate** (`data.estimate_data_calls`), for the busiest minute, when every time frame's candles are due at once:

```
calls = ceil(60 / CYCLE_SECONDS)                         one latest-price request per cycle
      + for each time frame the strategies use, for each request get_candles makes:
          ceil((tickers + 1) x rows / 10,000)             one request for all tickers + SPY,
                                                          one call per 10,000-row page
```

`rows` is what Alpaca really sends back per ticker (`data.candles.rows_fetched`), not the candles kept: a request covers **whole trading days** from midnight, and intraday bars come for the whole extended session (04:00-20:00, 16 hours). The days are the ones `candles` needs (the most any strategy on that time frame reads: its `LOOKBACK_WINDOW` or its features' candles), plus one. A built kind (1Hour, 4Hour) fetches its 30Min source; 1Day makes a second request for 30Min bars to rebuild its volume (`VOLUME_SOURCE`), which is usually the biggest part.

`tickers` is the watchlist plus room for `MAX_OPEN_POSITIONS` (10) held tickers and for every ticker the runnable strategies name in their own `TICKERS` (each counted once): a cycle also fetches those, and they may be off the list.

**Worked example:** 20 tickers + 10 held + SPY = 31, one 15Min strategy reading 100 candles, 60-second cycles, delayed plan: 100 candles span 5 days x 64 bars = 320 rows a ticker, 31 x 320 = 9,920 rows = 1 page, so 1 price call + 1 page = **2 calls** of 180. A 1Day strategy reading 200 candles is heavier: 201 days of daily bars (31 x 201 = 1 page) plus 201 x 32 30Min bars (31 x 6,432 = 199,392 rows = 20 pages) = 21 candle calls, 22 with the price call. So `MAX_TICKERS` stays 20, but long daily or 1Min lookbacks can cap it.

**When it runs:** each time the strategies load (their time frames decide the count). Over the limit, the list is capped for the day at the most tickers that fit (`data.fit_tickers`), with a `data_budget_capped` `bot_events` row and a critical alert naming the settings to change, sent again at every start while it holds (like a bad setting). The budget is its own tick job (`data_budget`, after the strategies job): if it fails, the strategies still run, the list stays at `MAX_TICKERS`, health is alerted once, and it's tried again each tick until it works (alerted once more then). The bot never stops. Even then the rate limiter is the real guard: it slows calls down instead of letting Alpaca refuse them.

---

## 4. Settings

| setting | value | what it does |
|---|---|---|
| `MAX_TICKERS` | 20 | the most tickers per day (the data API budget can lower it for the day, section 3g) |
| `MIN_TRADES_FOR_POPULAR` | 3 | closed trades needed before trade results affect ranking or blacklisting |
| `DEFAULT_FILTERS` | price 2-20, change > 10%, relative volume > 5, float 1-10M | what a gainer must pass to be a hit (relative volume: section 3e) |
| `SCREENER_VERSION` | `"2.0.0"` | saved with each row; bump it (`docs/code_style.md` "Versions") when the filters or source change, so hits picked by different rules stay apart |
| `SCREEN_RUN_MINUTES` | `(0, 15)` | when the screener runs, in minutes after the calendar's open (half days work); each from 0 to 1439 |
| `SCREEN_RETRY_MINUTES` | 15 | how long a failed screen waits before it's tried again |
| `SCREENER_MAX_SECONDS` | 30 | the longest one screen may take: FMP's answer (retries included) and the candidates; candidates not checked by then are skipped and counted. Must be under `CYCLE_SECONDS`; a bad value falls back to 30 or half a cycle, whichever is less |
| `SCREENER_FLOAT_WORKERS` | 4 | how many float lookups run at once (a float lookup is the slow part, a few seconds each); a whole number from 1 to 16, a bad value falls back to 4 |
| `SCREEN_FAILED_SHARE_ALERT` | 0.5 | a saved run where more than this share of the checked candidates failed (from the second run on, failed or had no ratio), or any ran out of time, is alerted to health once (section 3d) |
| `FMP_TIMEOUT_SECONDS` | 10 | the longest one FMP try may wait for each read (cut to the time left of `SCREENER_MAX_SECONDS`). The request runs in its own thread and the tick waits for it at most `SCREENER_MAX_SECONDS`, so a slow sender can't hold the tick past that; the thread reads the answer a byte at a time and stops at the same deadline |
| `FMP_MAX_BYTES` | 1,000,000 | the biggest FMP answer read; a bigger one is dropped. FMP is asked not to compress its answer, so this limits the bytes held (a normal gainers answer is a few kilobytes) |
| `SCREENER_MAX_GAINERS` | 100 | the most FMP gainers judged per screen, in FMP's order; the rest are counted as `too_many` (section 6), so a huge answer can't flood the tick with lookups and rows (FMP usually gives 50) |
| `YFINANCE_TIMEOUT_SECONDS` | 10 | the longest yfinance's intraday download may take for one candidate |
| `YFINANCE_INFO_SECONDS` | 120 | the longest the float lookup can realistically take (`get_info` takes no timeout; in yfinance 0.2.58 it makes several requests of up to 30 s each), used to stop screening early enough before the sweep |
| `RELATIVE_VOLUME_LOOKBACK_DAYS`, `RELATIVE_VOLUME_INTERVAL` | 10, `"5m"` | the earlier days relative volume averages, and the bar size it reads (section 3e) |

All but `MAX_TICKERS`, `MIN_TRADES_FOR_POPULAR` and `DEFAULT_FILTERS` are checked at startup (`docs/guides/app.md` section 3a): a bad value falls back with a critical alert.

---

## 5. What it saves

**`tickers`** (one row per ticker ever seen):

| column | meaning | who changes it |
|---|---|---|
| `ticker` | the symbol | created by the bot |
| `first_seen` | the first New York date the bot saw it | set once by the bot |
| `is_active` | **tradability.** 0 = Alpaca says it can't be traded (delisted, halted, unsupported) | the bot, from Alpaca's tradable list each morning (both ways), and at once on a not-tradable rejection |
| `fill_override` | **your performance call.** NULL = automatic, 0 = blacklisted from popular fill, 1 = allowed | only you. The database refuses the bot. |

**`watchlist_history`:** one row per ticker per day, run and source (section 3c): date, ticker, `source` (`screener`, `popular` or `rejected`), `run_minute`, `screener_version`, `selected` (did it make the final list), and for screener and rejected rows `price`, `gain_pct`, `relative_volume` and `float_shares` (empty when not known) plus `rejected_by` on rejected rows. Rows saved before `SCREENER_VERSION` 1.1.0 are all `screener` rows with no values (migration 025 renamed their old source, `biggest-gainers`).

**`v_ticker_stats`:** a view that adds everything up per ticker. This is where you look before deciding on a manual override:

| column | meaning |
|---|---|
| `days_appeared` | days the screener found it (`screener` rows only) |
| `days_selected` | days it made the final list from the screener |
| `last_appeared` | most recent screener day |
| `closed_positions` | closed trades |
| `profitable_trades` | closed trades with profit above 0 |
| `total_realized_pnl` | net profit or loss over all closed trades |
| `win_rate` | profitable ÷ closed (empty when there are no trades) |
| `is_active`, `fill_override` | the two switches above |

```sql
SELECT * FROM v_ticker_stats ORDER BY days_appeared DESC;
```

**`bot_events` rows:**

| event | when |
|---|---|
| `watchlist_screened` | every saved screener run, even one with no hits ("2026-11-25 run 15: 3 hits, skipped yfinance 2, screener 1.1.0"); a restart reads them to know which runs are done |
| `ticker_not_tradable` / `ticker_tradable` | a ticker switched off or back on by the daily sync, or a screener hit Alpaca can't trade (`docs/guides/order_review.md` section 3e) |
| `data_budget_capped` | the data API budget capped the list for the day (section 3g) |

The list itself isn't saved: a restart rebuilds it from the hits with `selected = 1` (section 3c).

---

## 6. When things go wrong

`screen` raises `ScreenerUnavailable` when the run can't tell a quiet day from an outage:

- FMP doesn't answer within `SCREENER_MAX_SECONDS` (or answers with something other than a list);
- FMP answered but none of its entries could be read (its format changed);
- the time limit passed before any candidate was checked (FMP answered late); a run that checked nothing isn't done;
- every candidate checked failed, when it checked at least 2 (`MIN_FAILED_FOR_OUTAGE`): one lone failure is more likely a new listing than an outage, so it's skipped and counted.

Then:

1. The list stays what it was; at the open that's the popular fill, built right away, so strategies don't wait on FMP ("Watchlist without the screener, which failed: ...").
2. The watchlist job's failure goes to **health** once, and its recovery once: only when a screen works again (a restore the next morning doesn't count, and nothing is reported working while a retry waits).
3. The screen is tried again after `SCREEN_RETRY_MINUTES` (not every tick: each failed try can cost up to 3 FMP calls, and FMP's free plan allows 250 a day), until it works or the last buy time. A failed save (database) waits the same way, so a database outage doesn't re-screen every tick.

**One bad candidate never stops the screen:** an FMP entry that can't be read, or whose symbol doesn't fit the ticker column (over 10 characters), is skipped as `unreadable`; a candidate whose lookup raised a network, yfinance or data error is skipped as `yfinance` (an empty yfinance history counts: yfinance swallows its own errors and answers empty); any other error (a bug) is skipped as `error`, with its traceback in `health.log`; candidates whose relative volume or float lookup wasn't started within `SCREENER_MAX_SECONDS`, or whose float lookup was still running at it, are skipped as `out_of_time`; FMP entries past `SCREENER_MAX_GAINERS` are never judged and are counted as `too_many` (a `health.log` warning too). When the one relative volume download fails as a whole, it's logged once and every candidate counts as a failed `yfinance` read (so 2 or more is an outage); a ticker it gave no bars for, and a lookup Yahoo refused for too many requests, count the same way. A symbol FMP lists twice is checked once. The counts go in the routine message and the run's `watchlist_screened` row. Too little history (a new listing) or no float is simply filtered out, not counted.

**The time limit:** FMP gets `SCREENER_MAX_SECONDS` for its answer: each try's timeout is cut to the time left, and a retry whose backoff wait would pass the limit isn't made. Only timeouts, connection errors and 429 / 5xx answers are tried again; another 4xx isn't, since retrying won't fix it. The candidates then share what's left: one relative volume download for all of them, then the float lookups of those that passed, up to `SCREENER_FLOAT_WORKERS` at once, in FMP's order. No float lookup starts after the limit, and the screen stops waiting at the limit for those still running: they have no timeout of their own (up to about `YFINANCE_INFO_SECONDS`), so they finish in the background and their answers are dropped. So the one known overrun is the relative volume download, which can't be stopped once started: every ticker's request runs at once (one thread each, not yfinance's default of twice the CPU count, which on a small machine would queue them in rounds), and each gets `YFINANCE_TIMEOUT_SECONDS`. FMP's timeout covers the connect and each read separately, so a very slow trickle of an answer can run a little past it too. The cycle runs before the watchlist in every tick, so exits in that tick aren't held back; the next tick may start late (`docs/guides/app.md` section 3c).

### Alerts

| what | where | how often |
|---|---|---|
| The screener failed (FMP or yfinance down) | health | once, and once when a screen works again |
| A run that counted as done had most candidates fail, or any ran out of time | health | once, and once when a later run is clean (section 3d) |
| The data API budget caps the list | critical | at every start while it holds (section 3g) |
| The data API budget couldn't be worked out | health | once, and once when it works |
| A bad setting | critical | at startup; it falls back (section 4) |

---

## 7. Known limits

- **A stock that becomes tradable after the morning sync** and is found by a later screen is switched off until the next morning's sync (buys only; it was never held).
- **Ranking is all-time:** tickers busy months ago can stay on top (section 3a).
- **The relative volume download can overrun the screen's time limit** by up to about `YFINANCE_TIMEOUT_SECONDS`, and float lookups cut off at the limit keep running in the background until yfinance answers (section 6).
- **Stopping the bot can wait on a cut-off float lookup:** Python waits for the lookup threads at exit, so a stop right after a slow screen can take up to about `YFINANCE_INFO_SECONDS` (yfinance's own request timeouts bound it). At most `SCREENER_FLOAT_WORKERS` lookups are cut off per screen. The same goes for an FMP request given up at its limit: its thread stops within about `FMP_TIMEOUT_SECONDS` once the answer's body is coming, but a sender that keeps the headers coming slowly can keep it longer.
- **The data API budget** doesn't count the labeler's after-close fetches (the market is closed). The trading API's limit is shared by the bot and the fill stream, and nothing splits it between them.
- **Short lists at first:** with no history the list is only the day's hits (section 3f).

---

## 8. Checking it

| test file | what it checks |
|---|---|
| `tests/unit/test_watchlist_builder.py` | `combine`, the order of hits and popular fill, the cap |
| `tests/unit/test_watchlist_screener.py` | the filters, relative volume, skipped causes, the time limit, `ScreenerUnavailable` |
| `tests/unit/test_watchlist_screener_secrets.py` | the FMP key comes only from the secret store; a missing key stops the screen before any request |
| `tests/unit/test_watchlist_timing.py` | `due_run`: missed runs collapse into one, the stop time, retries |
| `tests/unit/test_storage_watchlist.py` | the `watchlist_screened` detail and reading it back |
| `tests/unit/test_data_budget.py` | `estimate_data_calls` and `fit_tickers` |
| `tests/integration/test_watchlist_selection.py` | ranking, blacklisting, overrides, building and restoring after a restart, against a real database |
| `tests/integration/test_watchlist_storage.py` | saving tickers and hits, duplicates, a hit's run and screener version |
| `tests/integration/test_app_jobs.py` | the watchlist job: retries, failed restores, the budget cap |

To look at real data, `v_ticker_stats` (section 5) and `watchlist_history` through the reader helper.
