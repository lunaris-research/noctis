# Noctis Discord Server

How the bot's Discord server is laid out, what goes where, and how to build a copy of it. The code that posts here (`notifications.send` and its routing table) is explained in `docs/guides/notifications.md`.

**Words used here:**

- **Environment:** which account the messages are about: `live`, `paper`, or `dev` (the laptop).
- **Kind:** what a message is for: `critical`, `audit`, `health`, `routine`, or one of the per-asset feeds (`trades`, `shadowing`, `summary_trades`, `summary_shadow`).
- **Asset:** what was traded: `day`, `swing` or `options`. Each gets its own category.
- **Channel ID:** the number Discord gives each channel. It isn't a secret.
- **Routing table:** `DISCORD_ROUTES`, which maps an environment, a kind and an asset to one channel ID.

**Files:** this guide is about the server, not a module; the code that posts is `notifications` (`docs/guides/notifications.md`).

| File | Job |
|---|---|
| `config/constants.py` | `DISCORD_ROUTES`: every channel ID, by environment, kind and asset. |
| `scripts/tools/set_secrets.py` | Puts `DISCORD_BOT_TOKEN` in the secret store. |
| `scripts/tools/discord_check.py` | Posts one test message to every channel of an environment (section 8). |
| `scripts/tools/discord_clean.py` | Counts or deletes every message in an environment's channels (section 3e). |

---

## 1. The big picture

One server. Each **environment** (live, paper, dev) gets its own categories, and each **asset type** (day, swing, options) gets its own category inside an environment. Bot-wide messages sit in a "BOT" category per environment.

```
🚨 LIVE · BOT
   # live-critical          act now (phone notifications ON)
   # live-audit             end-of-day audit, mismatches, reminders
   # live-health            look today, not now
   # live-routine           open / close status, watchlist, startup
📈 LIVE · DAY
   # live-day-trades           hourly digest of real trades
   # live-day-shadowing        hourly digest of shadow signals
   # live-day-summary-trades   daily, after the close
   # live-day-summary-shadow   daily, after the close
🌙 LIVE · SWING              (create when swing trading exists)
   # live-swing-trades / -shadowing / -summary-trades / -summary-shadow
🎯 LIVE · OPTIONS            (create when options exist)
   # live-options-trades / -shadowing / -summary-trades / -summary-shadow

🟡 PAPER · BOT / DAY / SWING / OPTIONS
   same channels, with the paper- prefix

🔧 DEV
   # dev-critical
   # dev-all                everything else while running on the laptop
```

**Why the prefix on every channel name?** A phone notification only shows the channel name. "#critical" alone wouldn't tell you whether live money or the paper account is in trouble; "#live-critical" does.

**Why categories per asset type?** Day trades, swing trades and options behave differently (an option fill is 100 shares per contract, a swing position stays open overnight). Keeping them apart makes each feed easy to scan. Swing and options categories are only created when the bot trades them; the routing table already knows about them.

**Why a compact DEV category?** Dev only runs on the laptop during testing. Two channels are enough: one for anything urgent, one for the rest.

---

## 2. The front door

Code never posts to Discord directly: every message goes through `notifications.send(kind, message, asset)`, which looks the channel up in the routing table and posts with the bot token. How that works, and what happens when a post fails, is in `docs/guides/notifications.md`. This guide covers the Discord side: the server, its channels, and what each one is for.

---

## 3a. What goes in each channel

