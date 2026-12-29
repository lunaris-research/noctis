# How Noctis Audits Each Day Against Alpaca

A guide to the end-of-day audit: after every close, the bot compares its records with Alpaca's for the whole day (each fill, each order, the shares it holds, the cash, and day positions left open after the close), records any fill the fill stream missed, saves what it found, and blocks buys of a ticker whose records are wrong until they're fixed. Real values in the examples come from `tests/integration/test_audit_end_of_day.py`, `test_audit_storage.py` and `tests/unit/test_audit_matching.py`.

**Words used here:**

- **Account activity:** Alpaca's official record of one money event: a fill, a fee, a deposit, a dividend, a split.
- **Reconcile:** compare two records of the same thing (the bot's books and Alpaca's), the way an accountant checks a ledger against the bank statement.
- **Fill:** one execution of an order: a number of shares at one price. An order can fill in several pieces.
- **Now checks:** the checks of how things stand right now (shares, cash, day positions still open), as opposed to one day's fills and orders.
- **Block:** a ticker whose buys the risk module skips while its audit failure is open. Sells are never blocked.

**Files:**

| File | Job |
|---|---|
| `audit/__init__.py` | The front door: `run_audit`, `catch_up_audits`, `days_to_audit`, `audit_reminders`, `audit_time`, `AuditWatch`, `NOT_BLOCKING_KINDS`, `CALENDAR_TRADING_DAYS` (plus reconciliation, `docs/guides/reconciliation.md`). |
| `audit/end_of_day.py` | The audit itself: one day (`run_audit`), every day that still needs one (`catch_up_audits`), reminders while a failure is open. |
| `audit/matching.py` | The pure parts: reading Alpaca's activities, matching fills, the cash check. No database, no API. |
| `audit/messages.py` | The Discord text: one result line per run, the list of new problems, the critical pointer (section 6). |
| `app/jobs.py` | Calls it: the `AUDIT` job (startup and the audit time) and `AUDIT_REMINDERS` (every open tick). |
| `audit/watch.py` | `AuditWatch`: what the audit remembers between runs (last reminder, outage alerts per cause, the cap alert). |
| `storage/audit.py` | Every read and write the audit makes (`account_activities`, `audit_log`, `audit_failures`, trades, orders, cash). |
| `risk/guardrails.py` | `check_audit_failure`: blocks buys of a ticker with an open audit failure. |
| `execution/broker.py` | `get_activities` (every activity type between two times) and `BrokerAccount.cash`. |
| `config/constants.py` | `AUDIT_MINUTES_AFTER_CLOSE`, `AUDIT_CATCH_UP_MAX_DAYS`, `ACTIVITY_LOOKBACK_DAYS`, `AUDIT_REPEAT_MINUTES`, `CASH_TOLERANCE`. |
| `sql/migrations/011_eod_audit.sql` | `audit_log`'s new columns, `audit_failures`, `cash_adjustments`, skip code `audit_failure`; the bot can update only `audit_log.resolved_at`. |
| `sql/migrations/013_eod_position_open.sql` | The `eod_position_open` failure kind. |
| `sql/migrations/024_powerbi_data.sql` | `audit_log.alpaca_equity`. |

---

## 1. The big picture

The fill stream records each fill the moment it happens, and its catch-up re-asks Alpaca every minute. Reconciliation compares share counts every cycle. So why audit again at the end of the day?

- **Share counts can match while the books are wrong.** A fill saved at the wrong price, or a buy and a sell both missed, leaves the share count right and the P/L wrong.
- **The catch-up only looks back a few minutes.** A bot down over a weekend, or a database that was full, leaves gaps it never sees.
- **Alpaca keeps the official list:** its **account activities** (every fill, fee, deposit, dividend, split). The audit compares the bot's records to that list, the way an accountant **reconciles** a ledger against the bank statement.

```
 during the day                                         after the close (16:15 New York)
 ┌────────────────────┐                                 ┌───────────────────────────────────────┐
 │ fill stream        │ every fill, live                │ end-of-day audit                       │
 │ its catch-up       │ every minute                    │   Alpaca's activities for the day      │
 │ reconciliation     │ every cycle: share counts       │     vs trades / orders / positions     │
 └────────────────────┘                                 │   + shares and cash as they are now    │
                                                        └───────────────────────────────────────┘
```

