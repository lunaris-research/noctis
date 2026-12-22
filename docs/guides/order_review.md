# How Noctis Reviews an Order

A guide to the pre-order review: the last check between "risk said yes" and "send it to Alpaca". Risk asks *should we take this risk?*; the review asks *can this order go out right now, safely?* Numbers in the examples are the real settings.

**Words used here:**

- **Pre-order check:** a check right before an order goes out, about the market and the broker rather than money: is the market open, is the price still where the strategy saw it.
- **Facts:** the `OrderFacts` snapshot the checks read, built once per cycle.
- **Latest trade:** the last price a ticker actually traded at, used as "where is the price now".
- **Pending buy:** a buy sent to Alpaca that hasn't filled yet.
- **Skip code:** the saved reason a signal wasn't taken (`price_moved`, `market_closed`, ...).

**Files:**

| File | Job |
|---|---|
| `order_review/__init__.py` | The front door. Other code imports only from `order_review`. |
| `order_review/review.py` | `review_order`: runs risk's `decide()`, then the checks, and returns **one** answer; `merge_failures` adds the checks' failures to risk's in priority order (also used by the engine's sells without a snapshot). |
| `order_review/checks.py` | One function per check (skip code or `None`), the price check, `BUY_CHECKS` by holding type, `SELL_CHECKS`. |
| `order_review/facts.py` | The `OrderFacts` snapshot's shape. |
| `order_review/builder.py` | `build_order_facts`: reads the calendar, the database and one latest-trades request, once per cycle. |
| `order_review/records.py` | What the review writes: `save_order_review`, the log line, the alerts (`alert_closed_sell` is the one "sell skipped, market closed" message). |
| `data/prices.py` | `get_latest_trades`: the latest real trade per ticker (one request). A ticker whose trade can't be read is left out (its buy is `stale_price`); an answer it can't read at all is `PriceUnavailable`, like no answer. |
| `watchlist/tradable.py` | Keeps `tickers.is_active` in step with what Alpaca can trade. |
| `storage/orders.py` | `get_open_orders`, `get_pending_buys`. |
| `storage/order_reviews.py` | Saves an `order_reviews` row. |
| `config/constants.py` | Every limit in this guide. |

---

## 1. The big picture

Every cycle, the engine runs (`docs/guides/engine.md`):

```
 1. build_context(...)                         risk's snapshot, with pending buys
 2. build_order_facts(conn, data_client, now, calendar, buy_tickers, profile)
        → OrderFacts: today's hours, open orders, untradable tickers, the latest trade of each buy's ticker
 3. record_price_state(conn, facts)            one alert when prices stop coming, one when they're back
 4. for each signal:
        review = review_order(request, context, facts)
            = decide()  +  the checks for its side / holding type
            → one Decision with every failure (risk's first, then the checks')
        save the signal, save_risk_decision, save_order_review, log_review
        if approved: place_order(... price = review.price ...)
                     context = context.with_pending_buy(...)     so the next buy sees this one's money
```

`review_order` is **pure**: no database, no Alpaca, no clock. Everything it needs is in the two snapshots. That's why the backtester can call the same function with simulated facts (section 3f).

---

## 2. The front door

Other code imports only from `order_review`:

| Name | What it does | Called by |
|---|---|---|
| `review_order(request, context, facts)` | Risk's `decide` plus the checks for the signal's side and holding type, as one `OrderReview`; pure (section 3b) | `engine/review.py` |
| `build_order_facts(conn, data_client, now, calendar, buy_tickers, profile)` | Builds the cycle's `OrderFacts`; raises `OrderFactsUnavailable` when the database can't give them (section 3a) | `engine/review.py` |
| `record_price_state(conn, facts, alert)` | Saves and alerts the latest-price outage state, once per change | `engine/review.py` |
| `save_order_review(...)`, `log_review(...)` | The `order_reviews` row; the trades.log line | `engine/saving.py`, `engine/review.py` |
| `merge_failures(...)` | Adds failures found outside the review (the entry model, a sell without a snapshot) in priority order | `engine/review.py`, `engine/orders.py` |
| `alert_closed_sell(...)` | The one "sell skipped: market closed" alert | `engine/orders.py` |
| `OrderFacts`, `OpenOrder`, `TradePrice`, `PriceCheck`, `OrderReview` | The shapes going in and out | the engine, tests |

