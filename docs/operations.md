# Running Noctis: the Runbook

What to do, in order, when you deploy, restart, roll back or get an alert on the production VM. Building the VM is in `docs/guides/vm.md`. Why each alert exists is in `docs/guides/discord.md` ("Every alert") and in the module guides.

Values in `<angle brackets>` are yours; keep them out of the repo.

**In an emergency, start here**

| What you see | Go to |
|---|---|
| The bot must stop buying now | Section 2 |
| A position must be sold now | Section 2 |
| The bot or the fill stream is down | Section 4 |
| A new release misbehaves | Section 6 |
| A Discord alert | Section 7 |

**Words used here**

- **Bracket:** a buy sent together with its stop and target. Those two orders sit at Alpaca and work even when the bot is down.
- **Fill stream:** the process that records every fill. It runs beside the bot.
- **Tag:** a named release in git, such as `v1.0.0`.
- **Migration:** a numbered SQL file that changes the database's structure.
- **Point-in-time restore:** Azure's way to bring a database back to an earlier minute, as a new database.
- **Flat:** no open positions and no working orders.

---

## 1. Rules that always hold

- **Don't stop, restart or deploy during market hours** (9:30 to 16:00 New York) unless something is broken. A stop may take up to 10 minutes, because the bot finishes its step first.
- **Alpaca is the truth.** When the bot and Alpaca disagree, look at Alpaca first.
- **Open positions keep their stop and target at Alpaca while the bot is down.** What stops is the bot's own sells: strategy sells and the end-of-day close. The exception is a position the bot was selling when it went down: its stop and target may already be cancelled.
- **Never edit code on the VM,** and never change or delete rows in `trades`, `broker_events` or `account_activities`.
- **Run SQL as the admin,** from your own computer. Run a `SELECT` with the same `WHERE` before any `UPDATE`.

---

## 2. Stop trading now

**Stop all buying, keep selling.** This is the safest stop. The bot follows it in its next cycle, without a restart, and still sells what it holds.

```sql
SELECT strategy, mode FROM strategies WHERE mode = 'live';   -- write these down, to switch them back later
UPDATE strategies SET mode = 'off' WHERE mode = 'live';
```

For one strategy, use `WHERE strategy = '<name>'`. Discord confirms each change in routine: "momentum switched from live to off". To undo it, set `mode = 'live'` again for the ones you wrote down.

**Sell a position by hand**

1. Switch its strategy off, as above, so it can't buy again.
2. Leave the bot and the fill stream running, so your sale is recorded.
3. In Alpaca, cancel the position's stop and target. They hold the shares, so a sale is refused while they work.
4. Sell the shares in Alpaca right away: between these two steps the position has no stop.
5. Sell one position at a time. One manual sell that covers two of the bot's positions in the same ticker can't be recorded.
6. Check that Discord posts "Manual trade recorded", and that no share mismatch follows.

**Stop the bot itself.** Only when the bot is doing harm, because its own sells stop too:

```
sudo systemctl stop noctis-bot
```

Leave `noctis-fill-stream` running, so fills are still recorded. Then watch the open positions in Alpaca yourself, and sell the day positions before the close.

---

## 3. Is it healthy?

```
systemctl status noctis-bot noctis-fill-stream
systemctl list-timers
sudo tail -n 50 /var/log/noctis/bot/errors.log
```

| Status | Meaning |
|---|---|
| `active (running)` | Good |
| `activating (auto-restart)` | It crashed and restarts by itself, 30 seconds to 10 minutes later |
| `failed` with `status=78` | It refused to start because of its settings file. It stays down until you fix it |

**Where the logs are**

| Folder or command | What's in it |
|---|---|
| `/var/log/noctis/bot/` | The bot: `health.log`, `errors.log`, `trades.log`, `signals.log`, `audit.log`, `routine.log`, `db.log`, `api.log` |
| `/var/log/noctis/fill_stream/` | The fill stream, same file names |
| `/var/log/noctis/watchdog/` | The watchdog's own errors |
| `/var/log/noctis/watchdog.log` | What the watchdog has alerted |
| `journalctl -u noctis-bot -n 50` | What happened before the bot's logging started, and systemd's own messages |

