# Running Scripts While Away (`scripts/scheduler.py`)

The script scheduler runs the owner's chosen scripts from `scripts/tools/` at set times on trading days, while nobody is at the computer. Each job runs as its own program. Everything it prints is saved to a report. Every failure is told to Discord as a health alert (the `dev-all` channel on dev) and to a GitHub ticket. It runs only against the paper account and the `noctis_dev` database. Examples come from `tests/unit/test_scheduler_*.py`; every job, time and number in this guide is made up.

**Words used here:**

- **Job:** one line of the jobs file: a name, a script, its arguments and when it runs.
- **Jobs file:** `scripts/jobs.py`, the owner's private list of jobs. It's git-ignored, and Claude can't read or edit it.
- **Trading day:** a day the market opens, from Alpaca's market calendar. Weekends and holidays aren't trading days.
- **Half day:** a trading day the market closes early, at 13:00 New York.
- **Exit code:** the number a program returns when it ends: 0 means it went fine, anything else means it failed.
- **Process tree:** a program plus every program it started (a paper check can start `fill_stream.py`).
- **Daily record:** a small file saying which jobs of the day finished, failed or were running, so a restart knows what already ran.
- **Ticket:** a GitHub issue in this repository.
- **Windows Task Scheduler:** the part of Windows that starts programs at set times (the Windows version of cron).

**Files:**

| File | What it does |
|---|---|
| `scripts/scheduler.py` | The entry point: checks it's on dev, takes the lock, plans the day (`plan_today`) and starts it |
| `scripts/scheduling/jobs_file.py` | The default settings, reading the jobs file (`read_jobs`) and each job's time (`job_times`) |
| `scripts/scheduling/day.py` | `Day`: runs the jobs in order, with every alert and ticket |
| `scripts/scheduling/processes.py` | `run_job`: one job as its own process, its report and its time limit |
| `scripts/scheduling/state.py` | What's kept on disk: `DayRecord`, `KnownProblems`, the lock, deleting old reports |
| `scripts/scheduling/tickets.py` | `GitHubTickets`: opens or comments on a job's ticket |
| `scripts/scheduling/outside.py` | `Outside`: everything reached outside (clock, alerts, Alpaca, secrets), so tests can swap it |
| `scripts/scheduling/errors.py` | `NothingRuns`: why no job runs today, with the exit code |
| `scripts/jobs.py` | The owner's jobs file (private, git-ignored, blocked for Claude in `.claude/settings.json`) |
| `scripts/reports/` | Each run's report (`scheduler_<job>_<date>_<time>.txt`), the daily record (`scheduler_<date>.json`), the problems already alerted (`scheduler.state.json`) and the lock file (`scheduler.lock`); git-ignored |
| `scripts/tools/*.py` | The scripts a job may run |
| `logs/scheduler/health.log` | What the scheduler did and every error with its details, for when an alert isn't enough |
| `src/app/boot.py` | `SCRIPT_SECRETS`: the `GITHUB_TOKEN` that only the scheduler reads, in dev only |

---

## 1. The big picture

```
 Windows task: weekdays 9:00 New York, and at startup
        │
        ▼
 1. load the dev environment; DB_NAME must be noctis_dev      otherwise exit 78, one critical alert
 2. take the lock                                              another scheduler runs today: stop quietly
 3. read_jobs(scripts/jobs.py)                                 any problem: exit 2, one alert, nothing runs
 4. Alpaca's calendar for today                                no answer: keep asking for CALENDAR_WAIT_MINUTES
                                                               market closed: one alert, exit
 5. job_times: each job's moment today                          "close-60m" on a half day = 12:00
 6. delete reports past KEEP_REPORTS_DAYS
 7. Day.run:
      start alert ("2 jobs today")
      for each job, in time order:
         wait until its time (too late by then? skip it)
         record "running" → run_job (own process, time limit) → record the result
         failed? → one Discord alert + a GitHub ticket
      summary alert ("1 passed, 1 failed")
```

The Windows task starts the scheduler each weekday morning. It checks that it's on dev, reads the jobs file and today's calendar, and works out when each job runs. Then it runs the jobs one at a time and exits after the last one.