---

## 2. The front door

Other code imports only from `audit` (the same package holds reconciliation, `docs/guides/reconciliation.md`):

| Name | What it does | Called by |
|---|---|---|
| `catch_up_audits(conn, broker, now, calendar, watch)` | Audits every trading day that still needs it, oldest first (section 3b) | the `AUDIT` job (`app/state.py`) |
| `run_audit(conn, broker, audit_date, now, calendar, ...)` | Audits one day (section 3a) | `catch_up_audits`; `scripts/tools/paper_audit_check.py` |
| `audit_reminders(conn, now, calendar, watch)` | Reminds in the audit channel while a failure is open or a day couldn't be audited | the `AUDIT_REMINDERS` job |
| `audit_time(calendar, now)` | Today's audit time: `AUDIT_MINUTES_AFTER_CLOSE` after the close | `app/jobs.py` |
| `days_to_audit(conn, now, calendar)` | The days that still need an audit, and those past the cap | `catch_up_audits` |
| `open_blocked_tickers(conn)` | The tickers whose buys an open failure blocks (section 3c) | `risk/snapshot.py` |
| `AuditWatch` | What the audit remembers between runs (alerts already sent, the last reminder) | `app/state.py` |
| `CALENDAR_TRADING_DAYS`, `BATCH_STOPPING_CAUSES`, `NOT_BLOCKING_KINDS` | How far back the calendar must reach; the outages that stop a batch; the kinds that block nothing | `app/jobs.py`, the risk tests |

Each takes `alert` (critical) and `notify` (`notifications.send`), so tests pass fakes. None of them raises: a failure is saved and alerted (section 6).

---

## 3a. One audit, step by step (`run_audit`)

```
 1. ask Alpaca           activities (fills + fees, deposits ...) from 5 trading days back to the day's end
                         (with the "now" checks: up to now, so a fee posted overnight is on both sides of
                         the cash check); with the "now" checks also the account's cash and its positions
                         └─ Alpaca doesn't answer → a not_run row, a bot_events row, one alert. Stop.
 2. save raw, commit     every activity into account_activities (a repeat is skipped quietly); one that can't
                         be read becomes an "unreadable_activity" failure of the day its time, date or ID
                         names (every audited day if none can be read) and the rest goes on; a fill whose
                         symbol is longer than the ticker column (an option) becomes "untracked_symbol"
 3. repair               every one of Alpaca's fills with no trades row goes through the fill stream's own code
                         (process_update): its own saved event if the stream saved one, otherwise saved as
                         "audit_fill" → order, trade, position, like a live fill. Alerts go out right away.
                         A fill whose row can't be saved is alerted and skipped (it stays missing_in_db)
 4. match the day        Alpaca's fills vs the day's trades (by fill ID), and orders whose filled quantity
                         isn't the sum of their trades
 5. "now" checks         shares per ticker (Alpaca vs open positions), cash (section 3d) and day positions
                         still open after the close (section 3c)
 6. save, commit         one audit_log row + one audit_failures row per problem; earlier failed runs this run
                         checked again are resolved (section 5)
 7. post and alert       the run's line in the audit channel; new problems listed there with a critical
                         pointer; resolved ones (section 6)
```

Why **save raw first** (step 2)? It's the project's rule for outside events: what Alpaca said is kept unchanged before anything is done with it, so a bug in steps 3-6 can be fixed and the day audited again from the saved rows.

### Matching fills

Each FILL activity's ID is `<timestamp>::<execution_id>`; the part after `::` is the same ID the stream sends, saved in `trades.alpaca_fill_id`. So the audit matches on it directly:

| Alpaca's fill | Database's trade | Result | Kind |
|---|---|---|---|
| `f1` buy 50 @ 4.12 | `f1` buy 50 @ 4.1200 | match | |
| `f2` | (none) | the fill stream missed it → **recorded by the audit** (repaired, the day still passes) | `missing_in_db` only if recording failed |
| (none) | `f1` | the database has a trade Alpaca never made | `missing_at_alpaca` |
| `f1` @ 4.12 | `f1` @ 4.20 | different price | `price_mismatch` |
| `f1` 50 | `f1` 40, or the other side | different quantity or side | `quantity_mismatch` |