**A normal trading day in Discord:** a market open message, the watchlist, hourly digests, a market closed message, the audit result after 16:15 New York, then the daily summaries. If the audit result is missing, look in `audit.log`.

---

## 4. Restart

**A planned restart** (outside market hours)

1. `sudo systemctl restart noctis-bot noctis-fill-stream`
2. `systemctl status noctis-bot noctis-fill-stream`: both `active (running)`.
3. Discord shows "Bot started" and "Fill stream started", with the account you expect (`paper` or `live`).

Nothing else is needed: the bot rebuilds its state from the database and Alpaca.

**It's down and not coming back**

1. Read the status (section 3).
2. `status=78`: `sudo tail /var/log/noctis/bot/health.log` names the bad setting (`fill_stream` for the fill stream). Fix `/opt/noctis/app/.env`, then `sudo systemctl start noctis-bot noctis-fill-stream`.
3. It keeps crashing: read `errors.log`, then the journal. If a release caused it, roll back (section 6).
4. Market hours, and it can't be fixed quickly: watch the open positions in Alpaca, and sell the day positions yourself before the close (section 2).

**It was killed while stopping** (the journal says `State 'stop-sigterm' timed out. Killing`): start it again right away. It may have been selling a position whose stop was already cancelled, and its startup finishes that sale.

**Don't restart yet** if an alert says "Check Alpaca before restarting": that sale isn't saved, and a restart forgets it. Wait for the alert that it is saved, or finish the sale in Alpaca first.

---

## 5. Deploy

Deploy after the close or on a weekend.

**Before**

1. The release is merged, its checks on GitHub are green, and it has a tag.
2. The day's audit passed, and the bot has no open day positions.
3. Write down the tag that runs now: `sudo -u noctis git -C /opt/noctis/app describe --tags --always`. It's what you roll back to.
4. Write down the time in UTC. It's the restore point if a migration goes wrong.
5. List the migrations that are new since that tag: `git diff --name-only <old tag> <new tag> -- sql/`.

**Deploy**

1. Stop both processes:

   ```
   sudo systemctl stop noctis-bot noctis-fill-stream
   ```

2. Get the code and its packages:

   ```
   sudo -u noctis git -C /opt/noctis/app fetch --tags
   sudo -u noctis git -C /opt/noctis/app checkout <new tag>
   sudo -u noctis /opt/noctis/app/venv/bin/pip install -r /opt/noctis/app/requirements.txt
   ```

3. New migrations: run them as the admin, in number order, then `sql/views.sql`. Stop at the first error.
4. Changed files in `deploy/`: copy them again and run `sudo systemctl daemon-reload` (`docs/guides/vm.md` section 9).
5. Run the pre-deploy check. It only reads:

   ```
   sudo -u noctis sh -c 'cd /opt/noctis/app && venv/bin/python scripts/tools/predeploy_check.py --env prod'
   ```

   | Exit code (`echo $?`) | Meaning |
   |---|---|
   | 0 | Go on |
   | 1 | A problem was found: fix it or roll back |
   | 3 | Something couldn't be checked: find out what, then run it again |
   | 78 | The settings file is wrong |

6. Start both processes:

   ```
   sudo systemctl start noctis-bot noctis-fill-stream
   ```

**After**

- Discord shows both start messages, with the right account, and no "Some settings need fixing" alert.
- `health.log` shows the new commit and the restart reason `deploy`.
- On the next trading day, watch the open, the first cycles and the audit result.

**The first deploy** also installs the services and the watchdog's timer: `docs/guides/vm.md` section 9.

---

## 6. Roll back

Roll back when a release crashes, trades wrongly or can't pass its checks. If it's trading wrongly during market hours, stop its buying first (section 2).

