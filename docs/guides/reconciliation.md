# How Noctis Checks Its Shares Against Alpaca

A guide to reconciliation: how the bot notices that its database and Alpaca disagree about how many shares it owns, why it waits before alerting, and what it blocks in the meantime. Real values in the examples come from `tests/integration/test_reconciliation.py` and `tests/unit/test_audit_shares.py`.

**Words used here:**

- **Reconciliation:** comparing two records of the same thing to check they agree (section 1).
- **Source of truth:** the record that wins when two disagree. For shares it's Alpaca.
- **Mismatch:** a ticker whose share count at Alpaca differs from the database's.
- **Block:** a ticker whose buys the risk module skips. Sells are never blocked.

**Files:**

| File | Job |
|---|---|
| `audit/__init__.py` | The front door. The rest of the bot imports only from here. The end-of-day audit is in the same package (`docs/guides/audit.md`). |
| `audit/shares.py` | `compare_shares`: the comparison itself. Pure: no database, no API. |
| `audit/reconciliation.py` | `reconcile`: once per cycle, record mismatches that last, repeat their alerts, resolve them. `reconcile_failed` for a cycle that couldn't check. |
| `audit/watch.py` | `ReconciliationWatch`: what reconciliation remembers between cycles (when each mismatch was first seen, the last alert, failed checks). |
| `storage/reconciliation.py` | Saves and reads the `bot_events` rows (`reconciliation_mismatch`, `reconciliation_resolved`). |
| `risk/guardrails.py` | `check_audit_mismatch`: the guardrail that blocks a mismatched ticker's buys. |
| `config/constants.py` | `RECONCILIATION_WAIT_SECONDS`, `RECONCILIATION_REPEAT_MINUTES`, `RECONCILIATION_FAILED_CHECKS`. |

---

## 1. The big picture

**Reconciliation** = comparing two records of the same thing to check they agree. Here: the shares the **database** says the bot owns vs the shares **Alpaca** says the account owns.

Alpaca is the **source of truth** (the record that wins when the two disagree): it's where the shares really are. The database is the bot's own copy. Reconciliation is a **data quality check** on that copy: is it **accurate** (does it match reality)?

```
   Alpaca (the truth)                    Database (the bot's copy)
   ┌──────────────────┐                  ┌───────────────────────────────────────┐
   │ ABC   70 shares  │   compare per    │ v_open_positions.shares_held           │
   │ XYZ    5 shares  │ ◄──── ticker ──► │   momentum  ABC 50                     │
   └──────────────────┘                  │   breakout  ABC 50   → ABC 100         │
                                         │   manual    XYZ  5   → XYZ   5         │
                                         └───────────────────────────────────────┘
        ABC: Alpaca 70, database 100  → MISMATCH          XYZ: 5 = 5 → fine
```

Alpaca keeps **one count per ticker for the whole account**, so the database side adds up every strategy's open positions in that ticker, `manual` and `unknown` included.

### What counts as a mismatch

| Alpaca | Database | Mismatch? | Why |
|---|---|---|---|
| 100 | 100 | no | they agree |
| 70 | 100 | **yes** | 30 shares the bot thinks it has are gone (sold by hand? a fill the bot missed?) |
| 5 | 0 | **yes** | shares the bot doesn't know about (a manual buy not recorded yet?) |
| 0 | 5 | **yes** | the database holds a position Alpaca doesn't |
| −3 | anything | **always** | a **short**: the bot never sells short, so something is badly wrong |

---

## 2. The front door

Reconciliation lives in the `audit` package, with the end-of-day audit; other code imports only from `audit`:

| Name | What it does | Called by |
|---|---|---|
| `compare_shares(alpaca, database)` | Every ticker whose counts differ, as `ShareCounts`; pure | `risk/snapshot.py` |
| `database_shares(positions)` | Shares held per ticker, summed over every strategy | `risk/snapshot.py` |
| `reconcile(conn, context, watch, alert)` | Once per cycle: records, repeats and resolves mismatches that last (section 3c); returns a `ReconciliationReport` | `engine/cycle.py` |
| `reconcile_failed(watch, error, alert)` | Counts a cycle whose check couldn't run; alerts at the limit (section 6) | `engine/cycle.py` |
| `ReconciliationWatch` | What reconciliation remembers between cycles | `engine/cycle.py` |

The block itself is risk's guardrail `check_audit_mismatch`, reading `RiskContext.share_mismatches` (section 3b).

---

