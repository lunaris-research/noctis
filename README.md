# Noctis

An algorithmic day-trading bot in Python. It trades stocks through Alpaca, keeps every signal, decision, order and fill
in SQL Server (Azure SQL in production), and reports through Discord. It is built so that live trading, backtests and
machine-learning training run the same strategies, features, sizing and risk rules.

The bot is being redesigned. It runs on Alpaca's paper account; new strategies start in shadow mode, where every
signal is decided and saved but no order is sent.

## How a cycle works

```
watchlist → candles → strategies → entry model → risk → order review → save → order → fills
```

1. **Watchlist** (`src/watchlist`): which tickers to look at today. Tickers the bot holds are always included.
2. **Data** (`src/data`): closed candles from Alpaca (SIP volume), checked before any strategy sees them.
3. **Strategies** (`src/strategies`): data in, signal out. A strategy never touches the database, the broker or the clock.
4. **Entry model** (`src/ml`): an optional model that may stop a buy. It never sees sells.
5. **Risk** (`src/risk`): sizes each buy and runs the guardrails (kill switch, daily halts, budget, exposure, audit blocks and more).
6. **Order review** (`src/order_review`): last checks at the fresh price (market open, stale price, price moved, open orders).
7. **Execution** (`src/execution`): the order row is saved before it is sent; every buy is a bracket (stop and target).
8. **Fills** (`src/fills`, `src/fill_stream.py`): a separate process saves every fill from Alpaca exactly once.
9. **Exits and audit** (`src/exits`, `src/audit`): day positions close before the bell; an end-of-day audit matches the
   database against Alpaca's records.

Sells are never blocked: the kill switch, halts and audit blocks stop buys only.

## Project layout

```
src/
  main.py              The trading bot
  fill_stream.py       The fill listener (second process)
  watchdog.py          Alerts when either process stops sending heartbeats
  app/                 Startup, environment checks and the scheduled jobs
  engine/              One cycle, from candles to orders
  watchlist/ data/ strategies/ risk/ ml/ order_review/ execution/ exits/ fills/ audit/ labels/
  monitoring/          Health checks and heartbeats
  notifications/       Discord alerts
  credentials/         Secrets (from the keyring on a laptop)
  storage/             All SQL the bot runs
  config/              Settings and constants
sql/
  schema.sql           The whole schema in one file
  migrations/          The same schema, one change at a time
  views.sql            Every derived value (counts, P/L) lives in a view
scripts/scheduler.py   Runs the owner's chosen scripts on trading days (docs/guides/scheduler.md)
scripts/tools/         Paper-account checks and setup helpers
tests/unit/            Fast tests, no database
tests/integration/     Tests against a throwaway SQL Server Express database
docs/                  Module guides, the code style and the protection map
```

## Setup

1. Create a virtual environment and install the dependencies:

   ```bash
   python -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. Create the database: run `sql/schema.sql`, then `sql/views.sql`.

3. Copy `.env.example` to `.env.dev` and fill in the settings (database server and name, `TRADING_MODE=paper`,
   `SECRETS_SOURCE=keyring`). Secrets never go in this file.

4. Put the secrets (Alpaca paper keys, the database password, the Discord bot token, the FMP key) into the keyring:

   ```bash
   python scripts/tools/set_secrets.py --env dev
   ```

5. Start the two processes:

   ```bash
   python src/main.py --env dev
   python src/fill_stream.py --env dev
   ```

   A bad environment, settings file or trading mode stops the process at startup with exit code 78. Anything else
   that is wrong (a bad strategy or setting) is skipped and alerted, and the rest of the bot keeps running.

## Tests

```bash
pytest tests/unit
pytest tests/integration    # needs SQL Server Express at localhost\SQLEXPRESS (or set TEST_DB_SERVER)
```

The integration tests rebuild a `noctis_test` database from the migrations and never read a settings file.

On every push and pull request, GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the unit
tests, scans every commit for secrets with gitleaks (the same version as the pre-commit hook) and checks the pinned
requirements for known vulnerabilities with `pip-audit -r requirements.txt`. The integration tests run only locally.

## Docs

- [docs/architecture.md](docs/architecture.md): how the whole system fits together. Start here.
- [docs/guides/](docs/guides/): a beginner guide for each module.
- [docs/operations.md](docs/operations.md): the runbook: deploy, restart, roll back, and what to do for each alert.
- [docs/protections.md](docs/protections.md): every safety check on orders, fills and accounts, and its only callers.
- [CONTRIBUTING.md](CONTRIBUTING.md): branches, tests, pull requests and releases.
- [docs/code_style.md](docs/code_style.md): how the code is written.
- [docs/test_reasons.md](docs/test_reasons.md): how to decide which tests a change needs.

## Disclaimer

This software is for educational and research purposes only and does not constitute financial advice. It trades
against Alpaca's paper account by default; enabling live trading is done at your own risk. The author assumes no
liability for financial losses incurred through use of this software. See the [LICENSE](LICENSE) for the full
warranty disclaimer.