**The code**

1. Stop both processes: `sudo systemctl stop noctis-bot noctis-fill-stream`.
2. Check out the tag you wrote down, and install its packages:

   ```
   sudo -u noctis git -C /opt/noctis/app checkout <old tag>
   sudo -u noctis /opt/noctis/app/venv/bin/pip install -r /opt/noctis/app/requirements.txt
   ```

3. If the release changed `sql/views.sql`, run the old tag's version as the admin.
4. If it changed files in `deploy/`, copy the old ones again and run `sudo systemctl daemon-reload`.
5. Run the pre-deploy check, then start both processes (section 5).

**The database usually stays as it is.** A migration isn't undone by checking out older code. Before you start the old code, read the new migrations: one that only adds something is normally safe to leave, while one that removes, renames or tightens something can break the old code. The pre-deploy check finds missing tables and columns, but not a new rule that refuses the old code's rows.

**Restoring the database is the last resort,** for a migration that damaged data. Everything saved after the restore point is lost: signals, risk decisions and orders. The bot fetches the missing fills from Alpaca again, but without their order rows they count as manual trades, so restore before trading resumes.

1. Stop both processes, and check in Alpaca that the account is flat.
2. Portal → the database → **Restore** → the time you wrote down. Azure makes a **new** database beside the old one.
3. Set `DB_NAME` in `/opt/noctis/app/.env` to the new name.
4. Roll back the code, run the pre-deploy check, and start both processes.
5. Point Power BI and the reader at the new name. Keep the damaged database until an audit has passed on the new one.

**`v0-final` isn't a rollback target.** It's the old bot, and it can't run on this database. If the very first release fails, stop the services and fix the release.

**From live back to paper**

1. Switch every live strategy off (section 2) and wait until the account is flat. Once the bot runs on paper, nothing manages what's left in the live account except its stops and targets.
2. Stop both processes.
3. In `/opt/noctis/app/.env`, set `TRADING_MODE=paper`, and the `DB_*` settings of the paper database. Never run paper against the live database: the two accounts' trades would mix.
4. Run the pre-deploy check, and start both processes. The start message must say `paper account`.

---

## 7. What to do for each alert

**First, for every alert:** has its "works again" message arrived? Most alerts end by themselves. If not, find the alert below by its first words. `<...>` stands for the part that changes.

### Act now: positions and sells

| Alert | What to do |
|---|---|
| "`<ticker>` is still open after its close started 3 minutes ago" | In Alpaca, check whether the sell is working and whether the ticker is halted. The bot retries every minute. Close to 16:00 and still open: sell by hand (section 2) |
| "The end-of-day close can't run" | The database is down, so nothing is sold. Check the database in the Azure portal. Not back by 15:55: sell the day positions by hand |
| "`<ticker>` was left open from `<day>`" | The bot sells it at this open. Check in Alpaca that it did |
| "Couldn't sell `<ticker>`" | It retries every minute. Read `errors.log`; no "works again" near the close: sell by hand |
| "The bot couldn't read which positions to close" | Same as the line above, for every position |
| "`<order>` has no stop or target at Alpaca", "holds shares with no working stop", "is still open but its ..." | The position isn't protected. Add a stop in Alpaca, or sell it by hand. The bot doesn't do either for you |
| "`<ticker>` is open again with `<n>` shares" | A late fill reopened it. "The bot sells them": check that it does. "Check Alpaca now": add a stop or sell by hand |
| "Alpaca shows `<n>` shares of `<ticker>` (a short)" | Buy the missing shares back in Alpaca, then find the cause in `trades.log` |
| "The bot is selling `<ticker>` but couldn't save that" | Don't restart. Check in Alpaca that the sale goes through (section 4) |
| "Alpaca sends no share counts, so nothing can be sold" | Check Alpaca's status page. Stops and targets still work. Near the close, sell by hand if Alpaca's own site works |
| "Alpaca has no record of an order" | Look for the order in Alpaca. Expected only after a reset of the paper account |

