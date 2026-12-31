# How Noctis Sends Messages to Discord

A guide to the `notifications` package: how one `send(kind, message, asset)` call finds its channel, posts with the bot token, and what happens when Discord or the setup isn't there. The server layout (which channel is for what) is in `docs/guides/discord.md`. Examples come from `tests/unit/test_notifications_*.py`.

**Words used here:**

- **Kind:** what a message is for (`critical`, `health`, `trades`, ...); it decides the channel.
- **Asset:** `day`, `swing` or `options`, for the kinds that have one channel per asset.
- **Route:** the channel a kind (and asset) goes to in one environment, from `DISCORD_ROUTES`.
- **Part:** one piece of a message split to fit Discord's 2000 characters.
- **Outage:** a failure that says Discord or the bot's access is down (a network error, 401, 429, 5xx), as opposed to Discord refusing one message.

**Files:**

| File | Job |
|---|---|
| `notifications/__init__.py` | The front door: `configure`, `send`, `retry_failed`, `report_failed`, `check_connection`, `feed` and the wording helpers. The rest of the bot imports only from here. |
| `notifications/wording.py` | Pure: the tags every message starts with, and the helpers that word times, days, counts and lists (section 3d). |
| `notifications/routing.py` | Pure: the lists of environments, kinds and assets; `check_routes` (clean the routing table) and `resolve` (find one message's channel). |
| `notifications/discord.py` | Pure apart from the HTTP call: `split_message` (fit Discord's 2000 characters) and `post_message` (post one part, wait once on a short rate limit), which returns `None` or a `PostFailure` (`status`, `detail`, and `outage`: network error, 401, 429 or 5xx). |
| `notifications/sender.py` | `Notifier`: one process's setup (environment, token, routes) and the send, resend and end-of-day report logic. A message is posted by the bot (`_url`, `_post`) when its channel and the token are set; with neither it's logged (and a critical one is saved for resending). |
| `notifications/failed.py` | `FailedLog`: the append-only file of parts that couldn't be posted (section 5). |
| `notifications/connection.py` | `check_connection`: the read-only check that Discord accepts the token and shows the bot each channel. |
| `config/constants.py` | `DISCORD_ROUTES`, `DISCORD_API_BASE`, `DISCORD_MAX_MESSAGE_CHARS`, `DISCORD_TIMEOUT_SECONDS`, `DISCORD_MAX_RETRY_SECONDS`, `DISCORD_MENTION`, `NOTIFY_RETRY_BATCH`, `NOTIFY_FAILED_REPORT_TIME`, `MARKET_TIME_ZONE`, `MESSAGE_PROCESSES` (who may keep a failed-message file). |
| `credentials` | `DISCORD_BOT_TOKEN` (`app.startup` passes it to `configure` for the bot and the fill stream, the watchdog its own; masked once read). The old webhooks, `DISCORD_CRITICAL_HOOK` included, are retired: one left in a settings file is reported and never read. See `docs/guides/credentials.md`. |

---

## 1. The big picture

```
send("trades", "Bought AAPL", asset="day")
        │
        ▼
 1. Which channel?      DISCORD_ROUTES[environment]["trades"]["day"]  → "1234…"  (routing.resolve)
        │
        ▼
 2. Can the bot post?   token set AND channel set?
        │ yes                                   │ no
        ▼                                       ▼
 3. POST /channels/1234…/messages        critical? → health.log + saved for resending (section 5)
    Authorization: Bot <token>           anything else → routine.log only
```

Before any of that: the text goes through `redact()` (every secret `credentials` has read becomes `********`), and a `critical` message gets your @mention added (once, even if the caller already put it in).

---

## 2. The front door

Other code imports only from `notifications`:

| Name | What it does | Called by |
|---|---|---|
| `configure(environment, token, routes, *, process, label=None, save_failed=True)` | Sets up one process: its environment's routes, the bot token, the label its messages carry (`paper`, `live`, `dev`, `test`) and its failed-message file; returns the routing problems for the caller to alert | `app/startup.py`, `app/environment.py` (a refusal), `watchdog.py`, `scripts/scheduler.py` |
| `send(kind, message, asset=None, detail=None)` | Sends one message (`detail` is never sent: it tells two problems with the same text apart); returns whether it was posted; **never raises** | nearly every module, usually passed in as `notify` |
| `retry_failed()` | Resends saved parts, every minute (section 5) | the cycle, the `resend` job, the fill stream's upkeep |
| `report_failed()` | The daily failed-message line, then rotates the file (section 5) | the `failed_report` job, the fill stream's upkeep |
| `feed(holding_type, asset_class="stock")` | Picks the asset for a per-asset message (section 3a) | `fills/handler.py`, `monitoring/digests.py` |
| `check_connection(environment, token, routes, *, http_get=requests.get)` | Asks Discord, with GETs only, for the bot itself (the token) and for each channel set for one environment (a shared channel once). Returns `(status, text)` lines: `OK`; `PROBLEM` for a refusal (401 / 403 token; 403 "the bot can't see it" or 404 "wrong channel ID" channel), a bad route or no `critical` channel; `MISSING` when Discord didn't answer (timeout, 429, 5xx) or the token isn't set; `SKIP` for an unset channel. A missing, refused or unanswered token skips asking about the channels, but the routes and a missing `critical` channel are still checked. Never posts, never shows the token | `scripts/tools/predeploy_check.py` |

Each module takes a `notify` callable shaped like `send`, so tests pass a fake and nothing is posted.

### Where each module's messages go

Each module takes a `notify` callable shaped like `send` (tests pass a fake). Every alert the bot sends, with its channel and whether a recovery follows, is listed in `docs/guides/discord.md`, "Every alert". A per-asset message picks its asset with `feed` (section 3a); a manual trade goes to `swing`, the `manual` strategy's holding type.

---

## 3a. Kinds and assets

| Kind | Asset needed? | Goes to (live) |
|---|---|---|
| `critical` | no | `live-critical` (act now, @mention) |
| `audit` | no | `live-audit` |
| `health` | no | `live-health` |
| `routine` | no | `live-routine` |
| `trades`, `shadowing`, `summary_trades`, `summary_shadow` | yes: `day`, `swing` or `options` | `live-day-trades`, `live-options-shadowing`, ... |

A bot-wide kind ignores an asset if one is passed. **The asset is never defaulted to `"day"`**: the caller picks it from the position's holding type, or `options` for an option.

**Picking the asset: `feed(holding_type, asset_class="stock")`** (in `notifications`). A stock is routed by its holding type (`feed("day")` → `day`), an option by its asset class (`feed(None, "option")` → `options`). Every caller uses it, so the rule lives in one place.

---

## 3b. The routing table: `DISCORD_ROUTES`

```python
DISCORD_ROUTES = {
    "live":  {"critical": "1111…", "audit": "2222…", "health": "3333…", "routine": "4444…",
              "trades": {"day": "5555…", "swing": None, "options": None},
              ... },                      # shadowing, summary_trades, summary_shadow the same way
    "paper": { same shape },
    "dev":   {"critical": "9999…", "*": "8888…"},   # "*" = every kind not listed → dev-all
}
```

- **Channel IDs are strings of digits.** In Discord: Developer Mode on, right-click the channel, **Copy Channel ID**. They aren't secret (an ID alone can't post), so they live in `constants.py`, not `.env`.
- **`None` = channel not created yet.** That kind is only logged (critical is also saved for resending).
- **The environment's channels:** dev and test post to `dev`; prod posts to `paper` or `live` by its `TRADING_MODE` (`docs/guides/credentials.md`).
- **Moving a kind to another channel** is a one-line change here; no code changes.

`configure` checks the table at startup (`check_routes`). A bad entry (unknown environment, kind or asset, a channel that isn't a digit string) is **left out, the rest still works**, each problem is logged to `health.log` and returned. `configure` never alerts them itself: the caller does, with its other problems (`start_process` lists them in its one startup alert as "Discord routing: …"; the watchdog in its settings alert), and records them in `bot_events`. Never a crash.

---

## 3c. Posting and Discord's limits

- **2000 characters per message.** A longer message is split **between lines** (`split_message`); a single line over the limit is cut. The parts are posted in order; if one fails, the rest are not posted.
- **Only user mentions ping.** Every post sets `allowed_mentions` to users only, so a stray `@everyone` in a message can't ping the whole server.
- **Timeout:** `DISCORD_TIMEOUT_SECONDS` (5).
- **429 Too Many Requests:** Discord's answer says how long to wait (`retry_after`, in seconds, can be a fraction like `1.5`). The bot waits and retries **once**, only if the wait is at most `DISCORD_MAX_RETRY_SECONDS` (5). A longer wait (or a global rate limit asking for one) means give up at once, so a trading cycle never stalls on Discord. An unreadable `retry_after` also gives up.
- **Discord down:** `health.log` gets one line when posting starts failing and one when it works again (alert on change), never one per message. Each undelivered message is written to `routine.log` with its reason and saved for resending (section 5).

---

## 3d. How messages are worded

Messages are read on a phone, so they're short: what happened, and what to do about it. Everything else goes to the logs.

```
[critical] [live] Buying stopped: the bot can't save orders. Sells still work.
[health] [paper] momentum failed on AAPL, MSFT, F, +2 more. Its other tickers still run.
```

- **Tags:** `send` starts every message with its kind and the process's label (`tags`). The caller never writes them.
- **Plain words:** no error text, setting names, table names or IDs, unless changing that setting is the fix. No emojis.
- **The log comes first.** The full detail (error, IDs, numbers) is logged before the short message goes out. `ChangeLog.failed` / `recovered` / `update` take `detail=` for the log line beside the message; a fill alert has `Alert.detail`; a risk event has `message` (saved and logged) and `alert` (sent).
- **At most 3 names** (`MAX_NAMES`), then "+N more".

| Helper | Gives |
|---|---|
| `et_time(moment)` | `10:05 AM ET` |
| `et_range(start, end)` | `10:00 AM to 11:00 AM ET` |
| `et_day(day)` | `Wed Nov 25` |
| `counted(number, noun)` | `1 buy`, `2 buys` |
| `named(items)` | `AAPL, F, GAP, +2 more` |
| `and_list(items)` | `AAPL, F, GAP and 2 more` |

A time without a time zone is read as UTC, as the database stores it. `execution.order_name` turns one of the bot's order IDs into words (`momentum buy AAPL`).

---

## 4. Settings

All in `config/constants.py`:

| Setting | Value | What it changes |
|---|---|---|
| `DISCORD_ROUTES` | per environment, kind and asset | Which channel each message goes to (section 3b) |
| `DISCORD_MAX_MESSAGE_CHARS` | `2000` | Discord's limit; messages are split a little under it |
| `DISCORD_TIMEOUT_SECONDS` | `5` | How long one post may take |
| `DISCORD_MAX_RETRY_SECONDS` | `5` | The longest 429 wait the bot accepts before giving up on a post |
| `NOTIFY_RETRY_BATCH` | `10` | Parts resent per minute at most |
| `NOTIFY_FAILED_REPORT_TIME` | `"16:30"` | When each process reports and rotates its failed-message file, New York time |
| `DISCORD_MENTION` | your Discord user mention | Added once to every critical message |

The bot token, `DISCORD_BOT_TOKEN`, is a secret: it's read through `credentials` (`docs/guides/credentials.md`).

---

## 5. What it saves

A message is never just dropped. When a post fails (Discord down, a long 429, a bad token), the parts that didn't go out are saved to the process's own file and sent again later.

```
logs/notifications_failed_bot.log           (also ..._fill_stream.log and ..._scheduler.log)

{"id": "9f2c…", "failed_at": "2026-11-27T15:32:00+00:00", "kind": "routine", "asset": null, "message": "Market is open"}
{"id": "a71b…", "failed_at": "2026-11-27T15:33:10+00:00", "kind": "critical", "asset": null, "message": "Kill switch on <@…>"}
{"sent": "a71b…"}                            ← resent a minute later; the line above is never rewritten
```

- **One JSON line per part** (a long message is split first, so a part that already went out is never sent twice). The text is saved as it was sent: secrets already masked.
- **Append-only.** A resend adds `{"sent": id}`. **Waiting** = failed ids with no `sent` line, read from the file each time, so a restart loses nothing.
- **Only real failures are saved.** A non-critical kind whose channel isn't set up yet is only logged, never saved; a critical one with nowhere to go is saved.
- **The script scheduler** resends its own file while it waits for a job and after the day's summary. It never rotates the file: what's left goes out the next time it runs (`docs/guides/scheduler.md` section 3e).
- **The watchdog saves nothing** (`configure(..., save_failed=False)`; it alerts the routing problems once, with its settings): an alert it couldn't post isn't marked as sent in its own memory, so its next check (5 minutes later) sends it again (`docs/guides/monitoring.md` section 3h).
- **Every minute, `retry_failed()`** (the bot: by the cycle, or the `resend` job on a tick without one; the fill stream: by its upkeep after each catch-up; one resend runs at a time): critical first, then oldest first, posting at most `NOTIFY_RETRY_BATCH` (10) parts per minute so the backlog can't trip a new rate limit. Each resent part starts with **`(delayed, first failed Fri Nov 27 10:32 AM ET)`**. The batch stops at the bot's first **outage** (network error, 401 bad token, 429, 5xx). A part **stays waiting** while the bot is down, or when it has nowhere to go (no token, or its kind has no channel; it doesn't use a slot); it's **dropped** (`{"dropped": id, "reason": …}`, logged with its text, counted in the 16:30 summary) only when Discord refused it on its own (another 4xx). A critical part is never dropped: a refusal sends it to `health`, marked (section 6), and if that's refused too it stays waiting but is **skipped** (no slot, no posts) until a critical alert gets through to either channel or the process restarts (it keeps its id when carried, so the 16:30 rotation doesn't un-skip it), so a pile of them can't keep newer parts waiting. With no token the resend reads nothing. A failed resend adds no new line. If a part was posted but its `sent` line can't be written (a full disk), it's logged as an error and not posted again by this process, and the 16:30 rotation treats it as sent (not carried, not counted). **A critical both channels keep refusing never goes away on its own:** it's carried into each new day's file and counted in each 16:30 line until a channel takes it. To give up on one, append `{"dropped": "<id>", "reason": "owner"}` to the file by hand.
- **Room for the marker:** messages are split a little under 2000 characters (`PART_LIMIT`), so a part plus its marker always fits.
- **After the close, `report_failed()`** at `NOTIFY_FAILED_REPORT_TIME` (16:30 ET; each process reports its own file: the bot's `failed_report` job, the fill stream's upkeep): one critical line says *"N Discord messages couldn't be delivered today; they're in notifications_failed_bot.log.2026-11-27"*, counting only the day's own parts (waiting or dropped), and adds *"Critical Discord messages still waiting: M; they're resent until they go out"* when any were carried (today's waiting criticals are in both counts: they're listed in the day's file and carried). Then the file is **rotated** (renamed with the New York date, `-2` if that name exists). Critical parts still waiting are **carried** into the new file with their first `failed_at` (marked `"origin": "carried"`); other parts left in a rotated file are not resent: read them there. Reading, renaming and carrying happen under the file's lock, so a part saved meanwhile is never stranded; the carried parts are written to `<file>.carry` first, **under their own ids**, and moved into the new file once the day's file is renamed. A carry left behind (a crash, a rename or delete another program blocked, a full disk) is moved in at the next read (the resend every minute, or the next start), skipping every part whose id is already in the file, then removed. So a failure at any step never loses a carried part and never makes one wait twice: a carry whose rename never happened adds nothing (its parts are still waiting in the file), and one moved in just before a crash isn't added again. A carry that can't be moved in is logged once in `health.log` and tried again at every read. Every write first ends a line a crash cut off, so the next line is still read. If the line can't be posted (Discord down, no channel or token), it's saved to the new file (`"origin": "report"`, with a `health.log` warning) and resent; it's never carried, since the next report replaces it.
- **A line that can't be read** (cut off by a crash, edited by hand) is skipped and logged once to `health.log`; the rest still go.

---

## 6. When things go wrong

| Situation | What happens |
|---|---|
| No `DISCORD_BOT_TOKEN` | nothing is posted: critical → one `health.log` warning (not one per message), each text logged, and its parts saved for resending, leaving out any part already waiting in the file (checked in the file, so a restart doesn't save it twice; two fill problems with the same text but another `detail` are both saved; if the file can't be read for that check, `health.log` warns and every part is saved); it goes out once the token is set and the process restarts, and until then the resend doesn't read the file. Everything else → `routine.log` only. Startup lists the missing token as a problem (alerted, recorded in `bot_events`). |
| Kind listed but its channel is `None` | same as above, no warning (it's just not set up yet) |
| Misspelled kind, unknown asset, or a per-asset kind without an asset | goes to the environment's `health` channel as `[no route: kind/asset] message`; `health.log` warns **once per route**. It's a bug to fix. A unit test checks every real kind has a route in every environment. |
| `critical` route missing or mistyped | **never rerouted to health**: it's logged and saved for resending, with one warning at startup |
| Bot can't post (bad token 401, no permission 403, wrong channel 404, or Discord down) | the part is saved and resent (section 5); an outage (401, 429, 5xx, network) keeps it waiting, another 4xx drops it at the resend |
| The `critical` channel refuses a post (403, 404 or another non-outage 4xx) | the part is sent **once** to `health` instead, marked `[critical channel refused: status 403] …`; `health.log` warns once and says once when the critical channel works again. If `health` fails too, the part is saved and stays waiting: a critical part is never dropped. With no `health` channel, `health.log` says the alerts are saved and wait instead. Parts are split small enough (`PART_LIMIT`) that this marker and the resend's delay marker both fit, so the end of the text and the mention are never cut; a part saved before that limit existed is cut to Discord's 2000 characters on `health` rather than refused |
| An unexpected error inside `send` | logged to `health.log`; `send` returns `False`. **`send` never raises.** |

---

## 7. Known limits

- If `report_failed` doesn't run one day (the bot was down at 16:30 ET), that day's file keeps growing until the next report, which names it with its own date.
- Rotated files aren't deleted; log retention comes with the VM setup.
- Discord's docs no longer say a bot must connect to the gateway once before posting. If your first test post is refused with 401, a one-time gateway script gets written then.

---

## 8. Checking it

- `pytest tests/unit/test_alert_wording.py tests/unit/test_notifications_wording.py tests/unit/test_notifications_routing.py tests/unit/test_notifications_discord.py tests/unit/test_notifications_send.py tests/unit/test_notifications_failed.py tests/unit/test_notifications_check.py`
- After you create the server (`docs/guides/discord.md` section 3c): put the token in the keyring as `DISCORD_BOT_TOKEN` (`scripts/tools/set_secrets.py --env dev`), paste the channel IDs into `DISCORD_ROUTES`, and send one test message per channel during the paper check.

- `python scripts/tools/discord_check.py --environment dev` posts one test message to every channel set for an environment and prints PASS or FAIL per channel (the owner runs it).
