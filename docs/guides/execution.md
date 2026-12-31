# How Noctis Places Orders

A guide to the execution module: what the engine hands it, what it saves, how it talks to Alpaca, what happens when Alpaca doesn't answer, and what it hands back. Real values in the examples come from `tests/unit/test_orders.py`, `tests/unit/test_broker.py` and `tests/integration/test_place_order.py`.

**Words used here:**

- **Order:** an instruction to Alpaca to buy or sell. One order can fill in pieces (fills).
- **Bracket order:** a buy sent together with its two exits: a stop-loss below and a take-profit above (section 3d).
- **Leg:** one of a bracket's two exit orders.
- **Time in force:** how long an unfilled order stays live (`day`: until the close; `gtc`: until cancelled).
- **Tick:** the smallest price step Alpaca accepts (a cent at $1 or more).
- **Slippage:** the difference between the price the bot expected and the price it got.

**Files:**

| File | Job |
|---|---|
| `execution/__init__.py` | The front door. The rest of the bot imports only from here. |
| `execution/orders.py` | `place_order`: builds the order, saves it, retries, logs, alerts. |
| `execution/settle.py` | `settle_stuck_orders`: makes the saved orders match Alpaca after a failure (section 3f). |
| `execution/legs.py` | `save_legs`: saves a buy's stop and target rows, for both of them. |
| `execution/broker.py` | `AlpacaBroker`: the only code that calls alpaca-py to place, find or cancel orders. |
| `storage/orders.py` | The only code that reads and writes the `orders` table. |
| `execution/rate_limiter.py` | Every Alpaca call passes through it: rate limit, `api.log` line, and a timeout. It also counts calls for monitoring: calls in the last `WINDOW_SECONDS`, total calls, and Alpaca's last `X-RateLimit-Remaining` (a header that isn't a whole number is logged and skipped, never raised). Read them through `alpaca_client.api_usage(client)`. |
| `config/constants.py` | `TIME_IN_FORCE`, `ORDER_RETRY_WAITS`, `STUCK_ORDER_SECONDS`, `BRACKET_ASSET_CLASSES`, `ALPACA_TIMEOUT_SECONDS`. |

---

## 1. The big picture

```
 risk said yes (Decision.approved_quantity = 10)
   │
   ▼
 engine builds an OrderRequest ───► place_order(request, conn, broker)
                                      │
                                      ├─ 1. round stop / target to Alpaca's ticks
                                      ├─ 2. stop or target on the wrong side? → "skipped" (nothing saved or sent)
                                      ├─ 3. make the client_order_id
                                      ├─ 4. INSERT the row as "submitting" → COMMIT   ◄── before Alpaca hears anything
                                      ├─ 5. trades.log line
                                      ├─ 6. send to Alpaca, retrying safely
                                      │       ├─ answer     → trades.log line → save Alpaca's ID + status + the 2 legs → COMMIT
                                      │       ├─ rejected   → Discord alert → save the reason → COMMIT
                                      │       └─ no answer  → Discord alert → "unknown" → COMMIT
                                      ▼
                                   OrderResult (status, order_id, client_order_id, ...)

 once per cycle: settle_stuck_orders(conn, broker) settles anything left at "submitting" or "unknown"
```

`place_order` never raises because of something Alpaca did. A rejection or a missing answer comes back in the result's `status`. What Alpaca answered is logged to `trades.log` ("Alpaca has …", with its order id), and a rejection or no answer alerted, **before** it's saved, so a save that fails never hides which order it was. It only raises for a bug in the bot itself, such as a quantity of 0 (see section 3a), or for the database. A database error saving the row before the send is raised as it is: nothing was sent. One saving what Alpaca answered after the send (the answer and legs, a rejection, "unknown") is raised as `AnswerNotSaved`, a `pyodbc.Error` with the original's arguments, so every caller's `except pyodbc.Error` still catches it; the order may be at Alpaca with its record incomplete. The same error comes from `exits.close_position` when the legs it cancelled can't be saved (it wraps that save in `saving_the_answer`, also exported). A buy or signal sell records it as `order_answers` (`docs/guides/engine.md` section 6); a close from the exit sweep records `database_down` instead, which blocks only that cycle's buys. A lost connection is always raised as it is.

---

## 2. The front door

Other code imports only from `execution`:

| Name | What it does | Called by |
|---|---|---|
| `place_order(request, conn, broker)` | Saves, sends and records one order; returns an `OrderResult` (section 3c) | `engine/orders.py` (buys), `exits/close.py` (sells) |
| `OrderRequest`, `OrderResult` | What goes in and what comes out (section 3a, section 3b) | the engine and exits |
| `settle_stuck_orders(conn, broker)` | Settles rows left at `submitting` or `unknown` and saves missing legs (section 3f) | `engine/cycle.py`, the startup and audit jobs |
| `SettleWatch` | What settling already alerted; one is shared by all three callers | `engine/cycle.py` (`CycleState`) |
| `orders_blocking_buys(conn)` | The orders whose record may not match Alpaca (section 3f) | `engine/cycle.py` |
| `unsettled_orders(conn, now)` | The orders a settle had to leave unfinished | the `AUDIT` job |
| `bracket_prices_valid(price, stop, target)` | The exit-price rule, shared with the pre-order review (section 3c, step 2) | `order_review/checks.py` |
| `AnswerNotSaved`, `saving_the_answer` | The error for "sent, but Alpaca's answer couldn't be saved", and the wrapper that raises it | `engine/orders.py`, `exits/close.py` |
| `AlpacaBroker`, `BrokerUnavailable` | The only code that places, finds or cancels orders at Alpaca (section 3h) | `main.py`, `fill_stream.py`, `app/jobs.py` |

```python
from execution import AlpacaBroker, OrderRequest, place_order, settle_stuck_orders

broker = AlpacaBroker(trading_client)        # once at startup; trading_client from alpaca_client.py

settle_stuck_orders(conn, broker)            # start of every cycle

result = place_order(OrderRequest(
    strategy="momentum", strategy_id=4, ticker="AAPL", ticker_id=17,
    side="buy", quantity=10, holding_type="day",
    price=Decimal("5.00"),                   # the price risk sized with
    stop_price=Decimal("4.90"), target_price=Decimal("5.20"),
    signal_id=812,
), conn, broker)
```

`place_order` commits on its own (it has to: the row must be saved before the order is sent), so the caller doesn't commit after it.

### Who else uses it

| Module | Uses |
|---|---|
| Fill stream | updates `status` / `filled_*` from stream events; opens the position and sets `position_id` on the legs through `parent_order_id`; catches up fills missed while the bot was down |
| Risk | logs zero-quantity skips with budget, buying power and price |
| Pre-order review | counts `submitting` and `unknown` as open orders; runs `bracket_prices_valid` first |
| Exits | cancels a position's legs before a signal sell (`cancel_order`); end-of-day close through `place_order` (side `sell`, `signal_id = None`) |
| Engine | `settle_stuck_orders` every cycle, then `place_order` for each approved signal |

---

## 3a. What goes in: `OrderRequest`

| Field | Example | Notes |
|---|---|---|
| `strategy` | `"momentum"` | the strategy's `NAME`; goes into the `client_order_id` and the logs |
| `strategy_id`, `ticker_id` | `4`, `17` | database IDs for the row |
| `ticker` | `"AAPL"` | |
| `side` | `"buy"` / `"sell"` | |
| `quantity` | `10` | risk's `approved_quantity` |
| `holding_type` | `"day"` | picks the time in force (section 3c) |
| `price` | `Decimal("5.00")` | the price risk sized with; saved as `request_price` for slippage |
| `stop_price`, `target_price` | `4.90`, `5.20` | from the `Signal`; **required on buys**, `None` on sells |
| `signal_id` | `812` or `None` | `None` for orders no signal made (end-of-day close) |
| `position_id` | `None` | set on exit orders (`docs/guides/exits.md`) |

A request that can only come from a bug is refused when it's created, with a `ValueError`:

| Request | Error message starts with |
|---|---|
| `quantity=0` | `quantity 0 for AAPL isn't valid. Expected 1 or more; risk skips zero-quantity buys ...` |
| `side="short"` | `side 'short' isn't valid. Expected 'buy' or 'sell'` |
| `price=0` | `price 0 for AAPL isn't valid. Expected a number above 0` |
| `holding_type="scalp"` | `holding_type 'scalp' has no time in force. Expected one of ['day', 'swing']` |
| a buy with `stop_price=None` | `buy of AAPL has stop None and target ... Expected both, since every buy is a bracket order` |

A zero-quantity *skip* (budget too small for one share) is risk's job: it's saved as `zero_quantity` and logged by risk. It never reaches execution.