`tests/unit/test_order_review_contract.py` imports only from `order_review` and `risk`: a redesign of the checks must pass it unchanged.

---

## 3a. The facts

| Fact | Where it comes from | Alpaca calls per cycle |
|---|---|---|
| Today's open and close | the trading calendar (fetched once a day; knows holidays and early closes) | 0 |
| Open orders | `orders`: every order not done yet, bracket legs left out | 0 |
| Untradable tickers | `tickers.is_active = 0` | 0 |
| Latest trade per buy ticker | **one** batched request, from the plan's `price_feed` | 1 (0 if there are no buys) |

The price feed and how old a price may be come from the market data profile, so switching `MARKET_DATA_PLAN` switches them too:

| Plan | Strategy's price (candles) | Check price | `max_price_age_seconds` |
|---|---|---|---|
| `delayed` | SIP, 15 minutes old | **IEX** latest trade, real time | 900 (the plan's 15-minute lag) |
| `live` | SIP, real time | SIP latest trade | 60 (a placeholder until the live plan is measured) |

The limit is the same in every environment. On the delayed plan it's the 15-minute lag, never less (a unit test holds every profile to it): IEX rarely trades thin small caps, and with the 120 s measured on real gainers nearly every momentum buy was skipped as `stale_price`, though its last IEX trade was still newer than the candle the strategy decided on. At 900 s the check price is never older than that candle, so `price_moved` still compares real prices.

IEX is only used to answer "where is the price right now". Candles and volume stay SIP on both plans.

Every check uses the **real clock** (`as_of = now`), never the data clock: orders go out now.

---

## 3b. The checks, in priority order

| Code | Buys | Sells | Blocks when | Why |
|---|---|---|---|---|
| `invalid_exit_prices` | ✓ | | the buy has no stop or target, or its rounded stop or target is on the wrong side of the price it's sent at (`send_price`: the fresh trade, else the signal's price) | Alpaca would reject the bracket; better saved as skipped than as taken |
| `market_closed` | ✓ | ✓ | outside today's open → close, or a day the market is shut | Alpaca **queues** orders sent while closed and fills them at the next open, sized on old numbers |
| `too_late_to_buy` | ✓ | | within `LAST_BUY_MINUTES_BEFORE_CLOSE` (30) of **that day's** close, while the market is open (after the close only `market_closed` counts, so the cutoff's count isn't inflated) | a day buy at 15:48 is closed by the end-of-day close at 15:50: two spreads for two minutes |
| `not_tradable` | ✓ | | `tickers.is_active = 0` | Alpaca would reject it, with a critical alert each time |
| `open_order` | ✓ | ✓ | this strategy already has an order of the same side out for the ticker | a second buy = a position nobody meant to open; a second sell could open a short |
| `stale_price` | ✓ | | no trade, or the latest trade is older than `max_price_age_seconds` | no current price to check against (thin ticker, a halt longer than the age limit, or prices down) |
| `price_moved` | ✓ | | the fresh price moved more than half the way to the stop, up or down | the trade no longer looks like what the strategy saw |

They rank after every risk code, broadest cause first. `bad_data` (the candles behind the buy were bad; set by the engine before the review) ranks before all of them, `shadow` included. The order lives in one place, `SKIP_PRIORITY` in `config/constants.py`, and a test checks `skip_reasons.priority` in the database matches it.

**Why sells get only two checks** (`market_closed`, `open_order`): the worst sell isn't a loss, it's an accidental short. A sell is never stopped by price or tradability: skipping an exit because the price moved would trap the position exactly when we want out, and a delisted stock you hold still has to be sold.

**Early closes:** the cutoff is minutes before *that day's* close. On Nov 27, 2026 (13:00 close) day buys stop at 12:30, not 15:30. `last_buy_minutes()` is the one place the 30 is read, so making it a per-strategy setting later changes only that function.

---

## 3c. The price check, step by step

A strategy signals a buy of KTTA at **$4.10** with its stop at **$4.02** (2% of entry, the default).

