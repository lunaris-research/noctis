# Contributing to Noctis

How a change gets from an idea into the bot: one branch, tests first, a pull request, and a release. To set up the project, follow "Setup" in the [README](README.md#setup). To learn how the system fits together, read [docs/architecture.md](docs/architecture.md).

## Branches

- **`main`** holds released code and what goes into the next release. Nobody pushes to it directly.
- **One branch per piece of work,** short-lived, made from the latest `main`. Unrelated changes get their own branch.

| Prefix | For | Example |
|---|---|---|
| `feat/` | Something new | `feat/heartbeat` |
| `fix/` | A bug | `fix/old-candle-buys` |
| `chore/` | Docs, tooling, clean-up | `chore/ci-workflow` |
| `hook/` | Claude Code hooks | `hook/secret-wall` |

```bash
git checkout main
git pull
git checkout -b fix/short-name
```

## Making a change

1. **Write the test first.** Run it and see it fail for the right reason, then write the code. A bug fix starts with a test that reproduces the bug. [docs/test_reasons.md](docs/test_reasons.md) helps you decide what to test.
2. **Write the code** in the style of [docs/code_style.md](docs/code_style.md), then go through its "Failure checklist".
3. **Update the docs in the same branch:**
   - the module's guide in [docs/guides/](docs/guides/), when its behavior changes;
   - [docs/protections.md](docs/protections.md), when you add a safety check, or a new way to reach Alpaca or the trade tables;
   - [docs/operations.md](docs/operations.md), when you add an alert or change how the bot is run.
4. **Run the tests.**

### Rules that matter most

- **Sells are never blocked.** A limit, halt or failed check may stop a buy, never an exit.
- **Orders go out only through the existing path.** [docs/protections.md](docs/protections.md) lists every call that can move money, and the only code allowed to make it.
- **The bot never crashes at startup over a bad strategy or setting.** It skips it, records it and alerts.
- **Alpaca's trading and data clients are built only in `src/alpaca_client.py`,** so the rate limiter is always attached.

### Changing the database

1. Add `sql/migrations/NNN_name.sql` with the next number. Never edit a migration that has already run.
2. Make the same change in `sql/schema.sql`. Derived values go in `sql/views.sql`, not in a column.
3. For a new table, grant `bot_role` what it needs in the same migration. A table that only grows gets `DENY UPDATE, DELETE`.
4. Add the migration to `BUILD_FILES` in `tests/integration/conftest.py`, before `views.sql`.
5. Put each new table or column in one of the lists in `tests/integration/test_claude_reader_permissions.py`. The test fails until you do.

## Tests

| Tests | Command | Needs |
|---|---|---|
| Unit | `pytest tests/unit` | No keys and no database |
| Integration | `pytest tests/integration` | SQL Server Express at `localhost\SQLEXPRESS`, or the server named in `TEST_DB_SERVER` |

The integration tests drop and rebuild a database called `noctis_test` on every run, so never keep anything in it.

**Run the integration tests yourself before every pull request.** GitHub runs only the unit tests.

## Environments

Each environment has its own database and settings file, so a test can never touch real records.

| Environment | Where | Database | Alpaca account |
|---|---|---|---|
| `test` | Your computer, during the tests | `noctis_test`, rebuilt every run | None: the tests use stand-ins |
| `dev` | Your computer | `noctis_dev` | A paper account of its own |
| `prod` | The production VM | Azure SQL | Its own account, never shared with `dev` |

The bot refuses to start in `dev` or `test` with `TRADING_MODE=live`, or against a server that isn't listed in `DEV_DB_SERVERS`.

## Keeping secrets and private data out

The repo is public, and so is its history. A secret that was pushed once has leaked, even after it's deleted.

- Install the commit check once per clone. It needs [gitleaks](https://github.com/gitleaks/gitleaks) (on Windows: `winget install Gitleaks.Gitleaks`):

  ```bash
  pre-commit install
  ```

- **If it blocks your commit, take the secret out.** Never skip the check.
- Secrets go in the keyring, never in a file. `.env` files hold settings only, and are never committed.
- Code, tests and docs hold no account numbers, server names, emails or real money amounts. Numbers in tests are made up.

## Commits

One line, in the past tense, that says what changed and is clear without opening the diff:

```
Added a database lock wait and row versioning
Fixed the live budget check never reporting its recovery
```

Look at `git status` before every commit, and add files by name.

## Pull requests

1. Push the branch and open a pull request into `main`:

   ```bash
   git push -u origin fix/short-name
   ```

2. Say what changed, why, and how you checked it. Name any migration, new setting or other step the release will need.
3. Wait for the three checks on GitHub to pass:

   | Check | What it does |
   |---|---|
   | `unit-tests` | Runs the unit tests on Linux |
   | `gitleaks` | Scans every commit for secrets |
   | `pip-audit` | Looks for known vulnerabilities in the pinned packages |

4. Read the whole diff once more. The owner reviews and merges every pull request.
5. Merge with a merge commit, then delete the branch:

   ```bash
   git checkout main
   git pull
   git branch -d fix/short-name
   ```

## Releases

Production runs a tag, never a branch, so it's always clear which version is live.

```bash
git checkout main
git pull
git tag v1.0.1
git push origin v1.0.1
```

| Part of the version | Goes up when | Example |
|---|---|---|
| Patch | Only bugs were fixed | `v1.0.1` |
| Minor | Something was added | `v1.1.0` |
| Major | Something works differently or was removed | `v2.0.0` |

To deploy a tag, or go back to the last one, follow [docs/operations.md](docs/operations.md). **Merging never starts live trading:** that takes the go-live checklist there and a settings change.

## License

Noctis is under the [Apache License 2.0](LICENSE). Contributions are accepted under the same license.