| Channel | When something posts | Examples |
|---|---|---|
| `*-critical` | Something needs you **now**. Every message @mentions you. | Bot crashed, startup failed, kill switch tripped, share mismatch with Alpaca, a trade record couldn't be saved, heartbeat stale (watchdog), stuck order, rejected or `unknown` order, one-line pointer when the audit fails |
| `*-audit` | The end-of-day audit | End-of-day audit result (passed, or failed with its problems in plain words), audit reminders. A share mismatch found during the day (reconciliation) and its recovery post in critical |
| `*-health` | Look **today**, not now | Cycle overruns, data-quality warnings, database 80% full, a strategy skipped at startup (critical when it holds open positions), a ticker marked not tradable, restart reason, a strategy failing on a ticker, failed candle fetches and data checks, features, the entry model, the latest-price state, order facts, shadow labeler failures |
| `*-routine` | Normal daily rhythm | Market open / close status, the watchlist after each screener run (open and +15 min), the startup message ("Bot started: paper account, delayed data"), a strategy's mode changed ("momentum switched from shadow to live") |
| `*-<asset>-trades` | Real trades, **hourly digest** (`DIGEST_MINUTES`) | "Trades from 10:00 AM to 11:00 AM ET / momentum: 3 buys, 2 sells; 1 position open now / Not bought: / - momentum: AAPL x2 (Account holds the maximum positions)". Signals risk or the pre-order review turned down are listed by reason, with at most 3 tickers each. Manual trades and option fills also post right away |
| `*-<asset>-shadowing` | Shadow signals, **hourly digest** | "Shadow signals from 10:00 AM to 11:00 AM ET / momentum: 14 buys, 9 sells" |
| `*-<asset>-summary-trades` | Daily, after the close, once the day's audit ran (or at `SUMMARY_LATEST_TIME` with a note) | Per strategy: buys, sells, positions closed, wins, P/L; then the data warnings and the day's events (restarts, failed jobs, halts, kill switch, mode changes) |
| `*-<asset>-summary-shadow` | Daily, after the close, once the labeler ran (or at `SUMMARY_LATEST_TIME` with a note) | Per strategy: shadow buys, won / lost / waiting / not scored |
| `dev-all` | Everything except critical, on dev | All of the above, in one place |

**The rule behind `critical`:** if a message there doesn't need action right now, it belongs somewhere else. A channel that cries wolf gets muted, and then the real emergency is missed.