### Act now: the processes

| Alert | What to do |
|---|---|
| "The bot crashed", "The fill stream crashed" | systemd restarts it. Check the status, and read `errors.log` (section 4) |
| "The bot didn't start: ..." | It refused its settings file. Fix the setting it names, and start it (section 4) |
| "The bot hasn't responded since ..." | Check the status. `active (running)` means it's stuck: read `health.log`, then restart it, unless an alert says not to (section 4) |
| "The fill stream stopped listening and shut down to restart" | Check that it's running again. Its first check after the start finds the fills it missed |
| "The bot can't reach the database" | No buys and no sells until it's back; stops and targets still work. Check the database in the portal, and the firewall rule for the VM |
| "The watchdog can't reach the database" | The same checks. Until it's fixed, look at the services yourself |
| "The bot hit an unexpected error" | It keeps running. Read `errors.log`. No "runs without errors again": treat it as a bad release (section 6) |
| "The bot is running slow" | Read `health.log` for how long the cycles take, and `api.log` for waits on Alpaca |
| Azure's VM-down alert | Portal → the VM → **Start**. Both services start by themselves |

### Buying stopped, selling works

| Alert | What to do |
|---|---|
| "Kill switch on" | Nothing to fix: buying starts again the next trading day. Find out what lost the money before then. Want it stopped for longer? Switch the strategies off (section 2) |
| "`<strategy>` fell too far from its peak" | It stays paused until you change its budget. Review the strategy first, then follow `docs/guides/risk.md` section 3e |
| "`<strategy>` reached today's ... limit" | Nothing to do: it's over the next trading day |
| "Buying stopped: the bot can't save `<name>`" | Read `db.log`. Look first for a missing permission after a migration, or a full database |
| "Buying stopped: saved orders may not match Alpaca" | The bot compares them every cycle. Not over after a few minutes: compare the working orders in Alpaca with `trades.log` |
| "Buying stays stopped: saving an order keeps failing" | Read the reason in `db.log` and fix it. Then restart, if the bot holds nothing |
| "The risk check can't run" | Alpaca or the database doesn't answer. Check both |
| "`<ticker>` shares don't match" | Compare the shares in Alpaca with what the alert says. If you traded by hand, fix the account; the alert ends when the counts match |
| "Couldn't compare shares with Alpaca" | Check Alpaca's status page |

### Orders and fills

| Alert | What to do |
|---|---|
| "Order rejected: ..." | Read Alpaca's reason. A rejected buy isn't sent again and needs nothing more. For a sell, check that the position gets sold |
| "Alpaca rejected an order after accepting it" | The same |
| "Alpaca didn't answer about an order", "Couldn't check an order" | The bot looks it up again. No answer after a few minutes: find the order in Alpaca |
| "A sell of `<ticker>` isn't recorded", "A manual sell of `<ticker>` isn't recorded" | Needs you. Compare Alpaca's fill with the bot's positions; `trades.log` has the order. The ticker's buys may stay blocked until the counts match |
| "More `<ticker>` was sold than bought" | Check Alpaca for a short position |
| "Couldn't record ...", "Couldn't save ..." | It's tried again every minute. Still open after the close: read the day's audit |
| "Couldn't read a fill from Alpaca", "Couldn't read an order" | Check that fill in Alpaca's activity list. The audit reports it until it's solved |
| "The fill stream can't reach the database", "couldn't check for missed fills" | Check the database. No fill is lost: the next check that works finds them |

### The audit

The details are in the audit channel, and the numbers in `audit.log`.

