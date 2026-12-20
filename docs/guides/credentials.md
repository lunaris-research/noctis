# Secrets and Environments (`src/credentials/`, `src/app/environment.py`, `src/app/boot.py`)

Two questions every Noctis process answers before it does anything:

1. **Where am I?** Which environment (dev, test, prod), which Alpaca account (paper or live), which database. Getting this wrong is the one mistake that can't be undone later (a dev run placing orders on the live account), so a doubt here is the only thing that stops the bot at startup.
2. **What are my secrets?** Alpaca keys, the database password, the Discord bot token, the FMP key, and the script scheduler's GitHub token. They never sit in a file in the repo folder: on the laptop they live in **Windows Credential Manager**, read through the `keyring` library; on the VM they live in **Azure Key Vault**, read with the VM's own Azure identity (no password needed to open the vault).

Everything else (server names, the trading mode, which secret store) stays in the environment's **settings file** (`.env.dev`, `.env.test`, `.env`).

**Words used here:**

- **Secret:** a value that gives access to something (an API key, a password, a token). It must never appear in a file, a log or an alert.
- **Environment:** which setup a process runs as: `dev` and `test` on the laptop, `prod` on the VM.
- **Settings file:** the environment's file of plain settings (`.env.dev`, `.env.test`, `.env`). It holds no secrets.
- **Store:** where the secrets are kept and read from (the keyring on the laptop, Key Vault on the VM).
- **Masking:** replacing a secret's value with `********` wherever text leaves the process.

**Files:**

| File | What it does |
|---|---|
| `credentials/__init__.py` | Front door: `configure`, `get`, `require`, `is_configured`, `where`, `SECRET_NAMES`, `RETIRED_SECRET_NAMES`, `MissingSecret`, `alpaca_key_names` |
| `credentials/seam.py` | The one place that reads secrets: caches what it finds, re-asks for what's missing, masks every value. It never imports a store's library: any error from the store reads as missing. Before `configure` it holds `NO_STORE`, which has nothing |
| `credentials/stores.py` | `KeyringStore` (one entry per secret, service `noctis-<environment>`); `KeyVaultStore` (prod on the VM: one vault secret per secret, `_` spelled `-`); `STORES` = the `SECRETS_SOURCE` values it knows (tests swap in a fake store here) |
| `credentials/setup.py` | `run_setup`, behind `scripts/tools/set_secrets.py` |
| `app/environment.py` | Identity only: `pick_environment`, `load_environment` (for scripts too), `enter_environment` + `refuse` (exit 78) |
| `app/boot.py` | Starting a process: `PROCESS_SECRETS` (what each process needs, as a table), `SCRIPT_SECRETS` (what only scripts read, per environment), `process_secrets`, `secrets_for` (what `set_secrets.py` asks for), `missing_secret_problems`, `wait_for_secrets`, `boot` → `Booted` |

---

## 1. The big picture

```
 python src/main.py --env dev                (or NOCTIS_ENV=dev, or nothing: dev)
        │
        ▼
 app.boot("bot", argv, stop=..., extra_problems=strategy problems)       (the fill stream: boot("fill_stream", argv))
        │
        ▼
 enter_environment("bot", argv)
   ├─ pick the name:   --env flag → NOCTIS_ENV → "dev"       (never from a settings file)
   ├─ read its file:   dev → .env.dev   test → .env.test   prod → .env
   │     a secret left in the file → not loaded, masked, problem "remove it"
   ├─ TRADING_MODE     must be paper or live                       ─┐
   ├─ SECRETS_SOURCE   must be a store credentials knows ("keyring"; "keyvault" prod only) │ any failure here:
   ├─ credentials.configure("dev", "keyring")                        │ REFUSE (exit 78)
   └─ dev / test guard: paper only, DB_SERVER in DEV_DB_SERVERS     ─┘
        │
        ▼
 missing_secret_problems  ── one problem per missing secret (recorded + alerted by start_process)
        │
        ▼
 start_process("bot", env, token=credentials.get("DISCORD_BOT_TOKEN"), ...)
        │
        ▼
 wait_for_secrets(Alpaca keys)   ── checks every 60 s until found (or Ctrl+C), alerts once when found
        │
        ▼
 Booted(env, settings, health reader, commit, keys)   ── None only after a stop during the wait (bot_stopped saved)
        │
        ▼
 main.py: build the Alpaca clients for booted.paper → run_bot      fill_stream.py: build the broker + stream → run
```