```
 distance to the stop    = (4.10 - 4.02) / 4.10      = 1.95%
 allowed move            = 0.5 x 1.95%               = 0.98%      (MAX_PRICE_MOVE_OF_STOP = 0.5)
```

The latest IEX trade is **$4.32**, 12 seconds ago:

```
 fresh?                  12 s <= 900 s               yes
 move                    (4.32 - 4.10) / 4.10        = +5.4%
 5.4% > 0.98%            → skipped: price_moved
```

trades.log gets:

```
price_moved: momentum buy KTTA: signal $4.10, now $4.32 (+5.4%, limit 1.0%, 12 s old, limit 900 s)
```

If the trade had been $4.13 (+0.7%), the buy passes, and **risk sizes it at $4.13**, not $4.10, so the order is sized and checked against what it will really cost. `review.price` is that fresh price, and it's what `place_order` gets.

Three things to notice:
- **The limit follows each strategy's own stop.** A strategy with a 5% stop allows a 2.5% move. No extra setting.
- **Half the way, never all of it:** a move inside the limit can never already be past the stop, so Alpaca won't reject the bracket.
- **A stale price is only stale.** If the last trade is 10 minutes old, the move isn't judged at all: an old price says nothing about now.

A buy with no stop below its price never reaches the price check: `check_exit_prices` skips it first (`invalid_exit_prices`).

---

## 3d. Pending buys: money on its way

A buy sent but not filled yet isn't an **open position**, so counting only positions would miss it in two places:
- **Same cycle:** every signal is checked against the same snapshot. Three $50 buys could each see "$50 of room left" and all pass.
- **Between sending and the fill being recorded:** usually under a second, up to ~60 s through the catch-up, longer for an `unknown` order.

So:
- `build_context` reads every buy order not done yet: `PendingBuy` = unfilled shares × the price it was sized at.
- `exposure()` includes them, and `position_count()` counts one with no fill yet as a position.
- A partly filled buy isn't counted twice: its filled part is already a position, only the rest is pending.
- After each approved buy the cycle calls `context.with_pending_buy(...)`, a **new copy** of the snapshot, before the next signal. An order that couldn't be saved returns `context.with_failed_write("orders")` the same way, so every buy left in the cycle is blocked.

Example ($250 budget, $50 slots): five buys in one cycle each get approved and added as pending; the sixth sees $250 spoken for and is skipped with `budget_exhausted`.

---

## 3e. Tradable tickers

| Column | Owner | Means |
|---|---|---|
| `is_active` | **the bot** | Alpaca says it can be traded |
| `fill_override` | **you** | your blacklist / allow-list for the popular fill (0 = never, 1 = always, NULL = automatic) |