## 3a. Where the numbers come from: no extra API calls

The risk snapshot (`build_context`) already reads **both sides** every cycle: Alpaca's positions (for the sell cap) and `v_open_positions` (for exposure). So `build_context` simply runs `compare_shares` on what it already has and stores the result in `RiskContext.share_mismatches`.

```
 every cycle (startup = the first cycle)
   │
   ├─ 1. build_context  ── reads Alpaca + database ──► RiskContext
   │                                                    └─ share_mismatches = {"ABC": ShareCounts(70, 100)}
   │
   ├─ 2. reconcile(conn, context, watch)   → record / repeat / resolve (section 3c)
   │
   └─ 3. every buy signal → risk.decide → check_audit_mismatch
                                          └─ ticker in share_mismatches? → skip "audit_mismatch"
```

The engine runs these in this order. If step 1 fails, the cycle has no snapshot, so **no buys at all**, and the engine calls `reconcile_failed` instead of step 2.

---

## 3b. The block: immediate, quiet, per ticker

The moment a ticker's counts differ, **that ticker's buys are blocked**: the guardrail reads the snapshot, nothing else. Other tickers trade normally. **Sells are never blocked** (they're capped at `min(database, Alpaca)` anyway, so they can't sell short).

| Guardrail | Skip code | Position in the priority list |
|---|---|---|
| `check_audit_mismatch` | `audit_mismatch` | 4th, after `check_database_write` (`docs/guides/risk.md` section 3d) |

Why block at once but stay quiet? Most mismatches aren't problems; they're **timing**. Alpaca knows about a fill before the database does:

| How the fill reaches the database | How long the counts differ |
|---|---|
| the fill stream (normal) | under 1 second |
| the catch-up, if the stream missed it | up to 60 s |
| a manual trade (the fill stream waits 180 s to be sure it isn't the bot's, then the next 60 s catch-up records it) | up to **240 s** |

Blocking one ticker for a second costs nothing. Alerting every time would cry wolf. So the bot blocks now and **alerts only if the mismatch outlasts all of those**.

---

## 3c. The timeline of one mismatch

`RECONCILIATION_WAIT_SECONDS = 300` (5 minutes: longer than the 240 s a manual trade can take).

```
 time    counts                    what happens
 ─────   ───────────────────────   ─────────────────────────────────────────────────────────────
 0 s     Alpaca 70, database 100   ABC blocked (quiet: log line only). Clock starts in the watch.
 299 s   still different          still blocked, still quiet
 300 s   still different          ► bot_events row "reconciliation_mismatch" + critical alert
 +60 min still different          ► alert repeated (no new row)
 later   Alpaca 100, database 100 ► bot_events row "reconciliation_resolved" + one alert; ABC unblocked
```

If the counts match again **before** 300 s, the block lifts and **nothing** is saved or sent: it was just a fill on its way.

### The rows

`details` is **JSON** (a text format of `"name": value` pairs that SQL Server and Power BI can read field by field):

```
event_type                details
───────────────────────   ─────────────────────────────────────────────────
reconciliation_mismatch   {"ticker": "ABC", "alpaca": 70, "database": 100}
reconciliation_resolved   {"ticker": "ABC", "alpaca": 100, "database": 100}
```

A mismatch is **open** while its ticker's newest reconciliation row is a mismatch. That's how the bot knows after a restart which mismatches it already recorded (so it never saves one twice) and which ones to resolve.

### The alerts (Discord critical)

```
Share mismatch on ABC: Alpaca 70, database 100, for 5 minutes. New buys of ABC are blocked until they match;
sells still go out. Check the account and the fill stream.

Still a share mismatch on ABC: Alpaca 70, database 100 (recorded 2026-11-12 15:05 UTC). Buys of ABC stay blocked.

Share mismatch on ABC resolved: Alpaca and the database both hold 100. Buys of ABC are allowed again.
```

### Resolving one

It resolves **itself**: whenever the counts match again. Usually that's because you fixed the account (sold the extra shares in the Alpaca app, for example) and the fill stream recorded your trade, or because the fill stream came back and caught up. Nothing to click.

---

## 3d. Restarts

`ReconciliationWatch` lives in memory, so a restart loses it. That's fine because nothing that matters lives only there:

| After a restart | Why it's safe |
|---|---|
| a mismatch not recorded yet waits the full 300 s again | the **block** is recomputed from Alpaca + the database on the first cycle, so the ticker is blocked at once |
| a recorded mismatch is read back from `bot_events` | no duplicate row; it's resolved normally when the counts match |
| the hourly repeat counts from the row's time | if the bot was down for over an hour, you get one reminder right away |