- **Only dev.** The scheduler refuses to start unless the `dev` environment loads and `DB_NAME` is `noctis_dev`. Each paper check makes the same check itself before it connects.
- **One job at a time, each in its own process.** A crash or a hang stays inside that job; the scheduler moves on. When a job ends, everything it started ends too.
- **Silence means something.** A trading day always ends with a summary alert. No summary by the evening means the scheduler didn't run, died, or Discord was down (then the alerts arrive marked "delayed" the next time it runs).

If the scheduler itself crashes, it sends one "Scheduler crashed" alert and nothing more runs until it starts again: the next weekday morning, a restart of the computer, or by hand.

---

## 2. The front door

The scheduler is a script, not a package: nothing in `src/` imports it, and the owner starts it.

| Command | What it does |
|---|---|
| `python scripts/scheduler.py` | Runs today's jobs (what the Windows task runs) |
| `python scripts/scheduler.py --check` | Reads the jobs file and today's calendar, prints when each job would run, or the reason the real run would alert, and runs nothing. No alerts. Use it after editing the jobs file |

Exit codes: `0` the day ran or the market is closed (failed jobs are reported, not returned), `1` the day couldn't run (calendar unreadable, daily record unreadable, a crash), `2` the jobs file can't be used, `78` refused (not dev).

**The jobs file** is plain data. It's read with Python's `ast.literal_eval`, so nothing in it runs. Only `NAME = value` lines are allowed:

```python
JOBS = [
    {"name": "audit", "script": "paper_audit_check.py", "args": ["--part", "audit"], "at": "close+20m"},
    {"name": "reconcile", "script": "paper_reconcile_check.py", "at": "close-60m", "time_limit_minutes": 45},
    {"name": "fills", "script": "paper_fill_check.py", "at": "10:30"},
]
MISSED_GRACE_MINUTES = 15
```

| Key | Needed | What it is |
|---|---|---|
| `name` | yes | 1 to 40 letters, digits, `_` and `-`; unique, ignoring capitals. It names the job's reports and ticket |
| `script` | yes | A `.py` file directly in `scripts/tools/`, never `set_secrets.py` (it waits for typing), however it's capitalised, nor `paper_helpers.py` (not a check), nor `discord_clean.py` (it deletes Discord messages for good) |
| `at` | yes | A New York time (`9:30`, `16:00`), or `open` / `close` with optional whole minutes after (`+`) or before (`-`): `close-60m`, `open+5m` |
| `args` | no | A list of text, each passed to the script as one argument; none when left out |
| `time_limit_minutes` | no | How long the job may run; `TIME_LIMIT_MINUTES` (60) when left out |

---

## 3a. Reading the jobs file

`read_jobs` checks the whole file and lists **every** problem at once, so one fix doesn't uncover the next. One bad entry rejects the whole file: the scheduler starts before the owner leaves, so the error shows at once.

```
jobs.py can't be used, so nothing runs:
job 'audit': script 'set_secrets.py' isn't allowed. Expected the name of a .py file directly in tools/, never one of ['discord_clean.py', 'paper_helpers.py', 'set_secrets.py']
job 'fills' has a bad time '25:00'. Expected a New York time like '9:30' or '16:00', or 'open' or 'close' with at most 1440 minutes like 'close-60m'
job 'FILLS' has the same name as job 2. Every job needs its own name (capitals don't count), since it names the job's reports and tickets
CHECK_EVERY_SECONDS is 0. Expected a whole number from 1 to 600
```