Prices are compared **after rounding both to 4 decimals, halves away from zero** (what SQL Server does when it stores `DECIMAL(19,4)`): `0.12345` and `0.1235` match, `0.12344` and `0.1235` don't. A trade that was corrected (a `corrects_trade_id` row) is compared in its corrected form (`v_trades_current`).

---

## 3b. When it runs (`catch_up_audits`)

The bot's `AUDIT` tick job (`app/jobs.py`) calls `catch_up_audits` **on the first tick with a calendar after startup** and **once at the audit time**: `AUDIT_MINUTES_AFTER_CLOSE` = 15 minutes after that day's close from the trading calendar (`audit_time`: 16:15, or 13:15 on a half day; none on a holiday). It runs after the trading cycle in the tick, so exits go first, and never from `AUDIT_QUIET_MINUTES_BEFORE_CLOSE` = 30 minutes before a close until that day's audit time (a restart at 15:45 or 16:05 audits at 16:15: a long catch-up can't push the end-of-day close late, and the now checks never run while the day's last fills may still be landing). Before every audit the job settles stuck orders and runs the fill catch-up (the order in `docs/protections.md`: a missed fill of a stuck bot order would otherwise be recorded as manual); if either fails, or any bot order is still stuck after the settle (Alpaca didn't answer for it; even one placed seconds ago counts), the audit is skipped, alerted once, and all three are tried again on the next tick. A batch Alpaca or the database stopped (a lost connection, or a lock held past `DB_LOCK_WAIT_SECONDS` while saving the run) is tried again every `AUDIT_RETRY_MINUTES` = 15 until one runs clean, past New York midnight too; the not-run line goes out once per outage. A day that failed on its data or a bug, or a run that found problems, isn't retried: the next scheduled audit (or a restart) tries again, so a lasting bug can't re-audit every open day every 15 minutes. Each runs on its own connection. A restart runs the audit again on its first tick (the job's last run time lives in memory). The calendar the bot loads reaches back `CALENDAR_TRADING_DAYS` = `AUDIT_CATCH_UP_MAX_DAYS` + `ACTIVITY_LOOKBACK_DAYS` = 35 trading days (more if a strategy needs more), so every day within the cap, and the activities before it, are in it. Why 15: the last fills land by the close, a manual trade can take up to 240 s to be recorded (180 s wait + one 60 s catch-up), so 15 minutes leaves room (a config test checks it).

It audits every trading day that **still needs it**, oldest first:

| Newest run for the day | Audited again? |
|---|---|
| none | yes |
| `not_run` | yes |
| `fail`, not resolved | yes (it may have been fixed) |
| `fail`, resolved | no |
| `pass` | no |

- Days start at the **first saved trade, order or Alpaca event** (an order counts, so a first day whose fills the stream all missed is still audited); with none of them, only the last finished day (to start the cash check).
- Today counts only once the audit time has passed.
- Only the newest `AUDIT_CATCH_UP_MAX_DAYS` = 30 trading days (about 6 weeks); older days get one alert to check by hand.
- The **"now" checks** (shares, cash, open end-of-day positions) run on the last day of the batch, and only while the market is closed: during the day, a fill booked a few seconds late would look like a problem.
- If Alpaca is down, or the database connection is lost, the batch stops at that day; the rest wait for the next catch-up. A day that fails for any other reason (bad data, a bug) is left for the next catch-up and the batch **goes on** to the later days (`test_catch_up_goes_on_after_a_day_that_fails_unexpectedly`).

Example (`test_catch_up_audits_each_missed_trading_day_skipping_the_holiday`): first order and trade Wed Nov 25, bot started Mon Nov 30 at 10:00 → audits Nov 25 and Fri Nov 27; Thanksgiving (Nov 26) isn't in the calendar, and Nov 30 waits for its close.

**Late activities:** fees and dividends can post a day or more after the trade, so every run re-pulls `ACTIVITY_LOOKBACK_DAYS` = 5 trading days of activities. The UNIQUE `alpaca_activity_id` makes a repeat harmless. Paper has no fees: check this value on live.

---

## 3c. What a failure blocks

| Kind | Found by | Blocks buys of the ticker? | Clears when |
|---|---|---|---|
| `missing_in_db` | fill match (recording failed) | yes | that day is audited again cleanly |
| `missing_at_alpaca` | fill match | yes | **only by hand** (a trade can't be removed: append-only) |
| `price_mismatch`, `quantity_mismatch` | fill match | yes | a correction row fixes the trade and the day is audited again |
| `order_fill_mismatch` | orders vs their trades | yes | that day is audited again cleanly |
| `share_mismatch` | shares now | **no**: reconciliation already blocks live | a later run's share check matches |
| `cash` | cash now | **no**: sizing uses Alpaca's equity, not the database's cash | a later run's cash check matches (e.g. after an adjustment) |
| `unreadable_activity` | an activity Alpaca sent that can't be read | **no**: there's no ticker to block | that day is audited again and the activity reads (or by hand) |
| `untracked_symbol` | a fill whose symbol doesn't fit the 10-character ticker column (an option) | **no**: no ticker | **only by hand** (the bot trades stocks; check it and add a cash adjustment if needed) |
| `eod_position_open` | open positions now | **yes** | a later run's now checks find the position closed |

**Day positions left open:** on a run with the now checks (market closed), every open position whose holding type is a key of `END_OF_DAY_CLOSE_MINUTES` (today only `day`) is an `eod_position_open` failure: the end-of-day close didn't work. `details` = holding type, `position_id`, `opened_at` (UTC), quantity. Swing positions and your own manual trades (the manual strategy is `swing`) are never flagged. It's a now check, not "was it open at that day's close": that would stay true forever and every failure would need resolving by hand. The next morning the exit sweep sells the leftover at the open; the block lifts at the next run with the now checks (`test_closed_day_position_clears_the_failure_at_the_next_now_check`), **even if its run stays open** for another problem of that day: blocks come from `open_blocked_tickers`, where an open-position failure counts only until a later now check no longer finds the position (`test_closed_day_position_lifts_its_block_while_another_problem_keeps_the_day_open`). A re-audit of that day doesn't carry an open-position failure a later now check already decided (`test_re_audit_after_a_later_check_doesnt_bring_back_a_closed_positions_block`). Such a decided failure doesn't count as already known either, so a day position left open again on that ticker gets its critical pointer (`test_new_day_position_on_a_ticker_whose_old_one_was_decided_is_alerted`), and a resolved message never lists an open position a later check still finds (`test_resolved_message_leaves_out_a_position_still_open`).

The block is **per ticker** (like reconciliation: you're rarely home in market hours, and one bad ticker shouldn't stop the day). `build_context` puts every blocked ticker in `RiskContext.audit_failure_tickers`, and `check_audit_failure` skips the buy with `audit_failure`, right after `audit_mismatch` in priority. **Sells are never blocked.**

`not_run` is not a failure: nothing is known to be wrong, so it blocks nothing; the catch-up retries it.

---

## 3d. The cash check

The database keeps no bank statement, so it can't know the cash balance by itself. Instead it checks that **every movement of cash is explained**:

```
 expected cash = starting cash                         (Alpaca's cash at the newest run whose cash passed)
               + every fill since                      (sells add quantity × price, buys subtract it)
               + every non-fill activity loaded since  (fees, deposits, withdrawals, dividends, interest)
               + every cash_adjustments row entered since (your explanations for what Alpaca doesn't list)

 |Alpaca's cash − expected| ≤ CASH_TOLERANCE ($0.01) → pass, otherwise a "cash" failure
```

Real example (`test_cash_explained_by_fills_and_a_fee_passes`): start 1000, buy 10 @ 5.00 and sell 10 @ 5.20 (+2.00), a FEE of −0.02 → expected **1001.98**, Alpaca 1001.98 → pass.

- **The starting point moves:** it's the newest run whose cash check passed (the first run to check cash passes by definition). So rounding differences within the tolerance never add up over weeks of fills (`test_cash_check_starts_from_the_newest_passing_run`), and while a cash failure stays open the start stays at the last good run, so an activity that posts a day late explains the difference as soon as it's loaded.
- **Activities count by when they were loaded**, not their date: Alpaca's cash moves when an activity posts, and a later pull is when the bot first sees it. The comparison runs in SQL at the column's full precision (Python's datetime drops the last of the 7 digits, which counted an activity saved in the same tick as the starting run twice).
- **Adjustments count by when you entered them** (`created_at` after the starting run), not their date: one entered before the starting run is already in the cash that run read, or its cash check wouldn't have passed (`test_adjustment_entered_before_the_starting_run_is_not_counted_again`). Use them only for money Alpaca doesn't list as an activity, or it's counted twice.
- **Unexplained** (`test_unexplained_cash_fails_without_blocking_buys`): Alpaca 1007.00 vs expected 1002.00 → a `cash` failure; the alert lists both numbers, the difference and that day's non-fill activities. Nothing is blocked.
- **Explaining it yourself:** add a `cash_adjustments` row as admin (the bot can only read it); the next run passes and resolves the failure:

```sql
INSERT INTO cash_adjustments (amount, effective_date, reason, note)
VALUES (5.00, '2026-11-02', 'deposit', 'transfer Alpaca listed late');
-- reason: deposit, withdrawal, fee, dividend, interest, correction or other
```

`CASH_TOLERANCE` is $0.01 until the paper check measures whether Alpaca rounds cash per fill (if it does, the difference grows with every fill and the value has to change).

---

## 4. Settings

All in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `AUDIT_MINUTES_AFTER_CLOSE` | `15` | How long after the close the audit runs |
| `AUDIT_QUIET_MINUTES_BEFORE_CLOSE` | `30` | No audit starts this close to a close, until that day's audit time |
| `AUDIT_RETRY_MINUTES` | `15` | The wait before a batch Alpaca or the database stopped is tried again |
| `AUDIT_CATCH_UP_MAX_DAYS` | `30` | The most trading days back the catch-up audits |
| `ACTIVITY_LOOKBACK_DAYS` | `5` | Trading days of activities pulled again every run, for fees that post late |
| `AUDIT_REPEAT_MINUTES` | `60` | How often a reminder repeats in market hours |
| `CASH_TOLERANCE` | `0.01` | The largest cash difference that still passes |

`END_OF_DAY_CLOSE_MINUTES` (`docs/guides/exits.md`) decides which holding types the open-position check flags.

---

## 5. What it saves

`audit_log`, one row per run:

| Column | Meaning |
|---|---|
| `audit_date`, `audit_type` | the New York day; `end_of_day` (today) or `catch_up` (an earlier day) |
| `status` | `pass`, `fail` or `not_run` (+ `not_run_reason`) |
| `fills_at_alpaca`, `fills_in_db` | the day's fills on each side, after repairs |
| `missing_in_db` | fills the stream and its catch-up missed: `audit_fills` + those still missing |
| `audit_fills` | fills audits recorded that day (counted from the saved `audit_fill` events, so a re-run still shows them) |
| `catch_up_fills` | fills the fill stream's catch-up recorded that day (it missed them live) |
| `missing_at_alpaca`, `price_mismatches`, `quantity_mismatches` | fill problems |
| `share_mismatches` | tickers whose shares differ; NULL when shares weren't checked |
| `alpaca_cash`, `expected_cash` | the cash check; NULL when cash wasn't checked |
| `alpaca_equity` | Alpaca's equity, from the same account read as the cash; NULL when the account wasn't read (an earlier day in a catch-up batch). Kept because Alpaca's own history is lost if a paper account is reset |
| `resolved_at` | when a failed run was resolved (by a re-audit or by you) |

`audit_failures`, one row per problem: `kind`, `ticker` (NULL for cash, unreadable activities and untracked symbols), `alpaca_fill_id`, `details` (JSON with both sides' numbers), `position_id` (only on `eod_position_open`, migration 023). Append-only for the bot. `account_activities` holds every activity raw (append-only).

**Resolving** happens per kind: a day's fill and order problems clear when that day is audited again with none; share, cash and open-position problems clear when any later run checks them and finds none. A failed run resolves when every kind it found has cleared (one "resolved" alert). Example (`test_price_mismatch_fails_then_a_correction_resolves_it`): Alpaca 5.21, database 5.20 → fail; a correction row at 5.21 → the re-audit passes and resolves the first run.

**Replaced runs:** when a newer run checks the same kinds again, the older run is resolved and the newer one carries the problems it still finds. So each problem has **one** open run, and a re-audit that finds the same problems sends no new alert (an open share, cash, open-position or unreadable-activity problem counts as known whatever day found it). A problem is the same when its kind, ticker, fill ID and position all match: two day positions left open on one ticker are two problems, each alerted and each resolved on its own (`test_second_day_position_on_a_ticker_with_an_open_failure_is_alerted`, `test_closing_one_of_two_day_positions_resolves_it_and_keeps_the_ticker_blocked`). Migration 023 stops without changing anything while a failed run still holds an open-position failure, since those rows have no position: resolve them first. Problems of the older run the newer one no longer finds get a "resolved" alert (`test_problem_gone_from_a_replacing_run_is_alerted_as_resolved`). A run that **couldn't read one of its day's activities** never replaces a day problem: the missing fill may be the one it couldn't read, so the older block stays (`test_re_audit_that_couldnt_read_an_activity_keeps_the_older_block`).

**Carried problems:** a re-audit of the same day that read every activity but didn't check shares or cash (a catch-up day that isn't the last of its batch) takes over the older run's share, cash and open-position failures as its own rows, with `details` = `{"carried_from": <audit_id>}`, and the older run is resolved. So a ticker whose fill problem is gone is unblocked at once instead of waiting for an unrelated share or cash problem to clear (`test_re_audit_without_the_share_check_lifts_a_fixed_tickers_block`). The carried rows clear like any now-check failure, when a later run checks them.

**By hand** (for `missing_at_alpaca`, or anything you've checked yourself), resolve the day's open run:

```sql
UPDATE audit_log SET resolved_at = SYSUTCDATETIME()
WHERE audit_date = '2026-11-02' AND [status] = 'fail' AND resolved_at IS NULL;
```

### Example analysis queries (SQL practice)

Every run of the last 30 days with its problems (`STRING_AGG` joins the kinds into one text):

```sql
SELECT a.audit_date, a.audit_type, a.[status], a.fills_at_alpaca, a.fills_in_db, a.audit_fills,
       a.catch_up_fills, STRING_AGG(f.kind + ISNULL(' ' + f.ticker, ''), ', ') AS problems, a.resolved_at
FROM audit_log a
LEFT JOIN audit_failures f ON f.audit_id = a.audit_id
WHERE a.audit_date >= DATEADD(DAY, -30, CAST(SYSUTCDATETIME() AS DATE))
GROUP BY a.audit_id, a.audit_date, a.audit_type, a.[status], a.fills_at_alpaca, a.fills_in_db, a.audit_fills,
         a.catch_up_fills, a.resolved_at
ORDER BY a.audit_date DESC, a.audit_id DESC;
```

How often the fill stream missed fills (stream health), per week:

```sql
SELECT DATEPART(ISO_WEEK, audit_date) AS week, SUM(catch_up_fills) AS found_by_catch_up,
       SUM(audit_fills) AS found_by_audit, SUM(fills_at_alpaca) AS fills
FROM audit_log
WHERE [status] <> 'not_run' AND audit_type = 'end_of_day'
GROUP BY DATEPART(ISO_WEEK, audit_date)
ORDER BY week;
```

Open failures and how long they've been open:

```sql
SELECT o.audit_date, f.kind, f.ticker, DATEDIFF(HOUR, o.run_at, SYSUTCDATETIME()) AS hours_open
FROM v_open_audit_failures o
JOIN audit_failures f ON f.audit_id = o.audit_id
ORDER BY o.run_at;
```

---

## 6. When things go wrong

| What failed | What happens | Row |
|---|---|---|
| Alpaca (no answer, or an answer that can't be read) | `not_run` row with the reason + `bot_events` `audit_not_run`, one alert per outage; the catch-up retries the day | yes |
| one activity that can't be read | an `unreadable_activity` failure on its own day; every other activity is still saved and matched | yes |
| a fill with a symbol too long to record (an option) | an `untracked_symbol` failure; its position is left out of the share check (named in `notes`) | yes |
| one fill that can't be recorded (a database error or a bug) | rolled back, alerted, skipped, stays `missing_in_db`; the other fills are still recorded; one an earlier run already failed to record is only logged when it fails again, so a re-audit doesn't repeat its alert | yes |
| an activity too big for its columns (type over 10 characters, ID over 128, a number of 10^15 or more) | an `unreadable_activity` failure, found before any insert | yes |
| a saved stream message that can't be read | ignored (it has no Alpaca order ID); the fill is recorded from Alpaca's activity, by the fill stream's catch-up or the audit | yes |
| Alpaca sends no cash | the cash check is skipped (`notes`: "cash not checked"); everything else runs | yes |
| the database | the run is rolled back (activities and recorded fills were already committed), one alert per outage; the day has no row, so the catch-up finds it. A lost connection stops the batch; another database error doesn't | no |
| something unexpected | same as the database, its own outage alert | no |
| the database while saving the `not_run` row | logged as an error + in the alert | no |

Never a crash: `run_audit`, `catch_up_audits` and `audit_reminders` never raise, so startup and the cycle go on.

### Alerts

Two channels (following `docs/guides/discord.md`): **`*-critical`** when you need to act now (it @mentions you), **`*-audit`** for the details. `run_audit`, `catch_up_audits` and `audit_reminders` take `alert` (critical) and `notify` (`notifications.send`; the audit's messages go out as kind `audit`).

**Every run posts one line in `*-audit`** (`audit/messages.py`, `result_line`): a ✅ / ❌ per check, problems named in brackets, counts only (Power BI has the numbers):

```
Audit of 2026-11-02 ✅ stocks: 2 of 2 fills matched, orders ✅, shares ✅, cash ✅, end-of-day positions closed ✅
Audit of 2026-11-02 ❌ stocks: 0 of 1 fills matched (price_mismatch on AAPL), orders ✅, shares ✅, cash ✅, end-of-day positions closed ❌ (AAPL). Buys of AAPL blocked; sells still go out.
Audit of 2026-11-02 ✅ stocks: 2 of 2 fills matched (1 recorded by the audit), orders ✅, shares ✅, cash ✅, end-of-day positions closed ✅
Audit of 2026-10-30 ✅ stocks: 1 of 1 fills matched, orders ✅ (shares, cash and positions left to the 2026-11-02 run)
Audit of 2026-11-02 ✅ stocks: no fills, shares ✅, cash not checked, end-of-day positions closed ✅
Audit of 2026-11-02 not run: Alpaca didn't answer: down. The next catch-up audits the day again.
```

"x of y fills matched" counts Alpaca's fills that match a trades row. Late fills show in the brackets (`recorded by the fill stream's catch-up`, `recorded by the audit`). A day that isn't the last of its batch says which run the now checks are left to (if the batch stops early, that run's own line or the reminder shows it didn't happen), or that they weren't checked; problems carried from an earlier run show as `still open from earlier runs: ...`. `cash not checked` means Alpaca sent no cash. "stocks" is the only part until options are supported.

**New problems** (not already open) also get a list in `*-audit` and a pointer in `*-critical`:

```
Audit of 2026-11-02 problems:
• price_mismatch on AAPL fill exec-buy: Alpaca 5.01, database 5.00
• eod_position_open on AAPL: day position 812, 10 shares, opened 09:31 ET, still open after the close
```
```
Audit of 2026-11-02 failed: 2 problem(s), buys of AAPL blocked. Details in the audit channel.
```

| When | Channel | Message |
|---|---|---|
| every run | audit | the line above |
| new problems | critical, then audit | the pointer first, then the list (`... no buys blocked.` when nothing is blocked). Each message is built and sent on its own: one that fails is logged and replaced by a plain note (`... the list couldn't be built (KeyError). They're in audit_failures.`), and a problem whose numbers can't be read shows `(its numbers couldn't be read)` |
| a re-audit finds the **same** open problems (a share, cash or open-position problem from any day) | audit | its line only |
| a failure resolved | audit | `Audit failure of 2026-11-02 resolved (price_mismatch).` |
| some problems of a replaced run gone | audit | `Audit problems of 2026-11-02 resolved: price_mismatch on AAPL fill exec-buy.` |
| reminder | audit | at the first check after the open, then every `AUDIT_REPEAT_MINUTES` = 60 while the market is open, while a failure is open, or a day within the cap has a `not_run` newest run or no run at all since the first saved activity: `1 audit failure(s) still open (days 2026-11-02). Buys of AAPL stay blocked. ...` / `1 day(s) couldn't be audited yet (2026-11-02); ...` |
| days older than the cap | audit | once per process |
| the audit recorded fills the stream missed | critical | `End-of-day audit of 2026-11-02 recorded 1 fill(s) the fill stream missed (AAPL). Check that the fill stream is running.` |
| a fill the audit couldn't save | critical | `End-of-day audit couldn't record fill exec-a (AAPL): ProgrammingError: ... It stays a missing_in_db failure until fixed.` Once: a re-audit that still can't record it logs it instead (`test_fill_that_stays_unrecorded_alerts_once_across_re_audits`) |
| Alpaca down, database down, something unexpected | critical | once per outage **and cause** (a new cause during an outage alerts again). Alpaca or the connection: `The end-of-day audit is running again.` after the next run that works. A day that failed on its data or a bug: no repeat while it keeps failing, and `Every day that couldn't be audited before audits again.` once a catch-up has no failed day (`test_day_failing_on_its_data_alerts_once_across_catch_ups`) |
| the reminder can't read the database | critical | once (`The audit reminder couldn't check open audit failures ...`), and once more when it can again |

Reminders only run in market hours: the audit itself runs at 16:15, and an hourly reminder all night would mean ~16 messages while nothing is blocked. After a restart the reminder goes out on the first check (`AuditWatch` lives in memory; the failures are read back from `audit_log`).

---

## 7. Known limits

- **A trade Alpaca never made can't be removed** (`trades` is append-only and a correction row replaces a trade with a quantity above 0). The failure stays until you resolve it by hand; a "void" correction is a later design.
- **Activities dated before the lookback** that post very late are never pulled, so they show as unexplained cash. Add an adjustment.
- **The first audit on a database** sets the cash starting point from Alpaca's cash, so anything wrong before it is invisible to the cash check (the fill checks still cover each day).
- **A split** shows as a share mismatch (reconciliation) and a SPLIT activity; it's recorded, not handled (swing trading, later).
- **`missing_in_db` / `audit_fills` count `audit_fill` events.** A fill whose own stream event the audit handled again (saved but never handled) is recorded but not counted there.
- **Options aren't tracked.** Their symbols don't fit the ticker column: the audit raises `untracked_symbol`, leaves the position out of the share check, and the option's cash shows as unexplained cash until you add an adjustment. The fill stream keeps the option's fill raw as `untracked_fill` and alerts it once; real options support comes later.
- **Units are by asset class in one place** (`audit/messages.py`: `ASSET_CLASS`, `ASSET_PARTS`, `QUANTITY_UNITS`), stocks only until options support adds the asset class to positions and failures.
- **A long first audit can delay a cycle.** After a restart the `AUDIT` job catches up on every missed day (up to 30, each its own Alpaca read). In market hours that can take a minute or two and push the next cycle back by a tick. It runs after the cycle, so that tick's exits have gone out, never in the last 30 minutes of an open session, and the loop's overrun guard alerts if ticks keep running late. Capping days per tick would delay a missed fill's block instead.
- **Fills of a fractional manual trade** can't match (trades hold whole shares): a `quantity_mismatch`, or `missing_in_db` for a fill that completed no whole share, to resolve by hand.

---

## 8. Checking it

- Tests: `tests/integration/test_audit_schema.py` (011, 013 and 023), the wiring in `tests/integration/test_app_jobs.py` (when the audit runs, its order, the reminders) and the calendar range in `tests/unit/test_app_clock.py`; `tests/unit/test_audit_matching.py`, `test_audit_config.py`, the broker tests in `test_broker.py`, the guardrail / contract / priority tests in `test_risk_*.py`; `test_audit_storage.py`, `test_audit_end_of_day.py` (the scenarios: every way a position closes lands once and the audit agrees; every way the books go wrong is found, saved, alerted and resolved), and the snapshot tests in `test_risk_snapshot.py`.
- On the paper account: `scripts/tools/paper_audit_check.py` (`--dry-run` any time; `--part trades` in market hours with the fill stream off; `--part audit` after the close). Made to run from the script scheduler (`docs/guides/scheduler.md`); it exits 1 when a check fails; the report in `scripts/reports/` holds counts and the cash difference only.