---

## 4. Settings

All in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `RECONCILIATION_WAIT_SECONDS` | `300` | How long a mismatch must last before it's recorded and alerted; longer than the 240 s a manual trade can take |
| `RECONCILIATION_REPEAT_MINUTES` | `60` | How often the alert repeats while a mismatch stays |
| `RECONCILIATION_FAILED_CHECKS` | `3` | Failed checks in a row before an alert |

---

## 5. What it saves

Only `bot_events` rows: one `reconciliation_mismatch` when a mismatch has lasted `RECONCILIATION_WAIT_SECONDS`, one `reconciliation_resolved` when the counts match again (section 3c, "The rows"). A mismatch that ends sooner saves nothing. The block isn't saved: it's worked out again from Alpaca and the database every cycle.

### Example analysis queries (SQL practice)

Every mismatch with how long it lasted:

```sql
WITH rows AS (
    SELECT event_type, occurred_at,
           JSON_VALUE(details, '$.ticker') AS ticker,
           CAST(JSON_VALUE(details, '$.alpaca') AS INT) AS alpaca,
           CAST(JSON_VALUE(details, '$.database') AS INT) AS database_shares
    FROM bot_events
    WHERE event_type IN ('reconciliation_mismatch', 'reconciliation_resolved')
)
SELECT m.ticker, m.occurred_at AS recorded_at, m.alpaca, m.database_shares,
       r.occurred_at AS resolved_at,
       DATEDIFF(MINUTE, m.occurred_at, r.occurred_at) AS minutes_open
FROM rows m
OUTER APPLY (
    SELECT TOP 1 occurred_at FROM rows r
    WHERE r.ticker = m.ticker AND r.event_type = 'reconciliation_resolved' AND r.occurred_at >= m.occurred_at
    ORDER BY r.occurred_at
) r
WHERE m.event_type = 'reconciliation_mismatch'
ORDER BY m.occurred_at DESC;
```

How many buys a mismatch blocked as their main reason (`primary_skip_reason_id`):

```sql
SELECT tk.ticker, COUNT(*) AS buys_blocked
FROM signals s
JOIN skip_reasons sr ON sr.skip_reason_id = s.primary_skip_reason_id
JOIN tickers tk ON tk.ticker_id = s.ticker_id
WHERE sr.code = 'audit_mismatch'
GROUP BY tk.ticker;
```

---

## 6. When things go wrong

| What failed | Buys | Alert |
|---|---|---|
| the risk snapshot (Alpaca or the database didn't answer) | none at all this cycle | critical on the **3rd** failure in a row (`RECONCILIATION_FAILED_CHECKS`), then "running again" on the first check that works |
| only reconciliation's own database read / write | mismatched tickers stay blocked (the block lives in the snapshot) | same counter |

---

## 7. Known limits

- The quiet block also catches **the bot's own** fills for the second before the stream saves them. A second buy of the same ticker in that second is skipped `audit_mismatch`. Rare, and `max_positions_per_ticker` usually blocks it anyway.
- The end-of-day audit's failures block **per ticker** too, with their own code `audit_failure` (`docs/guides/audit.md`). The audit's own share check at the close records a mismatch but doesn't block: this check already does, live.
- An Alpaca liquidation or a corporate action (split) changes Alpaca's count without a fill. It shows as a mismatch and has to be fixed by hand.
- **Options are left out of the share check**: `compare_shares` drops any position whose symbol doesn't fit the ticker columns, since the database can't hold it and it would mismatch every cycle. The option's fill was alerted when it arrived (`docs/guides/fill_stream.md`) and the end-of-day audit lists it as `untracked_symbol`.

---

## 8. Checking it

- Tests: `tests/unit/test_audit_shares.py`, `test_audit_watch.py`, the guardrail tests in `test_risk_guardrails.py` / `test_risk_contract.py`, `tests/integration/test_reconciliation.py` (scenarios with a fake clock), `test_reconciliation_storage.py`, and the snapshot tests in `test_risk_snapshot.py`.
- On the real paper account: `python scripts/tools/paper_reconcile_check.py --dry-run` (one cycle, no orders), then the full run in market hours (about 20 minutes): manual trades with the fill stream up stay quiet; with it down, a real mismatch is recorded at 5 minutes and resolved after the restart.