---

## 3b. What comes out: `OrderResult`

| `status` | Meaning | Other fields set | Saved? | Alert? |
|---|---|---|---|---|
| Alpaca's status, e.g. `accepted`, `new`, `pending_new`, `filled` | Alpaca has the order | `order_id`, `client_order_id`, `alpaca_order_id` | yes, + legs | no |
| `rejected` | Alpaca refused it (e.g. buying power) | `order_id`, `client_order_id`, `reject_reason` | yes | yes |
| `unknown` | no answer after every try, a refused retry that couldn't be looked up, or an order the fill stream saved while the send looked failed | `order_id`, `client_order_id` | yes | yes |
| `skipped` | stop or target on the wrong side of the price | `skip_reason = "invalid_exit_prices"` | **no** | no |

---

## 3c. Step by step, with real numbers

### Step 1: round stop and target to Alpaca's ticks

Alpaca accepts prices in whole cents at $1 or more, and in 4 decimals below $1. `round_to_tick` rounds halves **up** (Python's `round()` would round 2.5 to 2):

| Strategy's price | Rounded | Why |
|---|---|---|
| `5.0234` | `5.02` | cents |
| `5.025` | `5.03` | half goes up |
| `12.999` | `13.00` | |
| `0.51237` | `0.5124` | below $1: 4 decimals |
| `0.51235` | `0.5124` | half goes up |

### Step 2: check the exit prices

A long bracket needs the stop at least $0.01 **below** the price and the target at least $0.01 **above**. Otherwise Alpaca would reject it, so the bot skips it first (`exit_prices_valid`). Price $5.00:

| Stop | Target | Valid? |
|---|---|---|
| 4.90 | 5.20 | ✅ |
| 4.99 | 5.01 | ✅ (exactly one cent each side) |
| 5.00 | 5.20 | ❌ stop not below |
| 4.90 | 5.00 | ❌ target not above |
| 0 | 5.20 | ❌ stop must be above 0 |

A skip writes `Skipped momentum buy of AAPL: stop 5.00 or target 5.20 on the wrong side of price 5.00` to trades.log. Nothing is saved or sent. Skip code: `invalid_exit_prices` (it ranks right after `max_order_size`).

**One rule, two places:** `bracket_prices_valid(price, stop, target)` (on the front door) rounds the stop and target to the tick and applies the check above; a missing stop or target is invalid. The pre-order review runs it first (`check_exit_prices`), so a bad bracket is saved as a skipped signal; `place_order` keeps it as the backstop. Rounding can make a bracket invalid: at a price of $10.004 a target of $10.0141 rounds down to $10.01, under the price plus a cent ($10.014).

### Step 3: the `client_order_id`

```
momentum-AAPL-buy-20261028T143005Z-#A#A
└──┬───┘ └┬─┘ └┬┘ └──────┬───────┘ └┬─┘
strategy ticker side  UTC time      4 random hex (two orders in the same second still differ)
```

It's made **once** and reused on every retry. That's what makes retries safe (section 3e). It must fit Alpaca's 128 characters; a longer one raises `ValueError` ("shorten the strategy NAME").

| | `client_order_id` | `alpaca_order_id` |
|---|---|---|
| Made by | the bot, before sending | Alpaca, when it accepts |
| Example | `momentum-AAPL-buy-20261028T143005Z-#A#A` | `##A#####-####-#AAA-A#A#-##A#####A##A` |
| Exists | before sending | only after Alpaca answers |

Both end up on the same row. Alpaca can look an order up by either one, and every fill-stream event carries both.

### Step 4: save the row, then commit

Before anything is sent:

| order_id | client_order_id | alpaca_order_id | side | requested_quantity | request_price | status | parent_order_id |
|---|---|---|---|---|---|---|---|
| 41 | momentum-AAPL-buy-...-#A#A | NULL | buy | 10 | 5.0000 | **submitting** | NULL |

**Why first:** if the bot crashed between sending and saving, Alpaca would hold a real order the database knows nothing about. Saving first means the worst case is a row for an order Alpaca never got, and the stuck-order sweep (section 3f) fixes that.

### Step 5: the trades.log line

```
BUY momentum AAPL: 10 @ ~5.00 = $50.00 stop 4.90 target 5.20 (day, momentum-AAPL-buy-20261028T143005Z-#A#A)
```

There's no Discord message per buy. Trades go to Discord as an hourly digest (`docs/guides/discord.md`), read from the database. Discord gets only rejections and `unknown` orders right away.

### Step 6: send it, then save Alpaca's answer

A buy goes as a **bracket order** (section 3d), a sell as a plain market order. After Alpaca answers, row 41 is updated and the two legs are added:

| order_id | client_order_id | alpaca_order_id | side | order_type | request_price | status | parent_order_id |
|---|---|---|---|---|---|---|---|
| 41 | momentum-AAPL-buy-...-#A#A | alpaca-buy | buy | market | 5.0000 | **accepted** | NULL |
| 42 | (made by Alpaca) | alpaca-target | sell | limit | 5.2000 | held | **41** |
| 43 | (made by Alpaca) | alpaca-stop | sell | stop | 4.9000 | held | **41** |

- **Request columns** (`requested_quantity`, `request_price`, `order_type`, `time_in_force`) are written once and never change.
- **Alpaca's columns** (`alpaca_order_id`, `status`, `filled_quantity`, `filled_price`, `reject_reason`) are updated whenever Alpaca reports something. `filled_price − request_price` is slippage.
- A leg's `request_price` is its stop or limit price.
- `position_id` stays empty until the fill stream opens the position when the buy fills, and fills it in on rows 42 and 43 (found through `parent_order_id`).

**Time in force** comes from `TIME_IN_FORCE` by the request's `holding_type`, never hard-coded:

| `holding_type` | Time in force | Unfilled orders... |
|---|---|---|
| `day` | `day` | expire at the close |
| `swing` | `gtc` | stay live until filled or cancelled |

---

## 3d. Bracket orders

One call to Alpaca places three linked orders:

```
BUY 10 AAPL at market (the parent)
   │ fills at $5.00
   ├── SELL 10 at stop $4.90   (stop-loss leg, from signal.stop_price)
   └── SELL 10 at limit $5.20  (take-profit leg, from signal.target_price)
        when one leg fills, Alpaca cancels the other
```

- Both legs wait as `held` until the buy fills. Then the **target goes live** (`new`, sent to the exchange) and the **stop stays `held`**: Alpaca keeps it on its own side and sends it the moment the price hits the stop. Seen on paper Oct 30.
- **Alpaca watches the price every second** and the bot only every candle, so a stop at Alpaca reacts faster. It also keeps protecting the position if the bot crashes.
- A stop turns into a market order when hit, so it can fill a little worse than $4.90 (slippage).
- The legs use the parent's time in force. A **day** bracket's legs expire at the close, so the end-of-day close (15:50) must close day positions first, or they'd sit overnight with no stop.
- Before a signal sell, the exits module cancels the position's legs: they reserve the shares, and Alpaca would reject the sell.

---

## 3e. Retries: never buy twice

Every Alpaca call has a 10-second timeout (`ALPACA_TIMEOUT_SECONDS`). Without one, `requests` waits forever. How each failure is handled:

| Failure | Did Alpaca get the order? | broker.py raises | place_order |
|---|---|---|---|
| timeout / lost connection / an answer cut off on the way | unknown | `BrokerUnavailable` | look it up, then retry |
| an answer that can't be read (not JSON) | unknown | `AnswerUnreadable`, a `BrokerUnavailable` | look it up, then retry |
| 5xx (Alpaca's server error) | unknown | `BrokerUnavailable` | look it up, then retry |
| 429 after alpaca-py's own retries | no | `BrokerUnavailable` | look it up, then retry |
| 422 `client_order_id must be unique` | **yes**, earlier | `DuplicateOrder` | look it up and keep it |
| any other 4xx (403 buying power, 422 bad price) | no, refused | `OrderRejected` | save reason, alert, **never retry** |

The loop: up to 4 sends, waiting `ORDER_RETRY_WAITS = [1, 2, 4]` seconds between them (short first, doubling, with a hard cap so a late buy doesn't land at a stale price). **Before each retry it asks Alpaca whether the order already exists.**

Scenarios, as the tests run them:

```
A. Timeout, Alpaca never got it
   send ✗ timeout → wait 1 s → find: none → send again (same ID) ✓ accepted

B. Timeout, but Alpaca DID get it
   send ✗ timeout → wait 1 s → find: found it → keep it (no second send)

C. Timeout, and the lookup also fails
   send ✗ → wait 1 s → find ✗ → send again (same ID) → Alpaca: "client_order_id must be unique"
   → find: found it → keep it

D. Timeout, then the retry is rejected (the first send got through and used the buying power)
   send ✗ → wait 1 s → find: none → send again → 403 → find again: found it → keep it, not "rejected"

E. Timeout, then the retry is rejected and the lookup fails too
   send ✗ → wait 1 s → find: none → send again → 403 → find ✗ → "unknown", never "rejected": the first send may be in

F. Nothing works
   send ✗ → 1 s → find → send ✗ → 2 s → find → send ✗ → 4 s → find → send ✗
   → status "unknown" + alert; the sweep settles it next cycle
```

**The answer never moves a row back.** The fill stream can save the order's fill before `place_order` saves the older answer to the send. A final status stays, the filled count never goes down, an unfinished status that comes with fewer filled shares than the row has is older and ignored, and "rejected" or "unknown" is saved only on a row still at `submitting`. If the stream already saved the order, the row is kept, one alert says Alpaca has it, and the result is `unknown`, so its shares count as out.

Why resending is safe even when a lookup fails: Alpaca refuses a second order with the same `client_order_id`, and that refusal itself proves the first one got through.

---

## 3f. Stuck orders and missing legs: `settle_stuck_orders`

**Stuck orders.** Any row still at `submitting` or `unknown` more than `STUCK_ORDER_SECONDS` (60) after it was saved is looked up by its `client_order_id`:

| Alpaca says | Row becomes | Alert |
|---|---|---|
| has the order | Alpaca's status + ID, legs saved | one "settled" alert if it was `unknown` (closes the earlier one) |
| has no such order | `not_sent` | no |
| doesn't answer | unchanged; the pass stops and the rest wait for the next one | no |
| refuses the lookup (any 4xx but 404, 401 and 403) | unchanged; the others still settle; tried again next cycle | critical, once, and once when it settles |

A settled order keeps the status it was stuck at in `orders.settled_from` (`submitting` or `unknown`; migration 024), since its new status overwrites it: that's the only record that its answer was lost. Every other order leaves it NULL, including one the fill stream moved on while Alpaca was being asked.

The 60 seconds leave room for `place_order`'s own retries (up to ~45 s). The engine calls it at the start of every cycle, so the first cycle after a restart settles what the last run left.

**Missing legs.** When Alpaca's answer to a buy can't be saved, the fill stream can still move the buy on from `submitting`, and then its stop and target have no rows. The exits can't cancel a leg they don't know, and Alpaca refuses a sell while the legs hold the shares. So each pass also looks for bot buys with no leg rows that still work or hold shares, and asks Alpaca:

| Alpaca shows | What happens | Alert |
|---|---|---|
| the legs | Both are saved, linked to the buy **and to its position**; the buy's status never moves backwards | no |
| a leg whose fill was saved as a manual order, no trade yet | That row becomes the leg; the fill stream's retry then books the fill to the right position as `stop_loss` / `take_profit` | no |
| a leg already booked as a manual sell | Its row is linked to the buy; the trade stays as it is (`trades` never change) | critical, once: the order and the position it was booked to |
| the buy, with no legs (or no such order, for a buy that holds shares) | Nothing is sold or placed; buys stay blocked until legs appear or the position closes | critical, once, and once when it's over |
| no such order, and nothing was bought | The row becomes `not_sent`, so it stops blocking buys | critical, once |
| nothing: it doesn't answer | The pass stops; tried again next cycle | no |

A repaired leg is saved with what it already sold, so a close never sells those shares again.

**A stop that already ended.** If the stop expired, was cancelled or was rejected before it had a row, saving it protects nothing. When the buy still holds shares and no stop works at Alpaca, one critical alert says so ("... holds shares with no working stop at Alpaca. Check Alpaca."). Buys go on, as they do when a saved leg expires: the records match Alpaca again.

**"No such order" is checked before it's believed.** The row becomes `not_sent` only if its status and filled count didn't change while Alpaca was being asked (`storage.orders.mark_not_sent`), and a buy with missing legs only once it's older than `STUCK_ORDER_SECONDS`. Otherwise the next pass asks again.

Only the asset classes in `BRACKET_ASSET_CLASSES` are expected to have legs.

**One bad order never stops the rest.** An order whose answer can't be read (`AnswerUnreadable`), whose lookup Alpaca refuses (`LookupRefused`: any 4xx but 404, on either of `find_order`'s two calls; a 404 after the order was found is a refusal too, never "no such order"), or that the database refuses, is rolled back and alerted once ("Couldn't check an order: momentum buy AAPL. The bot retries every minute."; the log has the order's ID and the error), the others still settle, and one more alert says when it settles or no longer needs to.

**An outage stops the pass.** A lost connection is raised. When Alpaca doesn't answer (a timeout, a server error, a rate limit), the pass stops at that order and the rest wait for the next pass, since settling runs before the exits: asking about every order in turn could delay them by each lookup's timeout. 401 and 403 refuse the keys or the account, not one order, so they count as Alpaca not answering. The order that stopped a pass is asked about last in the next ones (`SettleWatch.stalled`, until Alpaca answers about it), so one order Alpaca never answers about can't stop the others from settling. A stopped pass sends no "can check this order again" or "No stop or target is missing any more" alert, since it didn't look at every order.

**Who waits for it.** `orders_blocking_buys` (orders at `submitting`, buys with missing legs, and orders a started close cancels that aren't final yet) blocks buys (`docs/guides/engine.md` section 6). `unsettled_orders` (`submitting`, `unknown`, missing legs) holds the end-of-day audit, except for a buy Alpaca confirmed has no legs: waiting can't fix that.

---

## 3g. The `orders.status` values

| Status | Set by | Meaning |
|---|---|---|
| `submitting` | the bot | saved, not yet answered |
| `unknown` | the bot | every try failed; outcome unknown |
| `not_sent` | the bot | Alpaca has no such order: it never got it (settling), or a close couldn't find it for 3 minutes in a row (`docs/guides/exits.md`). The second kind keeps its Alpaca ID and any shares it had filled |
| `rejected` | the bot (from Alpaca's error) | refused; see `reject_reason` |
| `held` | Alpaca | a bracket leg waiting for its buy to fill, or the stop leg waiting for its price after the fill |
| `new`, `accepted`, `pending_new`, `partially_filled`, `filled`, `canceled`, `expired`, ... | Alpaca | copied as reported |

There's no CHECK on `status`: Alpaca controls most of these values, and a new one must not break an insert.

**Open orders** for the pre-order review's "no open order for this ticker + strategy" check must include `submitting` and `unknown`. Otherwise an order whose outcome isn't known yet could be followed by a second buy.

---

## 3h. The broker layer (`broker.py`)

`AlpacaBroker` turns alpaca-py's objects into plain Python, so nothing else imports alpaca-py:

| alpaca-py gives | `BrokerOrder` has |
|---|---|
| `id = UUID('##A#####-...')` | `alpaca_order_id = '##A#####-...'` |
| `status = <OrderStatus.ACCEPTED: 'accepted'>` | `status = 'accepted'` |
| `qty = '10'`, `filled_qty = '0'` | `quantity = 10`, `filled_quantity = 0` |
| `filled_avg_price = '5.1299'` or `None` | `filled_price = Decimal('5.1299')` or `None` |
| `stop_price = '5.02'` | `stop_price = Decimal('5.02')` |
| `legs = [Order, Order]` or `None` | `legs = (BrokerOrder, BrokerOrder)` or `()` |

Methods: `submit_bracket_buy`, `submit_market_sell`, `find_order` (by `client_order_id`, then fetched again by Alpaca's ID with `nested=True` so the legs come with it; `None` if Alpaca has no such order) and `cancel_order` (exits and the paper checks).

---

## 4. Settings

| Setting | Value | Used for |
|---|---|---|
| `TIME_IN_FORCE` | `{"day": "day", "swing": "gtc"}` | time in force by holding type |
| `ORDER_RETRY_WAITS` | `[1, 2, 4]` | seconds between sends; tune from `api.log` after the paper run |
| `STUCK_ORDER_SECONDS` | `60` | how old a `submitting` / `unknown` row must be before the sweep touches it |
| `BRACKET_ASSET_CLASSES` | `["stock"]` | asset classes whose buys are sent with a stop and target, so missing legs are a problem |
| `ALPACA_TIMEOUT_SECONDS` | `10` | timeout on every Alpaca call |
| `TRADING_ACCOUNT_MAX_CALLS` | `{"paper": 200, "live": 200}` | Alpaca's trading-call limit a minute per account; the environment's `TRADING_MODE` picks the entry. Only the account's tier changes it, never the data plan |
| `TRADING_CALL_SHARES` | `{"bot": 0.7, "fill_stream": 0.2}` | each process's part of its account's limit: its trading client's rate limiter allows the share × the limit, rounded down (140 and 40), leaving 10% for dashboard trades and scripts. Both checked at startup (`docs/guides/app.md`) |

---

## 5. What it saves

One `orders` row per order, saved and committed **before** the order is sent (section 3c, step 4), then updated with what Alpaca answers; a bracket buy adds one row per leg, linked by `parent_order_id`. The statuses are in section 3g. Request columns are written once; Alpaca's columns change as Alpaca reports. `place_order` commits on its own, so its caller never commits after it. Fills, trades and positions are saved by the fill stream (`docs/guides/fill_stream.md`).

---

## 6. When things go wrong

| Failure | What happens | Alert |
|---|---|---|
| Stop or target on the wrong side of the price | `skipped` (`invalid_exit_prices`): nothing saved or sent | none (a trades.log line) |
| A request only a bug can make (quantity 0, no stop on a buy) | `OrderRequest` raises `ValueError` | as a bug in its caller |
| Alpaca doesn't answer | Looked up, then sent again with the same `client_order_id`, up to 4 times (section 3e); then `unknown` | critical; "settled" when the sweep finds it |
| Alpaca refuses the order | `rejected`, never retried | critical, one per order |
| The database fails saving the row before the send | Raised as it is: nothing was sent | by the caller |
| The database fails saving Alpaca's answer after the send | Raised as `AnswerNotSaved`; the order may be at Alpaca with its record incomplete. The engine blocks buys until settling has copied it from Alpaca (section 3f; `docs/guides/engine.md` section 6) | critical, from the failed-save alert |
| A lost connection | Raised as it is | by the caller |

`place_order` never raises because of something Alpaca did: a rejection or a missing answer comes back in the result's `status`, logged and alerted before it's saved.

### Rejections

`OrderRejected` → `status = 'rejected'`, Alpaca's message in `reject_reason` (cut to 256 characters), trades.log warning, and one Discord critical alert:

```
Order rejected: momentum buy 10 AAPL. Alpaca said: insufficient buying power
```

If the fill stream already saved the order, the rejection isn't real: the row stays, no "Order rejected" alert goes out, the ticker stays tradable, and the result is `unknown` (section 3e). If only the save fails, the alert still goes out.

The order is never retried, and the bot never crashes on it. Alpaca now rejects orders that would cause a margin deficit before they run, and those land here too.

---

## 7. Known limits

- **Duplicate wording:** `DUPLICATE_MESSAGE = "client_order_id must be unique"`, confirmed on paper Oct 30 (test 3).
- **Partial fills:** what Alpaca does with the legs when a buy fills only partly hasn't been seen on paper (fills are rarely partial). The fill stream adds every partial fill to the same position; the legs' quantities are Alpaca's.
- **Leg status in the database** is kept current by the fill stream (`docs/guides/fill_stream.md`).
- **`exit_reason`**: required on every sell `OrderRequest`, refused on buys; legs get `stop_loss` / `take_profit` from `LEG_EXIT_REASONS`.
- **A slow Alpaca delays the exits by one lookup:** settling stops at the first lookup Alpaca doesn't answer, but that one lookup (two calls, `ALPACA_TIMEOUT_SECONDS` each) still runs before the exits.
- **Database down:** no row means no order, for buys and sells alike: the end-of-day close doesn't sell without the database either (`docs/guides/exits.md` section 6).

---

## 8. Checking it

- `tests/unit/test_orders.py`: tick rounding, the exit price check, the `client_order_id` format, `OrderRequest` validation.
- `tests/unit/test_broker.py`: a fake alpaca-py client; every error mapping, the conversion to `BrokerOrder`, lookups, cancels, the session timeout.
- `tests/integration/test_place_order.py`: `place_order` and `settle_stuck_orders` on `noctis_test` with a `FakeBroker`. It includes scenarios A-E above, and a commit counter that proves the row is committed **before** the send.
- `tests/integration/test_settle.py`: one bad order, missing legs, legs saved as manual, buys with no legs at Alpaca, and what blocks buys or holds the audit.
- `tests/integration/test_order_storage.py` and `test_order_schema.py`: the SQL and migration `006`.
- `scripts/tools/paper_order_check.py`: real orders on the paper account (SPY, 1 share). It records its own fills (a catch-up after the buy and after the sell), so its position closes in `noctis_dev`.