**Critical or health:** `critical` is for anything that blocks a sell or loses a trade record. `health` is for anything that only drops buys or lowers data quality. Losing money (the kill switch, a strategy's drawdown limit, scale-down starting) stays critical: it's the one exception, because it needs you now even though only buys stop.

**Alert on change, not every cycle:** the bot sends one message when something breaks and one when it recovers, never the same alert every minute.

### Every alert

One row per alert the redesigned bot sends. "Recovery" says whether a matching "works again" message follows.

| Alert | Source | Channel | Recovery |
|---|---|---|---|
| Database unreachable / lost mid-cycle | `engine.run_cycle` | critical | yes |
| Risk snapshot unavailable (buys blocked) | `engine` snapshot step | critical | yes |
| A cycle step failed | `engine` step guard | critical | yes |
| A signal couldn't be reviewed or saved | `engine.review_candidates` | critical | yes |
| A sell skipped: the market is closed | `order_review.alert_closed_sell` | critical | no (one per sell) |
| Share mismatch with Alpaca / resolved / can't check | `audit.reconcile` | critical | yes |
| Kill switch on, scale-down started, drawdown limit | `risk` events | critical | scale-down stopped (health) |
| Live budgets don't fit the account after a budget or mode change, or at a start | `app` budget_fit job | critical | yes (critical) |
| Daily halt, budget full / room again | `risk` events | health | yes |
| A save failing blocks buys | `app` heartbeat job | critical | yes |
| An order that can't be settled, a buy with no stop or target at Alpaca (one alert each, one when it's over); a leg booked as a manual sell | `execution.settle_stuck_orders` | critical | yes |
| Order rejected / status unknown / settled | `execution.place_order`, `settle_stuck_orders` | critical | no (one per order) |
| A close hit a bug or a database error | `exits.run_exits` | critical | yes (per position, once its close goes through; closed silently when the position is gone) |
| Stuck sell, end-of-day close can't run, a short at Alpaca | `exits` | critical | no (one per position) |
| A signal sell from an earlier session dropped at the open (never touched, legs still working) | `exits.run_exits` | health | no (one per position) |
| The exit sweep can't read open positions | `engine` exit results | critical | yes |
| Selling from the snapshot's share count / no share count at all | `engine` share count step | health / critical | yes (on every channel that alerted; checked without a sell while open) |
| Fill stream: unreadable message, failed save, catch-up failed, listener stopped | `fills` | critical | no (sent once per run) |
| Catch-up: a fill or order it can't read, where it got to not saved | `fills.catch_up`, `fills.stream` | critical | yes |
| Manual sell, sell fill without a position, position count off | `fills.handler` | critical | no |
| Manual trade recorded | `fills.handler` | trades (its asset) | no |
| A job failed (calendar, audit, cycle steps, heartbeat, ...) | `app.run_job` | critical | yes |
| The watchlist (a failed screen or save), loaded (the day's strategy versions, entry model and risk limits), labeler, digests, summaries, mode check or live budget check job failed | `app.run_job` (`Job.channel`) | health | yes |
| The data API budget caps the watchlist (the estimate counts the list plus `MAX_OPEN_POSITIONS` held tickers) | `app` data_budget job | critical | no (once per start, again at each start while it holds) |
| The data API budget couldn't be worked out | `app.run_job` (`data_budget`) | health | yes |
| A saved screener run had most of its candidates fail (or, after the first run, have no relative volume) or some run out of time ("Screener: 12 of 40 stocks couldn't be checked ...") | `app` watchlist job (`BotState.watch`) | health | yes ("Screener: the last run checked its stocks without trouble.") |
| Startup found problems (settings, routing) | `app.startup` | critical | no (once per start) |
| A strategy skipped at startup | `app` strategies job | health; critical if it holds open positions or has a buy still working | no (once per start) |
| A runnable strategy has no `strategies` row, so its `strategy_loaded` isn't saved | `app` loaded job | health | no (once per trading day) |
| A strategy failing on a ticker, a candle fetch or a time frame's run failing, data checks failing | `engine.run_strategies` | health; critical when the ticker (or a ticker of that time frame's strategies) is held, since its sell signal stops. One escalation to critical if a position opens while it still fails; the recovery goes where the failure went | yes |
| SPY candles missing, a strategy missing from the snapshot | `engine.report_gaps` | health | yes |
| A feature failing, the entry model failing | `engine` features / entry slot | health | yes |
| Latest-price state can't be recorded, latest prices unavailable | `engine` review | health | yes |
| Order facts unavailable (buys skipped, sells unreviewed) | `engine` review | health | yes (checked again in a cycle whose review didn't build them) |
| Shadow labels failing | `app` labels job | health | yes |
| Database 80% full | `app` heartbeat job | health | yes (below 75%) |
| Restart reason (crash, unknown) | `app.startup` | health | no |
| Health reader couldn't start | `app.startup` | health | no |
| A ticker marked not tradable | `watchlist.sync_tradable` | health | no |
| Startup line, market open / closed, watchlist, bot stopped | `app` | routine | no |
| A strategy's mode changed | `app` modes job | routine | no |
| End-of-day audit result, reminders, not run | `audit` | audit | the next result |
| Hourly digests | `app` digests job | trades / shadowing (per asset) | no |
| Daily summaries | `app` summaries job | summary_trades / summary_shadow (per asset) | no |
| Failed Discord messages report | `notifications.report_failed` | critical | no |
| Heartbeat stale, watchdog can't reach the database | `watchdog` | critical | yes |

---

## 3b. How the bot posts: one bot token

There are two ways a program can post to Discord:

| | Webhooks (old way) | A bot (this design) |
|---|---|---|
| What it is | A secret URL per channel; anyone with the URL can post there | One bot account in your server with one secret token |
| Secrets to keep | One per channel (18+ for this layout) | **One** |
| If it leaks | Find and replace every leaked URL | Reset one token in the Developer Portal |
| Picking the channel | The URL decides | The bot posts to a channel ID; IDs aren't secret, so they live in settings |

Sending a message is one HTTP request:

```
POST https://discord.com/api/v10/channels/<channel_id>/messages
Authorization: Bot <token>
Content-Type: application/json

{"content": "[trades] [live] Manual trade recorded: buy 3 AAPL @ 5.01"}
```

**Routing table.** A table in the bot's settings maps *(environment, message kind, asset type)* → channel ID. To move a kind of message to another channel, change one line there; no code changes.

**Safety rules in the code:**
- Every message passes through `redact()` first, so keys and passwords never reach Discord.
- The token is a secret: it lives in the secrets store (Windows Credential Manager on the laptop, Azure Key Vault on the VM), read through `credentials`, which masks it. See `docs/guides/credentials.md`.
- Discord limits how fast a bot can post. If it answers `429 Too Many Requests`, the bot waits the `retry_after` seconds Discord gives and tries again. Hourly digests keep the volume low.
- A message is at most 2000 characters; longer summaries are split.
- If Discord can't be reached, the message is still in the log files, and sending never crashes the bot.

---

## 3c. Building the server (step by step)

**A. Create the bot**
1. Go to the Discord Developer Portal (discord.com/developers/applications) → **New Application**. Name it.
2. Open **Bot** → **Reset Token** → copy the token. Put it straight into the keyring as `DISCORD_BOT_TOKEN` with `python scripts/tools/set_secrets.py --env dev` (hidden prompt); never paste it into chat, a file or a commit.
3. **Installation** → Install Link **None**, Guild Install only; then **Bot** → Public Bot **off** (Discord refuses a private bot that still has an install link). Requires OAuth2 Code Grant **off**.
4. Leave the privileged intents (Presence, Server Members, Message Content) **off**. The bot only sends.

**B. Invite it to the server**
1. In the portal: **OAuth2 → URL Generator**. Scope: `bot`. Permissions: **View Channels** and **Send Messages** only (add **Embed Links** if messages use embeds later).
2. Open the generated URL and pick the server.

**C. Connect it once**
Older Discord docs said a bot must connect to Discord's live gateway once before it can post; the current docs (checked Nov 27) don't. So there's no setup script: send a test message first, and only if it's refused (401) does a one-time gateway script get written.

**D. Create the categories and channels**
1. Create the categories and channels from section 1, SWING and OPTIONS included, so every route has a channel from the start. Check every route with `scripts/tools/discord_check.py`.
2. Keep each channel private to you and the bot (set permissions on the category and let the channels sync).

**E. Copy the channel IDs**
1. **User Settings → Advanced → Developer Mode** on.
2. Right-click each channel → **Copy Channel ID**, and put it in the routing table settings.

**F. Notifications**
1. On your phone: notifications **on** for `live-critical` and `paper-critical` (and `dev-critical` during the dev test).
2. Everything else: **Only @mentions** or muted.

---

## 3d. Adding something later

- **A new asset type** (e.g. swing goes live): create its category and 4 channels for each environment, copy the IDs into the routing table. The code already sends `asset="swing"`.
- **A new environment:** copy the BOT + asset categories with the new prefix, add its IDs.
- **A new kind of message:** add it to the routing table with its channel; decide first whether it's act now (critical), look today (health), or a report.

---

## 3e. Emptying the channels before a deploy

`scripts/tools/discord_clean.py` deletes every message in one environment's channels, so go-live starts with an empty server. The channels stay, so their IDs don't change. **Deleting can't be undone.** Only the owner runs it: Claude is blocked from it, and the script scheduler refuses it.

1. Stop the bot, the fill stream and the watchdog, so nothing posts meanwhile.
2. Give the bot's role **Read Message History** and **Manage Messages**.
3. Count first: `python scripts/tools/discord_clean.py --environment paper`. This deletes nothing.
4. Delete: the same command with `--delete`. It counts again, then asks you to type the environment's name.
5. Do the same for `live` and `dev`.
6. Take both permissions off again, so the bot can only send.

**What goes:** everything posted before the run started, whoever posted it, pinned or not. A message that arrives during the run stays.

**How it deletes:** Discord takes up to 100 messages at once, but refuses the whole batch if one is over 14 days old. So newer messages go in batches and older ones one at a time, which is much slower. The script switches an hour before the 14 days, in case the computer's clock is off.

**Why it checks the permission first:** without Read Message History, Discord doesn't refuse; it answers with no messages, as if the channel were empty. So the script first asks for the channel's last message by its ID, which Discord does refuse.

| Exit code | Meaning |
|---|---|
| 0 | Counted, or every channel is empty |
| 1 | A channel failed, or messages were left |
| 2 | A setup problem or the wrong name typed; nothing deleted |

---

## 4. Settings

Full guide to the code: `docs/guides/notifications.md`.

| What | Name | Where |
|---|---|---|
| Routing table | `DISCORD_ROUTES` | `src/config/constants.py`: `{environment: {kind: channel ID}}`; the four per-asset kinds take `{asset: channel ID}`; dev uses `"*"` for `dev-all`. Channel IDs are strings; `None` until the channel exists. |
| Bot token | `DISCORD_BOT_TOKEN` | The secret store (`scripts/tools/set_secrets.py`; masked in logs). Without it nothing is posted: every message is logged and critical ones are saved, then sent once the token is set and the process restarts (a startup `settings_problem`). |
| Environments | `live`, `paper`, `dev` | dev and test (`--env`) post to `dev`; prod posts to `paper` or `live` by `TRADING_MODE`. |
| Bot-wide kinds | `critical`, `audit`, `health`, `routine` | Channels `*-critical`, `*-audit`, `*-health`, `*-routine`. |
| Per-asset kinds | `trades`, `shadowing`, `summary_trades`, `summary_shadow` | Channels `*-<asset>-trades`, `-shadowing`, `-summary-trades`, `-summary-shadow`. |
| Assets | `day`, `swing`, `options` | |
| Longest rate-limit wait while cleaning | `DISCORD_CLEAN_MAX_WAIT_SECONDS` (60) | `src/config/constants.py`. Only the cleanup script uses it; it waits at most `MAX_RETRIES` times per request. |

**Wiring the channels in:** for each channel, Copy Channel ID and paste it as a string into `DISCORD_ROUTES` in place of its `None`. **Manual trades** post to `*-swing-trades`, because the `manual` strategy's holding type is `swing`; if the swing channels are ever left out, point `trades.swing` at the day trades channel's ID so manual trades still show.

---

## 5. What it saves

Nothing: Discord keeps the messages. A message that couldn't be posted is kept in an append-only log file and resent later (`docs/guides/notifications.md` section 5).

---

## 6. When things go wrong

| Failure | What happens | Ends when |
|---|---|---|
| Discord can't be reached | The message is in the log files; critical ones are saved and resent; sending never crashes the bot | Discord answers; the daily failed-message report lists what was lost |
| Discord says to slow down (`429`) | The bot waits the `retry_after` Discord gives and tries again | The wait is over |
| No bot token | Nothing is posted: every message is logged, critical ones saved; a startup `settings_problem` says so | The token is set and the process restarted |
| A channel ID is still `None` | That route has no channel; the startup routing check reports it | The ID is pasted into `DISCORD_ROUTES` |
| Cleaning: a permission is missing, or a channel can't be read | That channel is marked FAIL with the reason; the others go on | The permission is given and the script run again |
| Cleaning: Discord won't delete one message | It's left and counted; the rest go on | You delete it by hand, if Discord lets you |
| Cleaning: Discord is down, refuses the token or asks for too long a wait | The run stops and prints what was deleted and what's left | The script is run again; it carries on with what's left |

The details are in `docs/guides/notifications.md` section 6 and `docs/guides/notifications.md` section 5.

---

## 7. Known limits

- **The gateway connection was never needed so far:** older Discord docs said a bot must connect to the live gateway once before it can post; the current ones don't (section 3c, step C). If the first test post is refused (401), a one-time gateway script has to be written.
- **Manual trades post to `*-swing-trades`**, because the `manual` strategy's holding type is `swing`: the swing channels must exist, or `trades.swing` must point at the day trades channel.
- **Phone notifications are set by hand**, per channel, on each phone.

---

## 8. Checking it

- `python scripts/tools/discord_check.py --environment dev` (and `paper`, `live`) posts one test message to every channel set for that environment through the real notifications code and prints PASS or FAIL per channel. Run it for a new environment and after a token or channel change (the owner runs it).
- `pytest tests/unit/test_notifications_routing.py`: the routing table's checks.
- `pytest tests/unit/test_channel_cleanup.py`: the cleanup script against a fake Discord.