- **Once a day**, when the watchlist is built: one `get_all_assets` call, then `sync_tradable` sets `is_active` for every saved ticker **both ways** (0 when Alpaca can't trade it, 1 when it can again). Each change is a `bot_events` row (`ticker_not_tradable` / `ticker_tradable`) and one `health` note lists them. An empty answer from Alpaca changes nothing.
- A **new** screener hit Alpaca can't trade is kept off the watchlist too (`build_watchlist(..., tradable=...)`): its slot goes to the next popular ticker, and its `tickers` row is set to `is_active = 0` the same day (with a `ticker_not_tradable` row), so no flag is ever a day late. A rejected screener candidate Alpaca can't trade is switched off the same way (its `tickers` row exists because its `watchlist_history` row needs one).
- **Backstop:** if Alpaca rejects an order because the **asset** is "not tradable / not active" (the message must name the asset, so an account-level refusal never counts), that ticker is switched off at once, so no other strategy tries it again today.
- **Trading halts** have no check of their own: a halted stock has no new trades, so `stale_price` catches a halt longer than `max_price_age_seconds` (section 7 for shorter ones).
- `fill_override = 0` still only blocks the popular fill; a blacklisted ticker in today's gainers has news and gets its slot.

---

## 3f. Backtesting

The backtester calls the same `review_order` with simulated facts. The checks come in two kinds:

| Kind | Checks | In a backtest |
|---|---|---|
| **Trading rules**: change which trades happen | `market_closed`, `too_late_to_buy`, `open_order` | must run with real hours and the simulation's own orders, or the backtest takes trades live never would and looks better than it is |
| **Live plumbing**: protect against broker / data trouble | `stale_price`, `not_tradable` | pass on simulated facts (the price is the simulated one, every ticker tradable) |

And: on the delayed plan, live decides on a candle that closed ~15 minutes ago and fills at today's price. The backtest has to simulate that same lag (`lag_minutes` in the profile).

The cycle and the backtester both rely on `review_order`'s shape, so `tests/unit/test_order_review_contract.py` imports only from the `order_review` and `risk` packages: a redesign of the checks must pass it unchanged.

---

## 4. Settings

| Setting | Value | Where |
|---|---|---|
| `LAST_BUY_MINUTES_BEFORE_CLOSE` | `{"day": 30}` (swing later: no entry = until the close) | constants |
| `MAX_PRICE_MOVE_OF_STOP` | 0.5 | constants |
| `price_feed` | delayed `iex`, live `sip` | `MARKET_DATA_PROFILES` |
| `max_price_age_seconds` | delayed 900 (its lag), live 60 (**placeholder**) | `MARKET_DATA_PROFILES` |
| `SKIP_PRIORITY` | every skip code, broadest first | constants |

---

## 5. What it saves

One `order_reviews` row per reviewed **buy** (sells have no price check):

| Column | Example |
|---|---|
| `signal_price` | 4.10 |
| `check_price`, `check_price_at` | 4.32, 15:00:05 (both empty with `price_move` when there was no trade) |
| `price_feed` | `iex` |
| `price_move` | 0.053659 |
| `max_price_move` | 0.009756 |

Every failure, risk's and the review's, goes to `signal_skip_reasons` (one row each) and the top one to `signals.primary_skip_reason_id`.

Why it's worth keeping: **how far prices move between the signal and the order is the real cost of the delayed plan.** Compare it to the paid plan's price. And `orders.filled_price - check_price` is the slippage left after the check.

### Example analysis queries (SQL practice)

Checked on the test database.

**How far prices move by hour of the day (New York):**

```sql
SELECT DATEPART(HOUR, r.reviewed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time') AS ny_hour,
       COUNT(*)                                                      AS reviews,
       AVG(ABS(r.price_move))                                        AS avg_move,
       AVG(CASE WHEN ABS(r.price_move) > r.max_price_move THEN 1.0 ELSE 0 END) AS share_too_far
FROM order_reviews r
WHERE r.price_move IS NOT NULL
GROUP BY DATEPART(HOUR, r.reviewed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time')
ORDER BY ny_hour;
```

`AT TIME ZONE` twice: first "this naive time is UTC", then "show it in New York time" (handles daylight saving). `AVG` of a 1-or-0 column is a share: the fraction of reviews over the limit.

**Slippage after the check:**

```sql
SELECT t.ticker, r.check_price, o.filled_price,
       (o.filled_price - r.check_price) / r.check_price AS slippage
FROM order_reviews r
JOIN orders o  ON o.signal_id = r.signal_id AND o.side = 'buy' AND o.parent_order_id IS NULL
JOIN tickers t ON t.ticker_id = o.ticker_id
WHERE o.filled_price IS NOT NULL
ORDER BY slippage DESC;
```

**How often each check skipped a signal:**

```sql
SELECT sr.code, COUNT(DISTINCT ssr.signal_id) AS signals
FROM signal_skip_reasons ssr
JOIN skip_reasons sr ON sr.skip_reason_id = ssr.skip_reason_id
WHERE sr.code IN ('market_closed', 'too_late_to_buy', 'not_tradable', 'open_order', 'stale_price', 'price_moved')
GROUP BY sr.code
ORDER BY signals DESC;
```

**Your turn:** which tickers are skipped most often as `stale_price`? (Hint: start from the third query, add `signals` to reach the ticker, and keep only one code.)

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| The facts can't be built (the database didn't answer, or a bug) | No buy is reviewed this cycle; sells go out without the review, decided by the same rules (`docs/guides/engine.md` section 3c) | health, once, and once when they're back | The facts build again |
| Latest prices stop coming | Every buy is skipped as `stale_price`; sells still go out | health, once per outage, once when back (below) | Prices come back |
| A latest trade Alpaca sends can't be read | Only that ticker has no price: its buy is skipped as `stale_price` | none | — |
| The latest-price state can't be saved | Counted and alerted; the review goes on | health, once, and once when it saves | It saves again |
| A sell is skipped because the market is closed | Not sent | critical, one per sell | — |
| Alpaca rejects a buy because the asset isn't tradable | The ticker is switched off at once, with a `ticker_not_tradable` row (section 3e) | critical (the rejection alert, `docs/guides/execution.md`) | The next tradable sync finds it tradable |