It also refuses a missing key, an unknown key (so `"tme_limit_minutes"` can't be silently ignored), an unknown setting, a value that isn't plain data (`JOBS = list()`), a file that isn't valid Python, a file with no `JOBS`, and a number far too big to mean (a time limit or offset over 1440 minutes, one day). `JOBS = []` is allowed: it pauses every job without deleting the file.

**Why a name and not just the script:** two jobs may run the same script with different arguments, and each needs its own report and ticket.

---

## 3b. When each job runs

`job_times` turns each `at` into a moment on today's calendar:

| `at` | Normal day (close 16:00) | Half day (close 13:00) |
|---|---|---|
| `10:30` | 10:30 | 10:30 |
| `open+5m` | 9:35 | 9:35 |
| `close-60m` | 15:00 | 12:00 |
| `close+20m` | 16:20 | 13:20 |

Clock times are New York times on the day of the open, so a daylight-saving change never shifts them. Every moment is kept in UTC, like the rest of Noctis.

---

## 3c. Running the day

Jobs run in time order, one at a time. Before a job's time, the scheduler sleeps in steps of at most `CHECK_EVERY_SECONDS`. **Why short steps:** a computer that sleeps pauses a long sleep, so the scheduler looks at the clock again every 30 seconds.

A job whose time comes while another job runs waits, then starts as soon as the first ends. Its report says how late it started ("Started: 2026-12-15 10:30 New York (20 min late)").

**A job that can't start in time is skipped.** Just before each job, the scheduler checks how late it is. More than `MISSED_GRACE_MINUTES` late means `skipped`, with an alert and a ticket. Waiting for an earlier job doesn't count as late, but only up to that job's time limit. *Example: the computer sleeps at 10:00 and wakes at 15:50. The 12:00 job is skipped, not run just before the close.*

If the computer sleeps past midnight, the old day's jobs are skipped and the same scheduler goes on with the new day. Windows wouldn't start a second one.

For each job, `Day`:

1. Saves the job as `running` in the daily record.
2. Calls `run_job`. It starts the script with the venv's Python from the repository folder, sends everything it prints (errors too) into the report, and waits. At `time_limit_minutes` it ends the job.
3. Saves the result: `passed`, `failed` (with the exit code), `killed` or `not_started`.
4. For anything but `passed`: one Discord alert and a ticket (section 3e), then saves that it was `reported`.

One job's trouble never stops the next: a report that can't be written, or an error while running it, fails only that job. A job whose start can't be saved isn't run, since a restart could run it twice.

**Nothing outlives its job.** Each job runs inside a Windows job object, a container Windows keeps for a program and everything it starts. When the job ends, hits its time limit, or the scheduler itself is killed, Windows ends everything in the container. So a `fill_stream.py` left by one check can't disturb the next one. On Linux, where a process group does the same work, a killed scheduler doesn't end its job (section 7).

**A check stopped halfway hasn't cleaned up.** Its SPY orders or shares may still be on the paper account, and the next check refuses to start while they are. The alert says to run a check with `--cleanup`. Cleaning up fixes Alpaca at once; `noctis_dev` follows the next time a fill stream or the audit runs.

Every report starts with a header and ends with the result:

```
Scheduler run of job 'audit'
Script: paper_audit_check.py --part audit
Scheduled: 2026-12-15 16:20 New York
Started: 2026-12-15 16:20 New York
Time limit: 60 min

...everything the script printed...

Result: failed, exit code 1
```

**Every paper check returns non-zero when anything fails.** A failed check, a crash, or a cleanup that leaves SPY shares or orders behind all exit 1. `paper_audit_check.py` exits 2 at the wrong time of day, and `paper_exit_check.py` exits 3 when nothing failed but a part wasn't tested. The rules are in one place, `exit_with` and `exit_after_cleanup` in `paper_helpers.py`. `tests/unit/test_scripts.py` fails for a check that doesn't use them, and for a new script until someone says how it reports a failure.

**Every paper check refuses to run while the bot runs on the same computer** (`src/main.py`): both trade the same paper account. During a dev test, set `JOBS = []`, or each scheduled check fails and opens a ticket.

---

## 3d. Restarts and missed jobs

The power can go out and the computer restart on its own. The Windows task's "at startup" trigger starts the scheduler again, and the daily record says where the day was:

| In the record | After a restart |
|---|---|
| `passed`, `failed`, `killed`, ... | Never run again. A failure not yet `reported` (the power went out first) is alerted and ticketed now |
| `running` (the power cut came mid-job) | Marked `interrupted`, alerted and ticketed, **never rerun**: a paper check stopped halfway may have left SPY orders open, and a blind rerun could make it worse |
| not there, its time less than `MISSED_GRACE_MINUTES` ago | Runs now, late |
| not there, its time more than `MISSED_GRACE_MINUTES` ago | Marked `skipped`, alerted and ticketed |

The first alert reads "Scheduler restarted: 1 job left today, 2 already finished" instead of the start alert. A restart after the day's summary sends nothing, so an evening reboot isn't news.

**A restart usually comes before the Wi-Fi.** The scheduler asks for the market calendar every `CHECK_EVERY_SECONDS` until it answers, for up to `CALENDAR_WAIT_MINUTES`. It alerts from the second failed try.

The record is written to a temporary file, forced onto the disk and then swapped in, so a power cut leaves the old record or the new one. A record that still can't be read, or that holds something the scheduler never writes, stops the day with one alert: guessing could run a job twice.

**Only one scheduler runs at a time.** It holds `scripts/reports/scheduler.lock` while it runs. A second one (a startup trigger while the morning one runs) sees the lock and stops without running anything. The lock file holds the day its owner is running: if that isn't today, the second one alerts, since today's jobs won't run. The lock is released when the process ends, even in a crash.

---

## 3e. Alerts and tickets

Every alert goes to the `health` kind (the `dev-all` channel, which takes every kind but critical on dev), except a refusal to start, which is critical (`dev-critical`):

| When | Alert |
|---|---|
| Start | `Scheduler started: 2 jobs today, the first at 10:30 New York.` |
| Restart | `Scheduler restarted: 1 job left today, 2 already finished. ...` |
| A failed run | `Scheduler: job audit (paper_audit_check.py) exited with code 1. Report: scheduler_audit_20261215_1620.txt. GitHub ticket #12 opened.` |
| Killed | `... was stopped at its 60 min time limit. ... It was stopped before its own cleanup. A paper check can leave orders or shares on the paper account: run one with --cleanup.` |
| Skipped | `... was skipped: its time, 10:30 New York, passed more than 15 min before it could start (was the computer off or asleep?). ...` |
| End of the day | `Scheduler done for Tue Dec 15: 1 passed, 1 failed (1 failed).` |

**An alert Discord doesn't take isn't lost.** It's saved in `logs/notifications_failed_scheduler.log` and sent again while the scheduler waits, marked "delayed". What's left at the end of the day goes out at the next start.

**A lasting problem is alerted once** when it starts and once when it ends, however many restarts and days it lasts: tickets off, tickets not working, the calendar, the daily record, settings problems. `scheduler.state.json` remembers them.

**Tickets hold only safe facts, because the repository is public:** the job, the script, the scheduled and actual start, the result, and the report's file name. Never the arguments, the output or an error's text (it can name private folders): those stay in the alert and the report. The text also passes through `logger.redact` before it leaves, and so does the reason in "GitHub ticket not created (...)".

**One open ticket per job.** Each job's ticket is titled `Scheduler: job audit failed`. A later failure of the same job, while that ticket is open, adds a comment instead of a second ticket. A passing run never closes it; only the owner does, once it's fixed. A failure after it's closed opens a new one.

**Why a plain call and not an agent:** a fixed template is predictable and free. An agent that reads the report and suggests a cause can be added on top later.

The repository comes from the clone's `origin` remote (`git remote get-url origin`), so no account name sits in the code.

---

## 4. Settings

| Setting | Value | What it changes | Where |
|---|---|---|---|
| `TIME_LIMIT_MINUTES` | `60` | How long a job may run before it's stopped. Longer than the longest paper check (the cycle check, 50 minutes), since a stopped check doesn't clean up | `scripts/scheduling/jobs_file.py`; per job `time_limit_minutes` in the jobs file |
| `MISSED_GRACE_MINUTES` | `15` | How late a job may still start after a restart or a sleep | `scripts/scheduling/jobs_file.py`; `MISSED_GRACE_MINUTES = ...` in the jobs file |
| `KEEP_REPORTS_DAYS` | `30` | Scheduler reports and daily records older than this are deleted each morning | `scripts/scheduling/jobs_file.py`; `KEEP_REPORTS_DAYS = ...` in the jobs file |
| `CHECK_EVERY_SECONDS` | `30` | The longest single sleep while waiting for a job | `scripts/scheduling/jobs_file.py`; `CHECK_EVERY_SECONDS = ...` in the jobs file |
| `CALENDAR_WAIT_MINUTES` | `60` | How long to keep asking Alpaca for the calendar before giving up on the day | `scripts/scheduling/jobs_file.py`; `CALENDAR_WAIT_MINUTES = ...` in the jobs file |
| `NOT_SCHEDULABLE` | `{"set_secrets.py", "paper_helpers.py", "discord_clean.py"}` | Scripts in `scripts/tools/` a job may never run | `scripts/scheduling/jobs_file.py` |
| Start time | 9:00 New York, weekdays | When the scheduler starts | The Windows task (section 4a) |
| `GITHUB_TOKEN` | a secret | Tickets on; without it tickets are off | The secret store, set with `scripts/tools/set_secrets.py --env dev` |

Only the scheduler's own files are deleted by `KEEP_REPORTS_DAYS`: names starting `scheduler_`. The checks' own reports in `scripts/reports/` stay.

---

## 4a. Setting up the Windows task (owner, once)

Step 1: make the GitHub token. On GitHub, **Settings → Developer settings → Fine-grained tokens → Generate new token**. Repository access: only this repository. Permissions: **Issues: Read and write**, nothing else. Copy it straight into `python scripts/tools/set_secrets.py --env dev` at the `GITHUB_TOKEN` prompt (the typing is hidden).

Step 2: write `scripts/jobs.py`, then check it: `python scripts/scheduler.py --check`. It prints each job's time today, or every problem in the file.

Step 3: open **Task Scheduler → Create Task** (not "Create Basic Task"):

- **General:** name it `Noctis scheduler`. Choose **Run whether user is logged on or not**, and leave **Do not store password** unticked: the secrets are in Windows Credential Manager, which the task can only read with your password stored.
- **Triggers:** two of them. **Weekly**, Monday to Friday, 9:00 (New York time; set the computer's clock to New York or convert). And **At startup**.
- **Actions:** Start a program. Program: the full path to `venv\Scripts\python.exe`. Arguments: `scripts\scheduler.py`. Start in: the repository folder.
- **Conditions:** untick **Start the task only if the computer is on AC power**. Tick **Wake the computer to run this task**.
- **Settings:** tick **Run task as soon as possible after a scheduled start is missed**. **If the task is already running:** **Do not start a new instance**. Untick **Stop the task if it runs longer than** (the scheduler runs all day; each job has its own limit).

Step 4: in Windows' power settings, never sleep. A sleeping computer runs nothing.

Step 5: right-click the task → **Run** once on a trading day and watch `dev-all` for the start alert.

---

## 5. What it saves

Nothing goes to the database: the scheduler only starts scripts, which save what they save themselves.

- `scripts/reports/scheduler_<job>_<YYYYMMDD>_<HHMM>.txt`: one report per run (header, output, result).
- `scripts/reports/scheduler_<YYYY-MM-DD>.json`: the daily record, one entry per job: `state`, `scheduled`, `started`, `ended`, `exit_code`, `detail`, `still_running`, `report`, `reported`. The entry `#day` says whether the summary went out.
- `scripts/reports/scheduler.state.json`: the lasting problems already alerted.
- `scripts/reports/scheduler.lock`: held while a scheduler runs; holds the day it's running.
- `logs/notifications_failed_scheduler.log`: alerts waiting to be sent again.

All of `scripts/reports/` is git-ignored. Tickets in GitHub hold only the safe facts in section 3e.

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| Not dev, or `DB_NAME` isn't `noctis_dev` | Exit 78, nothing runs | Critical, each start (with `--check`, only printed) | The settings are fixed |
| No `DISCORD_BOT_TOKEN`, or the secret store can't be read | Every job still runs | None can go out: an error in `logs/scheduler/health.log`, and failures in GitHub tickets | The token is set |
| A bad Discord route, or a problem in the settings file | Every job still runs | Once, and once when it's fixed | The setting is fixed |
| The jobs file is missing or has any problem | Exit 2, nothing runs | Once, listing every problem | The file is fixed |
| Alpaca's calendar can't be read (no network yet, Alpaca down, no paper keys) | Asks again for `CALENDAR_WAIT_MINUTES`, then nothing runs today, exit 1 | From the second try, then when it answers or when it gives up | It answers, or the next start |
| The market is closed today | Nothing runs, exit 0 | Once | The next trading day |
| A job exits non-zero, crashes, can't start or hits its time limit | That job ends; the next one runs | Once per run, plus a ticket | Every run stands on its own |
| A power cut mid-job | After the restart: `interrupted`, not rerun | Restart alert, then one for the job, plus a ticket | The owner checks the paper account |
| A job missed by more than `MISSED_GRACE_MINUTES` (computer off or asleep) | `skipped` | Once, plus a ticket | Every run stands on its own |
| No `GITHUB_TOKEN`, or no GitHub `origin` remote | Every job still runs; no tickets | Once: "GitHub tickets are off" (`logs/scheduler/health.log` says why), and once when they're on | The token is set |
| GitHub refuses or can't be reached | The job's alert says "GitHub ticket not created (...)"; no retry | Once when tickets stop working, once when they work again | A ticket goes through |
| Discord is down | Every job still runs; alerts are logged, saved and sent again | All of them, late | Discord answers while a scheduler runs |
| A report can't be written | That job is `not_started`; the next one runs | Once, plus a ticket | Every run stands on its own |
| The daily record can't be saved | No job starts until it can; a result stays in memory until the next save | Once, and once when it works | The file can be written |
| A process won't end when its job is stopped | The next job still runs | In the job's alert: "a process it started is still running" | The owner ends it |
| The daily record can't be read, or is damaged | Nothing more runs today, exit 1 | Once | The owner fixes or deletes the file |
| A second scheduler starts | It stops at once without running anything | None; once if the first is stuck on another day | The first one ends |
| The scheduler itself crashes | Nothing more runs today, exit 1 | Once: "Scheduler crashed. ..." (the error is in the log) | The next start |

---

## 7. Known limits

- **The computer has to be on, awake and online.** A power cut or a lost connection means missed jobs. They're skipped and reported once it's back. Running on a server would fix it; the scheduler stays off the VM, which runs the live bot.
- **Ending the scheduler by hand ends its job too**, halfway. It's marked `interrupted` at the next start.
- **A killed or interrupted paper check can leave SPY orders or shares on the paper account.** The scheduler doesn't clean up; the owner runs a check with `--cleanup`.
- **An alert or ticket can repeat once** when the power goes out between sending it and saving that it was sent.
- **The record knows a job by its name.** A job renamed during the day counts as new: after a restart it can run again, and a run cut off under the old name isn't reported. Rename jobs after the day's summary.
- **Only a bot on the same computer is noticed** by the paper checks.
- **Run it on one computer only.** The lock is a file on that computer: a second computer's scheduler would run the same jobs on the same paper account.
- **On Linux, a scheduler that is killed leaves its job running**, and section 4a's setup doesn't apply: it would be started by cron or systemd. The scheduler hasn't run on Linux yet.
- **Tickets are found among the first 1,000 open issues.** With more open issues than that, a failing job could get a second ticket.
- **The jobs file is read once, at the start.** A change applies from the next start (the next morning, or a restart).
- **Times are minutes only.** No seconds; a job can't run twice a day under one name (give it two names).

---

## 8. Checking it

- `tests/unit/test_scheduler_jobs.py`: every rule of the jobs file, and that every problem is listed at once.
- `tests/unit/test_scheduler_times.py`: clock times in winter and summer, open- and close-relative times, half days.
- `tests/unit/test_scheduler_run_job.py`: exit codes, saved output (non-ASCII too), and the time-limit kill of a hung script and the process it started, and that nothing outlives a finished job or a killed scheduler, on tiny real scripts.
- `tests/unit/test_scheduler_day.py`: time order and waiting, the daily record, restarts, interrupted and skipped jobs, every alert, tickets on and off, tickets stopping and recovering, a computer that slept, a record that can't be saved, and failures a restart cut off.
- `tests/unit/test_scheduler_state.py`: the record read back after a restart, a damaged record, a locked file, the lock and old reports.
- `tests/unit/test_scheduler_tickets.py`: one open ticket per job, comments on repeats, pull requests ignored, every page read, GitHub refusing or unreachable, secrets masked, the repository read from the remote.
- `tests/unit/test_scheduler_main.py`: the dev-only refusal, a bad jobs file, a closed market, an unreadable calendar or record, the lock, old reports deleted, `--check`, waiting for the network, the day after midnight, and the real alert sender and calendar reader over fake connections.
- `tests/unit/test_scripts.py`: every check uses the shared exits, and calls `src/` with arguments that fit.
- `tests/unit/test_paper_checks.py`: the checks' own safety steps (the bot running, cleanup after a failed trade) and the shared exits.
- By hand (the owner runs it): `python scripts/scheduler.py --check` after any change to the jobs file.
