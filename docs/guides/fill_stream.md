# How Noctis Records Fills

A guide to the fill stream: the second process that listens to Alpaca and turns every order event into rows in `broker_events`, `orders`, `trades` and `positions`. Real messages in the examples come from the Oct 30 paper run (`tests/fixtures/stream_events_paper.json`); the numbers in the tables come from the tests.

**Words used here:**

- **Fill:** one execution of an order: some shares at one price. A 10-share buy can fill as 4 and then 6 (partial fills).
- **Trade update:** a message Alpaca's stream sends when an order changes: new, filled, canceled, expired.
- **Raw:** saved exactly as received, before the bot reads anything out of it.
- **Catch-up:** asking Alpaca for what the stream may have missed, every minute.
- **Position:** the shares one buy order opened, until they're all sold.
- **Realized P/L:** profit or loss locked in by actually selling.

**Files:**

| File | Job |
|---|---|
| `src/fill_stream.py` | Starts the process: `python src/fill_stream.py` |
| `fills/__init__.py` | The front door. Other code imports from here. |
| `fills/events.py` | Turns the three shapes Alpaca reports in (stream message, FILL activity, order lookup) into one `TradeUpdate`. |
| `fills/handler.py` | `handle_update`: applies one `TradeUpdate` to the database. `process_update`: saves it raw first, then handles it. |
| `fills/catch_up.py` | `catch_up`: finds what the stream missed. `retry_unhandled`: tries unfinished fills again. |
| `fills/stream.py` | `FillStream`: the listener thread, the once-a-minute loop, the alerts. |
| `storage/fills.py` | Every SQL statement the fill stream runs. |
| `execution/broker.py` | `get_order` (by Alpaca's ID) and `get_fill_activities`. |

---

## 1. The big picture

Two programs run side by side. They never talk to each other directly; they share the database.

```
 ┌──────────────── the bot (main.py) ─────────────────┐      ┌────────────── fill stream (this guide) ──────────────┐
 │  strategies → risk → place_order                    │      │  thread 1: listens to Alpaca's trade updates         │
 │     saves the order row, sends it to Alpaca          │      │     each message → save raw → handle → commit        │
 └─────────────────────┬───────────────────────────────┘      │  thread 2: every 60 s                                │
                       │ orders                                 │     catch-up (missed fills + statuses) + retry      │
                       ▼                                        └──────────────┬───────────────────────────────────────┘
              ┌──────────────────────── database ──────────────────────────────▼──┐
              │ orders  (the bot writes the request, the stream Alpaca's columns)   │
              │ broker_events  (the stream: every message, unchanged)               │
              │ trades  (one row per fill)          positions  (open / close)       │
              └─────────────────────────────────────────────────────────────────────┘
```

Why a separate process: listening to the stream blocks forever, and a crash in the trading cycle must never stop fills from being recorded.

---

## 2. The front door

Other code imports only from `fills`:

| Name | What it does | Called by |
|---|---|---|
| `process_update(conn, update, now)` | Saves one update raw, then handles it; returns a `HandleResult` (section 3h). The only way into the fill handler | the stream, the catch-ups, the end-of-day audit |
| `handle_update(conn, update, now)` | Applies one update to `orders`, `trades` and `positions`, without saving it raw | `process_update`, the retry pass |
| `catch_up(conn, broker, now)` | Records what the stream missed, then retries unfinished fills (section 3g) | the fill stream every minute; the bot at startup and before the audit (`app/state.py`) |
| `retry_unhandled(conn, now)` | Handles again every saved fill with no trade yet | `catch_up` |
| `from_stream`, `from_activity`, `TradeUpdate` | Turn a stream message or a FILL activity into one `TradeUpdate` (section 3a) | the stream, the catch-up, the audit |

Positions and trades are written **only** here, from real fills (`docs/protections.md`).

### Running it

```powershell
python src/fill_stream.py
```

Run it with the same environment as the bot (`python src/fill_stream.py --env dev`): it loads the same settings file and secret store (`TRADING_MODE` picks the paper or live keys; `docs/guides/credentials.md`), refuses to start on the same identity checks (exit 78), starts the same way as the bot (`app.start_process("fill_stream")`: settings check, Discord routing for the fill stream, a `bot_started` row "fill_stream started on dev (paper) (commit ...)", the health reader), waits for its Alpaca keys if they're missing, then runs until stopped. A missing `DB_PASSWORD` is alerted like an unreachable database (the stream keeps listening, the catch-up tries every minute). If the listener thread dies, the process exits with code 1 so systemd restarts it.

To check it on the paper account: `python scripts/tools/paper_fill_check.py` (see section 8).

---

## 3a. One message, start to finish

A buy fill from the paper account, shortened. The IDs are masked (a letter is `A`, a digit `#`) and the time is made up:

```json
{
  "event": "fill",
  "execution_id": "#A###A#A-A#AA-###A-A#A#-##A###A#AA##",
  "timestamp": "2026-01-05T15:30:00.123456789Z",
  "price": "755.22",
  "qty": "1",
  "order": {
    "id": "A#A#A##A-AAA#-##AA-AA##-##A#A######A",
    "client_order_id": "paper_check-SPY-buy-20260105T152959Z-A###",
    "symbol": "SPY", "side": "buy", "order_type": "market",
    "qty": "1", "filled_qty": "1", "filled_avg_price": "755.22", "status": "filled"
  }
}
```

**Step 1: read it** (`from_stream`). Strings become numbers, the time becomes UTC without nanoseconds:

| `TradeUpdate` field | value | means |
|---|---|---|
| `event_type` | `fill` | what happened |
| `execution_id` | `#A###A#A-...` | **this fill's unique ID** (only a fill ID on fill events) |
| `fill_quantity`, `fill_price` | `1`, `755.22` | **this** fill |
| `filled_quantity`, `filled_price` | `1`, `755.22` | the **whole order** so far |
| `event_at` | `2026-01-05 15:30:00.123456` | Alpaca's time, UTC |

Two prices on purpose: with partial fills, `fill_price` is each piece and `filled_price` is the running average. A fill found by the catch-up has no average price, so `orders.filled_price` is then worked out from the order's own trades (shares x price, divided by shares).

**Step 2: save it raw, commit.** One `broker_events` row, with the whole message in `raw_json`. Nothing can lose it after this.

**Step 3: handle it, in one transaction** (all or nothing):

```
find the order row ── by Alpaca's ID, else by client_order_id
   │
   ├─ update its status / filled columns (never backwards, section 3f)
   ├─ a leg without a position? copy the buy's (section 3c)
   └─ a fill?
        ├─ already in trades → "duplicate", stop
        ├─ buy  → open or add to the position, insert the trade   (section 3b)
        └─ sell → insert the trade, close the position at 0 shares (section 3d)
   │
 COMMIT, then send any alerts
```

If anything in step 3 fails, it's rolled back, logged, alerted, and the retry pass tries again within a minute (section 3g). The listener keeps going.

---

## 3b. Buys open positions

**One buy order = one position.** On the buy's first fill a `positions` row is inserted, and the buy (and its legs) get its `position_id`.

Two partial fills of one 10-share buy (`test_partial_fills_build_one_position_with_a_weighted_average`):

| event | fill | `entry_quantity` | `avg_entry_price` |
|---|---|---|---|
| partial_fill | 4 @ 5.00 | 4 | 5.00 |
| fill | 6 @ 5.10 | 10 | **5.06** |

5.06 is the **weighted average**: each price counts as many times as its shares, (4 × 5.00 + 6 × 5.10) / 10. The SQL (`add_to_position`):

```sql
UPDATE positions SET
    avg_entry_price = (entry_quantity * avg_entry_price + ? * ?) / (entry_quantity + ?),
    entry_quantity  = entry_quantity + ?
WHERE position_id = ?
```

Both `SET` lines read the row **as it was before** the update, so `entry_quantity` on the first line is the old 4, not the new 10.

`time_frame` and `holding_type` come from the signal, or from the strategy's defaults when there's no signal (`get_entry_defaults`).

Why build this ourselves: Alpaca keeps **one** position per ticker. If momentum and ict both hold SPY, only the bot's rows know who owns which shares.

---

## 3c. Bracket legs find their position

A bracket buy is 3 rows: the buy, the target leg (`limit`) and the stop leg (`stop`). When the buy fills, both legs get the buy's `position_id`, so a later stop fill knows which position it closes.

**The race:** the Oct 30 buy filled 0.6 s after it was sent. `place_order` saves the leg rows after Alpaca answers, so the fill can arrive first:

```
Bot:     insert buy ─► send ─► ............ ─► save legs
Stream:              fill arrives ─► link legs (0 rows, not saved yet)
```

**The fix:** whenever any leg event arrives and that leg has no `position_id`, it copies its parent's. What Alpaca sends after the fill (seen on paper): the target goes `accepted` → `new`, and the **stop stays `held`** (Alpaca keeps it on its side until the price hits it). So the target links within a second, and the stop links on its own fill or cancel, before that fill is handled.

---

## 3d. Sells close positions

Every bot sell order carries its reason in `orders.exit_reason` (migration `007`):

| sell order | `exit_reason` | written by |
|---|---|---|
| stop leg | `stop_loss` | `place_order` or settling (`save_legs`) |
| target leg | `take_profit` | `place_order` or settling (`save_legs`) |
| market sell | `signal`, `end_of_day`, `kill_switch` | the engine and exits (required on every sell `OrderRequest`) |
| an order the bot didn't make | `manual` | the fill stream (section 3e) |

After each sell fill, shares held are **calculated** from `trades`, never stored:

```sql
SELECT COALESCE(SUM(CASE WHEN side = 'sell' THEN -quantity ELSE quantity END), 0) AS shares_held, ...
FROM trades WHERE position_id = ?
```

At 0 shares the position closes. A stop fill (`test_stop_fill_closes_the_position_with_its_reason_and_pnl`):

| trade | side | qty | price | money |
|---|---|---|---|---|
| 1 | buy | 10 | 5.00 | −50.00 |
| 2 | sell (stop) | 10 | 4.90 | +49.00 |
| | | | **realized P/L** | **−1.00** |

The position becomes `closed`, `closed_at` = the sell's fill time, `exit_reason` = `stop_loss`. **Realized** = locked in by actually selling. A partial sell only adds the trade; the position stays `open`.

---

## 3e. Trades the bot didn't make

A fill whose order has no row (you traded in the Alpaca dashboard):

1. **Wait first.** `place_order` saves its rows before sending, and legs within about a minute, so a missing row may just be late. The fill waits up to `UNKNOWN_ORDER_WAIT_SECONDS = 180`, retried every minute.
2. **Still no row:** an `orders` row is created under the `manual` strategy, the fill is handled as usual, and one Discord note goes to `trades` for the position's holding type (`manual` defaults to `swing`, so `*-swing-trades`): `Manual trade recorded: buy 3 AAPL @ 5.01 (alpaca-dashboard-1)`. Each alert is an `Alert(kind, message, asset)` sent through `notifications.send` after the commit.
3. **A manual buy** opens a `manual` position (`swing`, so the end-of-day close never touches it).
4. **A manual sell** takes shares from a `manual` position in that ticker first, otherwise from the bot's **oldest** open position, closed with `exit_reason = manual`. It locks the ticker's open positions first (`lock_open_positions_for_ticker`), so a fill of one of them the other process is saving is counted before it picks.
5. **One manual sell bigger than that position** (it would span two positions) can't be one `trades` row, because the fill ID is UNIQUE. Nothing is recorded, a critical alert says to fix it by hand, and reconciliation's share-count check blocks buys until then.

---

## 3f. Order statuses never go backwards

Every event carries the full order, so the stream copies Alpaca's `status`, `filled_quantity` and `filled_price` onto the row each time. The stream and the catch-up can deliver an **older** event after a newer one, so the update never moves backwards (`update_order_from_broker`):

| row now | late event says | row after |
|---|---|---|
| `filled`, 10 @ 5.02 | `new`, 0 | `filled`, 10 @ 5.02 (final statuses are kept) |
| `partially_filled`, 10 | `partially_filled`, 4 | 10 (filled quantity never goes down) |
| `partially_filled`, 4 | `new`, 0 | `partially_filled`, 4 (fewer filled shares means the event is older, so its status is ignored) |
| filled @ 5.02 | price unknown (a catch-up activity) | 5.02 (a missing price keeps the saved one) |

Final statuses: `filled`, `canceled`, `expired`, `rejected`, `replaced`.

**Which status events alert:**

| event | alert |
|---|---|
| target canceled because the stop filled (or the reverse) | none, it's normal |
| `rejected` after Alpaca had accepted the order | critical, plus `reject_reason` saved; once (not when the row already has a reason) |
| a leg `expired` while its position is still open | critical: it names what's gone, the stop or the target, at Alpaca overnight |
| anything else | none, just saved |

---

## 3g. Catching up and retrying

The stream **never replays**. Anything sent while the process is down, or during a silent reconnect, is gone from the stream. So every 60 seconds (and right after startup) the second thread runs `catch_up`. The minute counts from one catch-up's start to the next, so the time the catch-up and the heartbeat take doesn't add up into a skipped heartbeat each hour; a catch-up longer than a minute starts the next at once. The minute is timed on a monotonic clock, so a time sync setting the wall clock back can't stretch it:

```
1. fills     ask Alpaca for FILL activities since (start of the last finished catch-up − 5 min)
             each fill not yet in broker_events → save raw as "catch_up_fill" → handle (same code as the stream)
2. statuses  look up every order not in a final status (mostly stop legs)
             changed? → save raw as "catch_up_status" → handle
3. retry     every saved fill with no trades row yet → handle again
```

**Where it starts.** The fill stream saves when its last catch-up that ran to the end started, in the one-row table `fill_catch_up` (migration 021). The next one starts 5 minutes before that. A catch-up that fails doesn't move it, so a fill missed during an outage is still found after the stream has saved newer events. If the newest saved event is older than that time, it starts from the event: a fill Alpaca lists late is then still found in a quiet hour. Until one has finished, it starts from the newest saved event. A time later than now (the clock ran ahead) counts as now, and the next save corrects it. If the time can't be saved, that's alerted once; the next catch-up only asks for more fills again, so none is lost.

**Why the IDs line up:** an activity's ID is `<timestamp>::<execution_id>`, so the part after `::` is the same fill ID the stream sends (checked on paper):

```
stream execution_id:  #A###A#A-A#AA-###A-A#A#-##A###A#AA##
activity id:          #################::#A###A#A-A#AA-###A-A#A#-##A###A#AA##
```

So `trades.alpaca_fill_id` is UNIQUE across the stream, the catch-up and the end-of-day audit (which records a fill both missed through this same code, saved as `audit_fill`; `docs/guides/audit.md`), and one fill can never become two trades.

**Two processes at once.** The bot also runs the catch-up once at startup, so it and the fill stream can handle fills at the same moment. Only a refusal by `uq_trades_alpaca_fill_id` counts as a quiet `duplicate`; any other unique violation is `failed` (alerted, retried every minute), so an unrecorded fill is never hidden. And `handle_update` reads the order's `position_id` again after its `UPDATE` has locked the order row: a second partial fill of one order adds to the position the other process just opened instead of opening a second one.

**The retry pass finds unfinished fills with a `LEFT JOIN`:**

```sql
SELECT e.broker_event_id, e.event_type, e.raw_json
FROM broker_events e
LEFT JOIN trades t ON t.alpaca_fill_id = e.execution_id
WHERE e.event_type IN ('fill', 'partial_fill', 'catch_up_fill', 'audit_fill')
  AND e.alpaca_order_id IS NOT NULL AND t.trade_id IS NULL
```

No "handled" flag is needed (and `broker_events` can't be updated anyway: it's append-only).

**Unreadable input never stops a catch-up** (only a whole list of fills that can't be read does, alerted once and once when it ends; no answer at all is only logged)**:** an activity the catch-up can't read is skipped and alerted once, with one more alert when that ends. It also holds the saved time back, so every catch-up asks for it again for a day (`CATCH_UP_HOLD_HOURS`); the end-of-day audit saves it as an `unreadable_activity` failure. Likewise the retry pass skips a saved fill it can't rebuild (missing fields, not a record, a garbled number) and goes on to the next. An order Alpaca answers unreadably is alerted once, and once when it's over; the orders after it are still checked.

**An option.** The bot trades stocks; an option's symbol (OCC format, e.g. `AAPL261120C00150000`) is longer than the 10-character ticker columns. `process_update` keeps any update for such a symbol (or an empty one) raw only, with no ticker: a fill as `untracked_` + its own type (`untracked_fill`, `untracked_partial_fill`, `untracked_catch_up_fill`, so the row says which message shape it holds), any other event (new, canceled) under its own type with no alert (only fills change the records; an option order that never fills isn't alerted). Nothing else is recorded: no order, trade or position. The fill's critical alert names the side, quantity, symbol and time; the log line adds the price, order ID and fill ID, so each fill alerts once and can be found in `broker_events`; a fill saved again (a redelivery, the catch-up after the stream) is saved raw again with no second alert. `fill_seen` counts every `untracked_...` type, so the catch-up doesn't find it again every minute, and the retry pass never handles it. The catch-up counts these fills separately ("fills kept raw only"), not as missed fills. A symbol that's missing (`None`) still takes the normal path. **This gate is by symbol length, not asset class:** it's replaced when options are supported.

**Part of a share** (only from manual dashboard trades). The records hold whole shares. A fill counts as the whole shares it adds to its **order's** total, so the parts of one order add up:

| fill | order's total | whole shares so far | recorded |
|---|---|---|---|
| 0.75 | 0.75 | 0 | nothing: kept raw only |
| 0.75 | 1.50 | 1 | 1 share |
| 0.50 | 2.00 | 2 | 1 share |

A fill recorded as another number than it was gets a critical alert. A fill that completes no whole share is kept raw only, as `untracked_` + its own type with its ticker, and alerted once. The end-of-day audit reports both (`quantity_mismatch`, `missing_in_db`) until you resolve them by hand.

**A buy fill handled after the sell.** Fills can arrive out of order. If a late buy fill brings an open position to 0 shares, the position closes with its last sell's reason. If it leaves shares in a position that already closed, the position is opened again with a critical alert: those shares may have no stop at Alpaca. If the bot's close of it had a saved start, that start moves to now and the bot sells the shares in its next cycle; otherwise only the next close does (the alert says "The bot sells them while the market is open." or "Check Alpaca now.").

**A message the stream couldn't read** (a missing field, a garbled number, not a record at all) is saved raw with no `alpaca_order_id`. The retry pass and `fill_seen` leave such rows out, so the catch-up doesn't count that fill as seen: it records it from Alpaca's FILL activity (saved as `catch_up_fill`), and the end-of-day audit does the same if the catch-up missed it.

When a catch-up found anything, it writes a `bot_events` row (`fill_catch_up`, e.g. "1 missed fills, 2 status changes, 0 fills retried, 0 fills kept raw only"), with the process that ran it: `fill_stream` for the stream's, `bot` for the bot's at startup and before each audit. The bot saves its row on its own connection, so a row that can't be saved is only logged and never stops the audit.

**When a catch-up can't run** (alert on change): the first catch-up that can't reach the database sends one critical alert ("The fill stream can't reach the database. It retries every minute."), and the first that fails on anything else sends one ("The fill stream couldn't check for missed fills. It retries every minute."). Later failures stay quiet, even with a different error, until a catch-up runs to the end: then one critical line says so for each problem that was open ("reaches the database again", "checks for missed fills again"), and a new failure alerts again. Opening a connection isn't enough to say the database is back. Alpaca not answering is only logged, and neither opens nor ends a problem. A fill the catch-up couldn't handle is alerted on its own, so "checks for missed fills again" can arrive with one. A catch-up connection that won't close is logged as a warning, never raised out of the loop.

---

## 3h. What each update can end as

`handle_update` returns a `HandleResult(outcome, alerts)`. Alerts are sent only **after** the commit, and each one only once per run (a fill retried every minute doesn't repeat its alert).

| outcome | means | what happens next |
|---|---|---|
| `handled` | rows written | nothing |
| `duplicate` | this fill already has its trade | nothing |
| `waiting` | fill for an order with no row yet | retried each minute; manual after 180 s |
| `no_order` | a non-fill event for an order the bot doesn't have | nothing |
| `unresolved` | needs a person (spanning manual sell, sell with no position or reason, ...) | critical alert; stays unhandled |
| `failed` | an error; rolled back | critical alert; retried each minute |

---

## 4. Settings

All in `config/constants.py`:

| setting | value | why |
|---|---|---|
| `CATCH_UP_SECONDS` | 60 | the cycle runs each minute, so the database is stale for at most about one cycle |
| `CATCH_UP_MARGIN_SECONDS` | 300 | the catch-up starts 5 minutes before the last finished one, so nothing near the edge is missed |
| `CATCH_UP_HOLD_HOURS` | 24 | how long a fill the catch-up can't read keeps being asked for; by then an end-of-day audit has saved it |
| `UNKNOWN_ORDER_WAIT_SECONDS` | 180 | how long a fill waits for its order row before it's called manual |
| `ACTIVITY_PAGE_SIZE` | 100 | Alpaca's maximum page of activities |
| `TRADING_CALL_SHARES["fill_stream"]` | 0.2 | its share of the account's trading calls a minute (40 of 200), enough for a full catch-up (one activities page plus a lookup per open order: 21 with 10 positions and their legs); the stream itself is a websocket and isn't counted, only the catch-up and order lookups are (`docs/guides/execution.md` section 4) |

Nothing here depends on `MARKET_DATA_PLAN`: the trade-updates stream and Alpaca's stop / target fills are real time on every plan.

---

## 5. What it saves

Every row keeps what's needed to rebuild what happened later, which is what model training needs (ML-ready rule).

| table | one row per | useful columns |
|---|---|---|
| `broker_events` | message from Alpaca | `event_type`, `event_at` (Alpaca's time) vs `received_at` (ours) = stream delay, `raw_json` |
| `trades` | fill | `fill_price`, `quantity`, `filled_at`, `exit_reason`, `position_id`, `order_id` |
| `positions` | buy order | `opened_at`, `closed_at`, `avg_entry_price`, `realized_pnl`, `exit_reason`, `signal_id`; `closing_started_at`, `closing_reason`, `closing_signal_id` = a close the bot started (written by exits) |
| `orders` | order (buy, leg, sell) | `request_price` vs `filled_price` = slippage, `exit_reason` |

Some queries to practice on:

```sql
-- Realized P/L per strategy and exit reason
SELECT s.strategy, p.exit_reason, COUNT(*) AS positions, SUM(p.realized_pnl) AS pnl
FROM positions p JOIN strategies s ON s.strategy_id = p.strategy_id
WHERE p.[status] = 'closed'
GROUP BY s.strategy, p.exit_reason;

-- Slippage on buys: what we paid vs the price risk sized with
SELECT o.client_order_id, o.request_price, o.filled_price, o.filled_price - o.request_price AS slippage
FROM orders o
WHERE o.side = 'buy' AND o.order_type = 'market' AND o.filled_price IS NOT NULL;

-- Stream delay: how long Alpaca's messages take to reach us
SELECT AVG(DATEDIFF(MILLISECOND, event_at, received_at)) AS avg_delay_ms
FROM broker_events
WHERE event_type IN ('fill', 'partial_fill');

-- How many fills came from the catch-up instead of the stream, per day
SELECT CAST(received_at AS DATE) AS day, COUNT(*) AS caught_up
FROM broker_events WHERE event_type = 'catch_up_fill'
GROUP BY CAST(received_at AS DATE);
```

---

## 6. When things go wrong

**The stream never crashes on bad input**: every failure is saved, alerted once, and retried.

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| A message that can't be read | Saved raw with no order ID; the catch-up records the fill from Alpaca's activity (section 3g) | critical | The catch-up finds the fill |
| Handling a fill fails | Rolled back; the raw row stays, and the retry pass tries again every minute | critical, once per run | The fill is handled |
| A fill for an order with no row yet | Waits up to `UNKNOWN_ORDER_WAIT_SECONDS`, then recorded as manual (section 3e) | the manual trade note | The row appears, or the wait ends |
| A case that needs a person (a manual sell spanning two positions, a sell with no position) | Left unhandled (`unresolved`); reconciliation blocks the ticker's buys | critical, once per run | It's fixed by hand |
| A fill for an option | Kept raw only, with no ticker (section 3g) | critical, once per fill | Options are supported |
| A fill with part of a share | The whole shares it adds to its order are recorded; one that completes none is kept raw only (section 3g) | critical, once per fill | Fixed by hand |
| A fill or an order the catch-up can't read | Skipped; asked for again every minute, a fill for a day (section 3g) | critical, once, and once when it's over | It can be read, or the day is over |
| Where the catch-up got to can't be saved | The next one asks for the same fills again | critical, once, and once when it's saved again | It's saved |
| A buy fill that arrives after its position closed | The position is opened again (section 3g) | critical | It closes again |
| The database can't be reached | The event is alerted; the stream keeps listening; the catch-up finds it later | critical, once, and once when it works again | A catch-up runs to the end |
| A catch-up fails on anything else | Logged; tried again every minute | critical, once, and once when it works again | A catch-up runs to the end |
| The listener stops | A `bot_crashed` row, then exit code 1 so the process is restarted | critical | The process restarts |

Alpaca not answering a catch-up is only logged: the next minute tries again.

---

## 7. Known limits

- **A long bot outage right after a buy.** If the bot dies before saving the legs, stays down over 3 minutes, and a leg fills meanwhile, that fill is recorded as `manual`. systemd restarts the bot in seconds, so this needs two failures at once. If the buy's position is still open, settling links the leg to its buy and alerts (`docs/guides/execution.md` section 3f); reconciliation and the end-of-day audit would flag it too.
- **The first catch-up on a database only reads today's fills.** Older missed fills are the end-of-day audit's job: its catch-up records them as `audit_fill`.
- **This PC's clock runs behind Alpaca's** by at least 0.56 s (measured Nov 2), so the stream delay query in section 5 comes out negative here. Only that query is affected; it needs a server with a synced clock to mean anything.
- **Unresolved fills are retried every minute until fixed by hand**: one alert per run, an info log line each minute.
- **Fractional shares** (only possible from manual dashboard trades) don't fit the whole-number quantity columns: the parts of one order add up to whole shares, and what's left over is alerted, never recorded (section 3g).
- **`max_gain` / `max_loss`** on positions stay empty (they need price tracking). **Fees** are saved by the end-of-day audit in `account_activities` and counted in its cash check; `realized_pnl` stays fill prices only (a fees view comes later). The column keeps the profit as it was when the position closed; the profit views and risk read `v_position_pnl`, which follows corrected trades. When a closed position's fills don't add up (bought and sold shares differ), the view falls back to the stored value and shows `from_fills = 0`: check those trades.

---

## 8. Checking it

| file | what it proves |
|---|---|
| `tests/unit/test_fills_events.py` | the parser on the real Oct 30 messages, incl. activity ID = stream ID |
| `tests/unit/test_broker.py` | `get_order` and `get_fill_activities` (paging, errors) |
| `tests/integration/test_fill_storage.py` | the SQL: never-backwards update, weighted average, totals, the `LEFT JOIN`, manual-first order |
| `tests/integration/test_fill_handler.py` | sections 3b-3f, one behavior per test |
| `tests/integration/test_fill_catch_up.py` | missed fills, missed statuses, retries, where the catch-up starts |
| `tests/integration/test_fill_stream.py` | the process never crashes on bad messages or a database outage; alerts sent once |
| `tests/integration/test_append_only.py` | the bot can't UPDATE or DELETE `trades`, `broker_events`, `account_activities` (append-only) |
| `tests/integration/test_order_exit_reason.py` | migration `007` |

Shared samples (real-shaped stream messages, `place_order`-style brackets) are in `tests/integration/fill_samples.py`.

**Paper check:** `python scripts/tools/paper_fill_check.py` (market open, `src/fill_stream.py` not running; the owner runs it). Part 1 buys and sells 1 SPY while listening and checks the trade, position, legs, cancels and P/L. Part 2 stops listening, buys, runs one catch-up, sells, runs another, and checks the catch-up found both fills. `--dry-run` checks the setup without orders.