### Alerts

| Case | Channel | |
|---|---|---|
| A **sell** skipped with `market_closed` | critical | should never happen; a day position could stay overnight with only its stop |
| Latest prices stop coming | health | once per outage (`prices_unavailable` row), once when back (`prices_available`); every buy is skipped as `stale_price`, sells still go out |
| `is_active` changes | health | one note per sync |

Everything else is saved and logged, not alerted: one trades.log line per signal the checks skipped. The hourly trades digest counts the skips by reason (`docs/guides/discord.md`).

---

## 7. Known limits

- **The live plan's 60 s is a guess.** `scripts/tools/iex_freshness_check.py` measures how old the last trade is on real gainers; the live plan's value should be measured with it when it's switched on.
- **IEX is thin.** IEX trades a small slice of the volume, so a small cap can go many minutes without an IEX trade. One with none in the 15 minutes is skipped as `stale_price`. The measurement shows how often.
- **On the delayed plan the check price can be 15 minutes old.** The buy is sized and its caps (order size, budget, buying power) are checked at that price, so a market fill can go over a cap by however far the price moved since. A thin ticker can also cross its stop after its last IEX trade; Alpaca may then refuse the bracket (`rejected`, one critical alert per order).
- **Short halts aren't caught on the delayed plan.** A volatility halt (usually 5 minutes) is shorter than the 900 s limit, so the last trade before it still counts as fresh. `price_moved` catches some of these (a halt follows a fast move), not all; the buy fills when trading resumes, possibly past its stop.
- **The check uses the last trade, not the quote.** The price you pay is the ask, a little above the last trade on a wide-spread small cap. Slippage (query 2) shows how much.
- **Open orders are up to ~60 s behind** when the stream misses an event (the catch-up fixes it).
- **Tradable status is checked once a day.** A change during the day is caught only by a rejection (the backstop).
- **Which buy gets the last slot** in a cycle: the engine reviews sells first, then buys in `engine.ordering.order_buys` order (`BUY_ORDER = "strategy_priority"`: `STRATEGY_PRIORITY` first, unlisted strategies by name, then ticker). Each placed buy is pending for the next one.
- **Exit prices:** `check_exit_prices` is the first buy check. It runs `execution.bracket_prices_valid` at the price the buy is sent at (`send_price`: the fresh trade, else the signal's price), so a buy whose rounded stop or target is on the wrong side is saved as skipped (`invalid_exit_prices`) instead of reaching `place_order`'s backstop after being saved as taken. A buy with no stop or target is skipped the same way.

---

## 8. Checking it

- `pytest tests/unit/test_order_review_contract.py tests/unit/test_order_review_checks.py tests/unit/test_order_review_config.py tests/unit/test_order_review_records.py`: the contract, every check, the price check's numbers, the priority order.
- `pytest tests/integration/test_order_review_storage.py tests/integration/test_order_review_schema.py` (SQL Express): the facts' queries and the `order_reviews` table.

```
python scripts/tools/iex_freshness_check.py             # market hours: ~10 minutes, read-only
python scripts/tools/iex_freshness_check.py --dry-run   # any time: one round
```

It prints, per ticker, how old the last IEX trade was, the share of buys that would pass at N = 30 / 60 / 90 / 120 / 180 / 300 s, a `price_moved` preview (IEX now vs the 15-minute-delayed price), and one real `OrderFacts` from the paper account and `noctis_dev`. Raw samples go to `scripts/reports/`.