Both processes boot the same way (`app.boot`); only what they build afterwards differs. The fill stream doesn't need the FMP key and has no stop flag, so its boot waits until the keys are found.

---

## 2. The front door

Every secret is read through `credentials`, never from `os.environ` or a settings file:

| Name | What it does | Called by |
|---|---|---|
| `configure(environment, source)` | Points the seam at one environment's store, once per process | `app.enter_environment` |
| `get(name)` | The secret's value, or `None` when it's missing or the store can't be read | `app.boot`, `app.environment` (the bot token) |
| `require(name)` | The same, but raises `MissingSecret` when it's missing | `storage.connections` (`DB_PASSWORD`), `watchlist.screener` (`FMP_API_KEY`), scripts |
| `is_configured()`, `where()` | Whether `configure` ran; which store, for messages | `app.boot` |
| `alpaca_key_names(trading_mode)` | The Alpaca key names for paper or live | `app.boot` |
| `SECRET_NAMES`, `RETIRED_SECRET_NAMES` | Every secret the bot knows; old ones that are reported if still in a file | `app.boot`, `app.environment` |

Every value `get` and `require` return is masked (section 3c). A new secret goes into `SECRET_NAMES` first.

### Scripts

Scripts call `app.load_environment("dev")` (it raises `IdentityError` instead of exiting 78, so the script decides) and then `credentials.require(...)`. `connect_paper` (`scripts/tools/paper_helpers.py`) does this for every paper check.

---

## 3a. The secrets