| Problem | What to do |
|---|---|
| The audit couldn't run | It tries again by itself. Check Alpaca and the database if it still hasn't by the next morning |
| "The audit recorded `<n>` fills the fill stream missed" | The records are complete. Check that the fill stream is running |
| "The audit couldn't record a fill" | The fill and the error are in `audit.log`. Fix the cause; the next audit of that day tries again |
| A day position is still open after the close | The bot sells it at the next open. Find out in `trades.log` why the close failed |
| The cash doesn't match | If you know why (a transfer, a fee), add a `cash_adjustments` row: `docs/guides/audit.md` section 3d |
| A trade that Alpaca doesn't have, or an option | Check it by hand, then resolve it: `docs/guides/audit.md` section 5, "By hand" |

Resolve a failure by hand only once you can explain it: resolving also lifts its buy block.

### Look today

| Alert | What to do |
|---|---|
| "Some settings need fixing" | Each one is skipped or uses a safe value. Fix it, and restart after the close |
| A strategy was skipped at startup | Its own sells don't run either. In critical, it holds a position or has a buy working: watch it. Fix the strategy, run the pre-deploy check, and restart |
| "`<strategy>` failed on `<tickers>`", "price data checks failed" | Read `errors.log`. If the alert names a held ticker, its sell signal is off; the stop, the target and the end-of-day close still work |
| "The live budgets add up to more than the account allows" | Each is scaled down. Lower a budget to end it |
| "The watchlist is capped at ..." | The data plan allows fewer tickers. Nothing is broken |
| "The database is `<n>`% full" | Find the biggest tables, and raise the database's size in the portal before it's full |
| "Watchlist without the screener, which failed" | The popular tickers are used. It tries again by itself |
| "Bot restarted after a crash", "without a clean stop" | Read `errors.log` and the journal to learn why |
| "Alpaca sent a message the bot couldn't read" | Check that the day's audit passes |

### Discord is silent

No messages at all is a problem too: every alert, the watchdog's included, uses the same bot token.

1. Look for "Discord posting failed" in `/var/log/noctis/bot/health.log`.
2. Status 401: the token is no longer valid. Reset it in Discord's developer portal, save it in the Key Vault as a new version of `DISCORD-BOT-TOKEN`, and restart both processes.
3. Critical alerts that couldn't be posted are saved, and go out once the token works.

---

## 8. Change a secret

1. Make the new key where it's issued: Alpaca, FMP or Discord. For the database, as the admin: `ALTER USER noctis_bot WITH PASSWORD = '<new password>';`.
2. Key vault → **Secrets** → the secret → **New version**.
3. Restart both processes, outside market hours. The running bot may still use the old value until then, so do the three steps in one go.
4. Run the pre-deploy check. It tests the Alpaca, database and Discord secrets; the next screener run proves the FMP key.

If a key has leaked, don't wait for the close: revoke it first, then do the steps above.

---

## 9. Before going live

Everything that must be true before `TRADING_MODE` becomes `live`:

- [ ] **Settings:** the live keys exist only in the Key Vault, the live account has its own database, and the start message says `live account`.
- [ ] **Account:** Alpaca's current day-trading and margin rules are checked for the size of the account.
- [ ] **Money limits:** the budgets, the kill switch and the order limits are set for real money. Start small.
- [ ] **Recovery:** a restart in the middle of a paper day rebuilt the positions correctly.
- [ ] **Exits:** the end-of-day close worked every day, and every closed position has an `exit_reason`.
- [ ] **Rate limit:** a full watchlist stays within Alpaca's calls per minute.
- [ ] **Alerts:** stopping the bot brought the watchdog's alert, stopping the VM brought Azure's, and the daily summary arrives.
- [ ] **Audit:** it passed every day of the paper run, with nothing unexplained.
- [ ] **Results:** paper results are compared with the backtest, per strategy, and a basic trained model gives good results.
- [ ] **Market data:** `MARKET_DATA_PLAN` is set to the real-time plan, and any model is checked on it.
- [ ] **Backups:** a point-in-time restore was tried once.
- [ ] **Rollback:** the steps from live back to paper (section 6) were tried once.
- [ ] **Records:** the database matches Alpaca's statements, and the record-keeping is checked with a tax professional.