| Name | Used by | When it's missing |
|---|---|---|
| `ALPACA_API_KEY_PAPER` / `ALPACA_SECRET_KEY_PAPER` (or `_LIVE`) | `main`, `fill_stream` | the process **waits** before building its clients, checking every `SECRET_RETRY_SECONDS` (60); one alert when they turn up |
| `DB_PASSWORD` | `get_connection` | every database step fails with `MissingSecret` and is retried each tick (alerted once by its job, once when it works) |
| `DISCORD_BOT_TOKEN` | `notifications.configure`, and a startup refusal's alert | nothing is posted: every message is logged, and critical ones are saved and sent once the token is set and the process restarts |
| `FMP_API_KEY` | `screener` | the screen raises `MissingSecret`, the watchlist job retries each tick; strategies see only the tickers they hold |
| `GITHUB_TOKEN` | `scripts/scheduler.py` only (`SCRIPT_SECRETS` in `app/boot.py`, so `set_secrets.py --env dev` asks for it, `--env test` doesn't, and no bot process needs it) | the scheduler opens no GitHub tickets; it says so once in Discord, until the token is set, and still runs every job (`docs/guides/scheduler.md` section 6) |

At startup each missing one is one `settings_problem` row in `bot_events`; they all go out in the startup's one problems alert.

**A bad `KEY_VAULT_URL`** is refused by the store before anything is contacted, so every Key Vault secret reads as missing with `KEY_VAULT_URL isn't a Key Vault address`.

**"Missing" includes "unreachable".** If the store can't be read (`keyring.errors.KeyringError`, e.g. Key Vault not reachable while the VM boots), the secret counts as missing and is asked for again the next time it's needed. **Any other error from the store counts as missing too**: Windows can raise its own credential errors the keyring library doesn't wrap, and a store is swappable code, so a bug in it must never crash startup or drop an alert. It's logged once with its traceback.

**A missing database setting is like a missing password.** `get_connection` raises `DatabaseNotConfigured` (naming the setting) for a missing or blank `DB_*` setting, or a `DB_TRUST_SERVER_CERT` that isn't yes / no, before trying to connect. `storage.connections.CONNECT_ERRORS` lists everything "the database can't be reached" can raise; the fill stream catches it and keeps listening.

**Found values are kept; missing ones aren't.** Once a secret is found it isn't read from the store again for the life of the process, so a rotated key needs a restart. A missing one is looked up again every time, so setting it fixes the running process.

**The seam never reads environment variables.** A `DB_PASSWORD` in your shell or in `.env.dev` is ignored. The one in `.env.dev` is reported ("remove it") and masked.

**Retired webhooks are reported too.** `DISCORD_TRADES_HOOK`, `DISCORD_ROUTINE_HOOK` and `DISCORD_CRITICAL_HOOK` (`credentials.RETIRED_SECRET_NAMES`; the old Discord server is retired) are no longer used. One left in a settings file is masked, not loaded, and reported as "isn't used any more; remove it".

---

## 3b. Identity checks: the only deliberate stops

Everything else in Noctis falls back and runs on. These five refuse to start:

| Check | Example refusal |
|---|---|
| unknown environment | `Unknown environment 'staging'. Expected one of ['dev', 'test', 'prod']` |
| its settings file missing or unreadable | `test's settings file .env.test isn't in C:\...\algorithmic-trading-bot` |
| `TRADING_MODE` not paper / live | `TRADING_MODE 'Lvie' in .env.dev isn't one of ['paper', 'live']` |
| unknown `SECRETS_SOURCE` | `SECRETS_SOURCE '' in .env.dev isn't one of ['keyring', 'keyvault']` |
| dev / test guard | `dev runs only on paper; TRADING_MODE is 'live'`, `dev runs only against DEV_DB_SERVERS ['localhost\\SQLEXPRESS']; DB_SERVER is 'example.database.windows.net'` or `dev can't read secrets from Key Vault (it holds prod's keys); set SECRETS_SOURCE in .env.dev to keyring` |

A refusal:

- writes **nothing** to the database (nothing has connected yet),
- logs one critical line and posts one critical alert through the bot. When the refusal came before the environment's own store was set (a missing file, a bad `TRADING_MODE` or `SECRETS_SOURCE`), `enter_environment` first points credentials at that environment's store in `REFUSAL_SECRETS_SOURCES` (the keyring for dev and test, Key Vault for prod). Then it sets up notifications for that environment's channels with `DISCORD_BOT_TOKEN` from the store (`save_failed=False`), so the alert goes to its critical channel: `dev-critical` for dev and test; for prod, the trading mode its settings file named (`IdentityError.trading_mode`), or `live-critical` when it named none that could be read (`refusal_channel`). An unknown environment name, or a token that can't be read, means the refusal is only logged. An alert that can't be posted (Discord down) isn't saved; one error line says the log is its only record. A refused process isn't restarted, so a silent refusal would go unnoticed.
- exits with **code 78**. The VM's systemd unit will list 78 in `RestartPreventExitStatus`, so a refused bot isn't restarted in a loop.

**Identity comes from the settings file only.** `TRADING_MODE`, `SECRETS_SOURCE`, `KEY_VAULT_URL` and the `DB_*` settings are dropped from the environment variables before the file loads, so a stale `TRADING_MODE=live` or `DB_SERVER` in the shell (or a systemd `Environment=` line) can never pick the account or the database. The file is read with `${NAME}` left as plain text (`interpolate=False`), so a line like `DB_SERVER=${DB_SERVER}` can't pull the shell's value back in either.

`DEV_DB_SERVERS` (`constants.py`) is compared trimmed and in any case: `" LOCALHOST\sqlexpress "` matches. A new dev server is refused until it's added there.

**Discord channels follow the environment:** dev and test post to the `dev` channels; prod posts to `paper` or `live` by `TRADING_MODE`. The startup row reads "started on dev (paper)" (process `bot`, with the commit in `git_commit`).

---

## 3c. Masking

Every value `credentials` returns is added to a private set in `logger` (it never prints, its `repr` is just `<6 masked values>`). `redact()` replaces each one with `********` in every log line and every Discord message. Longer values are hidden first, so a value that holds another is hidden whole as one `********`.

A value shorter than `MIN_MASK_CHARS` (6) isn't masked: hiding `a` would turn every `a` in every log line into `********`. `credentials` warns once, by name, to use a longer secret. `set_secrets.py` refuses to save one, so a short secret can only get into the store from outside the script.

Where masking applies: log messages, exception tracebacks and stack text (`stack_info`), Discord messages, and the `details` of every `bot_events` row (`insert_bot_event` redacts them). A crash nothing caught is masked too. `main.py` and `fill_stream.py` call `logger.install_excepthook()` first, so the traceback Python writes to stderr (the systemd journal on the VM) goes through `redact()`, in the main thread and in any other thread. `Booted` leaves the Alpaca keys out of its printed form, so a `print`, a debugger or a failed test doesn't show them.

`MASK_ENV_VARS` now holds only `DB_USER` (still in the settings file). Masking is the safety net: secrets are still never logged on purpose.

---

## 3d. Setting the secrets (owner)

```
python scripts/tools/set_secrets.py --env dev
Secrets in the keyring (service 'noctis-dev'):
  ALPACA_API_KEY_PAPER: set
  ALPACA_SECRET_KEY_PAPER: set
  DB_PASSWORD: missing
  DISCORD_BOT_TOKEN: set
  FMP_API_KEY: set
  GITHUB_TOKEN: missing
ALPACA_API_KEY_PAPER (set; type a new value, or Enter to keep it):        ← typing is hidden
...
DB_PASSWORD (missing; type a new value, or Enter to keep it):
Saved DB_PASSWORD
```

- Never prints a value, writes nothing to disk; Enter keeps the stored one; what you type is trimmed.
- Run it in a real terminal (PowerShell or Command Prompt). In some IDE run windows Python can't hide what you type, so the script stops there before asking anything.
- A value shorter than 6 characters isn't saved ("too short to hide in logs and alerts"); the run ends with code 1.
- `--env test` does the same for `noctis-test`. There's no `--env prod`: prod's secrets live only in Key Vault on the VM, never on the laptop (so `--env prod` on the laptop finds none, waits and alerts).
- `--reader dev` stores `claude_reader`'s password for `.claude/tools/read_db.py` (service `noctis-reader`, entry `dev`). `reader.local.json` keeps server, database, user and cert; a `password` left in it is ignored with "remove it".

**Prod on the VM:** the owner adds each secret in the Azure portal (Key Vault → Secrets → Generate/Import) under its vault name: `DB_PASSWORD` becomes `DB-PASSWORD`, `ALPACA_API_KEY_PAPER` becomes `ALPACA-API-KEY-PAPER`, and so on (Key Vault allows no `_`). The VM's managed identity has the "Key Vault Secrets User" role (read only); the owner has "Key Vault Secrets Officer". `.env` on the VM says `SECRETS_SOURCE=keyvault` and `KEY_VAULT_URL=https://<vault name>.vault.azure.net/`. The store signs in only as the machine's managed identity, never as a person's `az login`, so the same code on the laptop can't reach the vault.

Each settings file needs `SECRETS_SOURCE=keyring` (dev / test) and `TRADING_MODE`; `.env.dev` needs the full `DB_*` settings (`DB_SERVER`, `DB_NAME`, `DB_USER`, `DB_TRUST_SERVER_CERT`), since it's no longer layered over `.env`.

Claude can't read the keyring: `.claude/settings.json` denies shell commands that mention `keyring`, `cmdkey` or `StoredCredential` (a speed bump, not a wall). It also denies Claude edits to `.claude/tools/` (`read_db.py` runs without a prompt and reads the keyring, so an edited copy could read other entries); the owner makes changes there. `read_db.py` accepts only `yes` / `no` for `trust_server_cert`, the one connection value it doesn't brace.

---

## 4. Settings

In each environment's settings file:

| Setting | Values | What it changes |
|---|---|---|
| `TRADING_MODE` | `paper`, `live` | Which Alpaca account and keys, and the Discord channels in prod |
| `SECRETS_SOURCE` | `keyring`, `keyvault` (prod only) | Which store the secrets come from |
| `KEY_VAULT_URL` | `https://<name>.vault.azure.net/` | The vault, when `SECRETS_SOURCE=keyvault`; missing or malformed is a startup problem (secrets read as missing) |
| `DB_SERVER`, `DB_NAME`, `DB_USER`, `DB_TRUST_SERVER_CERT` | | The database; `DB_TRUST_SERVER_CERT` is yes or no |

In `config/constants.py` and `config/settings.py`:

| Setting | Value | What it changes |
|---|---|---|
| `DEV_DB_SERVERS` | `["localhost\\SQLEXPRESS"]` | The only servers dev and test may use |
| `SECRET_RETRY_SECONDS` | `60` | How often a process waiting for its Alpaca keys checks again |
| `MIN_MASK_CHARS` | `6` | The shortest secret that can be masked |
| `REFUSAL_SECRETS_SOURCES` | `{"dev": "keyring", "test": "keyring", "prod": "keyvault"}` | The store a refusal reads the bot token from (section 3b) |
| `VAULT_RETRIES`, `VAULT_CONNECT_SECONDS`, `VAULT_READ_SECONDS` | `1`, `5`, `10` | How fast a Key Vault read gives up (the sign-in and the vault): a vault that's down reads as missing within seconds, not minutes, so startup records and alerts it and a stop isn't held up |
| `MASK_ENV_VARS` | `["DB_USER"]` | Settings-file values masked like secrets |

---

## 5. What it saves

Nothing in the database. The secrets live only in the store. At startup `start_process` saves one `settings_problem` row in `bot_events` for each missing secret (`docs/guides/app.md`); a refusal saves nothing, because nothing has connected yet.

---

## 6. When things go wrong

| Failure | What happens | Alert | Ends when |
|---|---|---|---|
| An identity check fails | The process refuses to start: exit 78, nothing written (section 3b) | one critical alert, if the bot token can be read | The settings file is fixed |
| A secret is missing | Depends on the secret (section 3a); the bot runs on | the startup problems alert | The secret is set (the bot token and the Alpaca keys need a restart) |
| The store can't be read, or raises anything | The secret counts as missing and is asked for again next time; logged once with its traceback | as a missing secret | The store answers |
| A secret shorter than `MIN_MASK_CHARS` | Used but not masked; a warning, once, by name | none | A longer secret is set |
| A secret left in the settings file | Not loaded, masked, reported "remove it" | the startup problems alert | It's removed from the file |

---

## 7. Known limits

- **A prod refusal with no readable `.env` is only logged.** A bad `TRADING_MODE` or `SECRETS_SOURCE` still alerts (the refusal reads the bot token from Key Vault with the file's `KEY_VAULT_URL`), but a missing or unreadable `.env`, or a bad `KEY_VAULT_URL`, leaves no vault address, so the refusal is only in the journal and `health.log`. systemd doesn't restart it (code 78), and the watchdog on the VM reads the same `.env` and refuses too, so nothing on the VM alerts; check the services after any change to `.env`.
- **The database password is still a password**, kept in Key Vault. Logging in to Azure SQL as the VM's managed identity (no password at all) is a later ticket.
- **A rotated secret needs a restart** (found values are cached).
- **The bot token is read once at startup**: set it later and only a restart picks it up (the startup problem says so).
- **The fill stream waits for its Alpaca keys without a stop flag**: Ctrl+C ends it at once (nothing is running yet).
- **While the bot waits for its Alpaca keys nothing runs, exits included**; Alpaca's stop and target orders still protect open positions.
- **Each process picks its environment on its own**: the VM's two systemd units must both pass `--env prod` (nothing checks that the bot and the fill stream match).
- **The keyring block is a speed bump**: a command that imports `credentials` without saying "keyring" isn't blocked.

---

## 8. Checking it

- `pytest tests/unit/test_credentials_seam.py tests/unit/test_credentials_keyvault.py tests/unit/test_credentials_setup.py tests/unit/test_logger_masking.py tests/unit/test_app_environment.py tests/unit/test_app_boot.py tests/unit/test_watchlist_screener_secrets.py`: the seam, the setup script's logic, masking, every identity check and the boot, with a fake store.
- `scripts/tools/set_secrets.py --env dev` lists which secrets are set (the owner runs it).
