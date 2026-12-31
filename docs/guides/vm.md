# Setting Up the Production VM on Azure

A step-by-step guide to building Noctis's production home on Azure: one resource group holding an Ubuntu virtual machine (the bot, the fill stream and the watchdog), an Azure SQL database (the real records) and a Key Vault (the secrets). It ends with the code installed on the VM and its unit tests passing there; section 9 turns the bot, the fill stream and the watchdog into services at the first deploy.

This is a setup guide, not a module guide: it follows the order you click and type in, not the eight sections of `docs/guide_style.md`. Values in `<angle brackets>` are yours to choose; keep them out of the repo.

**Words used here**

- **Resource group:** a folder in Azure that holds related resources. Deleting it deletes everything in it.
- **VM (virtual machine):** a computer rented from Azure, billed by the hour while it runs.
- **Managed identity:** an Azure login that belongs to the VM itself. Code on the VM can use it to open the Key Vault without a password, and nothing off the VM can use it.
- **Key Vault:** Azure's locked box for secrets. Access is given per identity, by role.
- **RBAC (role-based access control):** permissions given by assigning a role (such as "Key Vault Secrets User") to an identity.
- **NSG (network security group):** the VM's firewall: which ports are open, and to whom.
- **DTU:** Azure SQL's unit of compute for the fixed-price tiers. S0 has 10.
- **PITR (point-in-time restore):** Azure SQL's automatic backups, which can bring the database back to any minute within the retention window.
- **LTR (long-term retention):** weekly and monthly backup copies kept for months.
- **systemd:** Linux's service manager. It starts programs at boot and restarts them if they crash.

**What you need before you start**

- The Azure subscription, signed in as the admin account.
- Your laptop's PowerShell (it has `ssh` and `ssh-keygen` built in).
- SQL Server Management Studio or the VS Code SQL extension, to build the database.
- New Alpaca paper keys for the prod paper account (Alpaca dashboard → the paper account → API Keys → Regenerate).

**Files**

| File | Job |
|---|---|
| `requirements.txt` | The Python packages installed on the VM |
| `sql/migrations/*.sql`, `sql/views.sql` | Build the database, in number order |
| `src/credentials/stores.py` | `KeyVaultStore`: how prod reads its secrets |
| `scripts/tools/predeploy_check.py` | The read-only check that prod is ready |
| `docs/guides/credentials.md` | Secrets and settings files in detail |
| `deploy/systemd/` | The services: `noctis-bot`, `noctis-fill-stream`, and `noctis-watchdog` with its timer |
| `deploy/apt/` | System updates at night: the upgrade timer's time and the reboot time |
| `tests/unit/test_deploy_files.py` | Checks those files match the code (entry points, exit code 78, stop wait, update times) |

---

## 1. The big picture

```
Azure subscription
 └─ resource group
     ├─ VM (Ubuntu 24.04, B2als_v2) ── managed identity ──► Key Vault (secrets, read only)
     │    ├─ bot            ─┐
     │    ├─ fill stream     ├──► Azure SQL (S0) ◄── your laptop (Power BI, admin)
     │    └─ watchdog timer ─┘
     ├─ Key Vault
     ├─ Azure SQL server + database
     └─ alert: VM down ──► email + Azure app push
```

You build it in this order. Each step needs what the step before it made:

| Step | What | About |
|---|---|---|
| 2 | Budget | 5 min |
| 3 | Resource group | 2 min |
| 4 | VM | 15 min |
| 5 | Azure SQL | 15 min, plus the database build |
| 6 | Key Vault and the prod secrets | 15 min |
| 7 | VM-down alert | 10 min |
| 8 | The VM's software and the unit tests | 30 min |

**Expected cost: about $49 a month** (VM $27.45, disk $2.40, static IP $3.65, SQL S0 $14.70, backups, vault and alert under $2). East US, pay-as-you-go.

---

## 2. Budget (before creating anything)

1. Portal → **Cost Management + Billing** → **Budgets** → **Add**.
2. Scope: the subscription. Reset period: **Monthly**. Amount: **65**.
3. Alert conditions: **Actual** at 50%, 80% and 100%; **Forecasted** at 100%. Recipients: your admin email.

A budget only warns; it never stops anything. If an alert fires early in the month, look at **Cost analysis** grouped by resource.

---

## 3. Resource group

Portal → **Resource groups** → **Create**. Name `<rg>` (for example `noctis-prod`), region **East US**. Every resource below goes into this group and this region.

---

## 4. The VM

### 4a. An SSH key on your laptop

In PowerShell:

```
ssh-keygen -t ed25519 -f $HOME\.ssh\noctis_vm
```

Give it a passphrase. This makes `noctis_vm` (private: never leaves the laptop) and `noctis_vm.pub` (public: goes to Azure). Show the public half with `Get-Content $HOME\.ssh\noctis_vm.pub`.

### 4b. Create the VM

Portal → **Virtual machines** → **Create** → **Azure virtual machine**.

| Tab | Setting | Value |
|---|---|---|
| Basics | Resource group, region | `<rg>`, East US |
| | Name | `<vm>` |
| | Availability options | No infrastructure redundancy required |
| | Security type | Trusted launch |
| | Image | **Ubuntu Server 24.04 LTS** (x64, Gen2); Python 3.14 comes from the deadsnakes PPA (8a) |
| | Size | **Standard_B2als_v2** (2 vCPUs, 4 GiB; **See all sizes** to find it). Not B2s (being retired) or B2s_v2 (8 GiB, twice the price). If it isn't offered, Standard_B2ls_v2 is the same on Intel for about $3 more |
| | Authentication type | **SSH public key** |
| | Username | `<admin user>` (your own login with sudo; the bot gets its own user later) |
| | SSH public key source | Use existing public key: paste `noctis_vm.pub` |
| | Public inbound ports | Allow selected ports: **SSH (22)** (narrowed to your IP in 4c) |
| Disks | OS disk type | **Standard SSD (locally-redundant storage)**, default size (30 GiB) |
| | Delete with VM | checked |
| Networking | Public IP | Create new, **Standard** SKU (static) |
| | Delete public IP and NIC when VM is deleted | checked |
| Management | **System assigned managed identity** | **checked** (the Key Vault needs it) |
| | Auto-shutdown | off |
| | Patch orchestration options | **Image Default** (Ubuntu's own updates, timed outside market hours with the services) |
| Monitoring | Boot diagnostics | Enable with managed storage account |
| | Microsoft Defender for Cloud | don't enable (it costs per server) |

**Review + create** → **Create**. When it's done, open the VM and note its **public IP address**: you need it for the SQL firewall, the Key Vault firewall and SSH.

### 4c. Only your IP can reach SSH

VM → **Networking** → **Network settings** → the inbound rule for port 22 → **Source: My IP address** → Save. When your home IP changes, update this rule (and the SQL and Key Vault rules) or you'll be locked out until you do.

### 4d. First login

```
ssh -i $HOME\.ssh\noctis_vm <admin user>@<vm public IP>
```

Ubuntu images on Azure already refuse password logins. Check it: `sudo grep -ri '^PasswordAuthentication' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/` should show `no`.

**Connect with one command (optional).** `notepad $HOME\.ssh\config` (the file is named `config`, no `.txt`):

```
Host noctis-vm
    HostName <vm public IP>
    User <admin user>
    IdentityFile ~/.ssh/noctis_vm
    IdentitiesOnly yes
    ServerAliveInterval 60
```

Then `ssh noctis-vm` logs in. For a desktop icon: right-click the desktop → **New** → **Shortcut** → `C:\Windows\System32\OpenSSH\ssh.exe noctis-vm`.

**Working in the app folder.** You log in to your admin user's home. `/opt/noctis` belongs to `noctis` and your admin user can't `cd` into it; for a shell there, `sudo -u noctis bash`, then `cd /opt/noctis/app` (`exit` to come back; `noctis` has no `sudo`).

---

## 5. Azure SQL

### 5a. Create the server and database

Portal → **SQL databases** → **Create**.

| Tab | Setting | Value |
|---|---|---|
| Basics | Resource group | `<rg>` |
| | Database name | `<db>` |
| | Server | Create new: `<server>`, East US, **Use both SQL and Microsoft Entra authentication**; Entra admin = you; SQL admin login and a strong password (keep it in your password manager, never on the VM) |
| | Elastic pool | No |
| | Compute + storage | Configure database → **Standard** → **S0 (10 DTUs)**, data max size 250 GB |
| | Backup storage redundancy | **Locally-redundant** |
| Networking | Connectivity method | Public endpoint |
| | Allow Azure services and resources to access this server | **No** |
| | Add current client IP address | **Yes** (your laptop) |
| Security | Microsoft Defender for SQL | **Not now** (it costs about $15 a month) |
| Additional settings | Use existing data | None |

**Review + create** → **Create**.

### 5b. Firewall: the VM and you only

SQL server `<server>` → **Networking** → **Firewall rules** → **Add a firewall rule**: name `vm`, start and end IP = the VM's public IP. Your laptop's rule is already there from 5a. Save.

### 5c. Backups

SQL server → **Backups** → **Retention policies** → select `<db>` → **Configure policies**:

- Point-in-time restore: **35 days**.
- Long-term retention: **weekly** backups kept **12 weeks**, **monthly** backups kept **12 months**.

Trade records are never deleted from the database itself; these backups are for a database that breaks or a migration that goes wrong.

### 5d. Build the database

Connect from your laptop to `<server>.database.windows.net`, database `<db>`, as the Entra admin (SSMS: Authentication "Microsoft Entra MFA"). Then, as admin:

1. Run every file in `sql/migrations/` in number order (`001`, `002`, ... the highest), each as its own script, then `sql/views.sql`. Stop at the first error.
2. Create the users. Make each password long and random; keep the bot's for step 6.

```sql
CREATE USER noctis_bot WITH PASSWORD = '<bot password>';
ALTER ROLE bot_role ADD MEMBER noctis_bot;
CREATE USER noctis_powerbi WITH PASSWORD = '<power bi password>';
ALTER ROLE report_role ADD MEMBER noctis_powerbi;
CREATE USER claude_reader WITH PASSWORD = '<reader password>';
ALTER ROLE claude_reader_role ADD MEMBER claude_reader;
```

These are contained users: they exist only in this database, and a password is changed later with `ALTER USER`, not `ALTER LOGIN`. Migrations always run as you (the admin), never as `noctis_bot`, which can't create or change tables.

3. For the reader on the laptop: add a `"prod"` entry to `.claude/reader.local.json` (server, database, user `claude_reader`, `trust_server_cert` `no`) and store its password with `python scripts/tools/set_secrets.py --reader prod`.

---

## 6. Key Vault and the prod secrets

### 6a. Create the vault

Portal → **Key vaults** → **Create**.

| Tab | Setting | Value |
|---|---|---|
| Basics | Resource group, region | `<rg>`, East US |
| | Key vault name | `<vault>` (3 to 24 letters, digits and dashes) |
| | Pricing tier | Standard |
| | Soft-delete, days to retain | on, 90 |
| | Purge protection | off (it can't be turned off again; turn it on once prod is settled if you want it) |
| Access configuration | Permission model | **Azure role-based access control** |
| Networking | Public access | **Selected networks**: add the VM's public IP and your own IP |

**Review + create** → **Create**. Note the **Vault URI**, `https://<vault>.vault.azure.net/`.

### 6b. Who can do what

Key vault → **Access control (IAM)** → **Add role assignment**, twice:

| Role | Assign to | Why |
|---|---|---|
| **Key Vault Secrets Officer** | You (User) | to add and change secrets; the subscription owner role alone can't read or write them under RBAC |
| **Key Vault Secrets User** | Managed identity → Virtual machine → `<vm>` | read only, for the bot |

### 6c. Add the secrets

Key vault → **Secrets** → **Generate/Import**, one per secret. Key Vault allows no `_` in a name, so each name is spelled with `-`; the bot translates.

| Vault name | Value |
|---|---|
| `ALPACA-API-KEY-PAPER` | the prod paper account's new key |
| `ALPACA-SECRET-KEY-PAPER` | its new secret |
| `DB-PASSWORD` | `noctis_bot`'s password from 5d |
| `DISCORD-BOT-TOKEN` | the bot token |
| `FMP-API-KEY` | the FMP key |

- Not here: the live keys (only with the live database, later), `GITHUB_TOKEN` (the script scheduler runs on the laptop only).
- **Fresh keys:** the Alpaca keys and the database password are new, so prod never needs rotating for them. The Discord token and FMP key are shared with the laptop; when they're rotated at the end of the dev test, update them here too, then restart the services.

---

## 7. VM-down alert (from outside the VM)

The watchdog on the VM can't report the VM itself going down, so Azure watches from outside.

1. Install the **Azure** mobile app on your phone and sign in with the admin account.
2. VM → **Alerts** → **Create** → **Alert rule**.
3. Condition: signal **VM Availability Metric**, aggregation Average, operator **Less than**, threshold **1**, check every 1 minute, lookback 5 minutes.
4. Actions → **Create action group** in `<rg>`: notification type **Email/SMS message/Push/Voice**, tick **Email** (your admin address) and **Azure mobile app notification** (the same account).
5. Details: severity **0 - Critical**, name `vm-down`. Create.

Test it once in step 8f.

---

## 8. The VM's software

SSH in (4d), then run these on the VM.

### 8a. Updates and basic tools

```
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git unixodbc-dev
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt update
sudo apt install -y python3.14 python3.14-venv python3.14-dev
python3.14 --version
```

Expect Python 3.14, the version the code is developed on. Ubuntu 24.04's own `python3` is 3.12: leave it alone (the system's tools use it) and use `python3.14` for the bot. deadsnakes is a widely used community package source for newer Python versions on Ubuntu.

### 8b. Microsoft's database driver

```
curl -sSL -O https://packages.microsoft.com/config/ubuntu/$(grep VERSION_ID /etc/os-release | cut -d '"' -f 2)/packages-microsoft-prod.deb
sudo dpkg -i packages-microsoft-prod.deb
rm packages-microsoft-prod.deb
sudo apt update
sudo ACCEPT_EULA=Y apt install -y msodbcsql18
odbcinst -q -d
```

The last line should list `[ODBC Driver 18 for SQL Server]`.

### 8c. The bot's own user and folders

```
sudo adduser --system --group --home /opt/noctis --shell /usr/sbin/nologin noctis
sudo install -d -o noctis -g noctis -m 750 /var/log/noctis
```

`noctis` can't log in and has no sudo: the bot runs as it, so a bug in the bot can't change the system. Its home, `/opt/noctis`, is readable only by `noctis`, so your admin user can't `cd` into it: from here on every command runs as `noctis` (`sudo -u noctis ...`) with full paths, or through `sudo`.

### 8d. The code

```
sudo -u noctis git clone https://github.com/<org>/<repo>.git /opt/noctis/app
sudo -u noctis git -C /opt/noctis/app checkout redesign
sudo -u noctis python3.14 -m venv /opt/noctis/app/venv
sudo -u noctis /opt/noctis/app/venv/bin/python --version
sudo -u noctis /opt/noctis/app/venv/bin/pip install -r /opt/noctis/app/requirements.txt
```

### 8e. The settings file

```
sudo -u noctis nano /opt/noctis/app/.env
```

```
TRADING_MODE=paper
SECRETS_SOURCE=keyvault
KEY_VAULT_URL=https://<vault>.vault.azure.net/
DB_SERVER=<server>.database.windows.net
DB_NAME=<db>
DB_USER=noctis_bot
DB_TRUST_SERVER_CERT=no
```

```
sudo chmod 600 /opt/noctis/app/.env
```

No secrets go in this file: a secret left in it is ignored and reported. `NOCTIS_ENV=prod` and the log folder come from the services, not from here.

### 8f. Checks

1. **Unit tests, the first run on Linux:**

   ```
   sudo -u noctis sh -c 'cd /opt/noctis/app && venv/bin/python -m pytest tests/unit -q' 2>&1 | tail -40
   ```

   They need no database, no keys and no network; they run from the app folder, hence the `sh -c`. One test is skipped on Linux (it only applies to Windows). A test that fails only on Linux is a real bug to fix before deploy.

2. **The VM can read its secrets and reach everything (read-only):**

   ```
   sudo -u noctis sh -c 'cd /opt/noctis/app && venv/bin/python scripts/tools/predeploy_check.py --env prod'
   ```

   Exit code 0 means the settings, every secret in Key Vault, the database (migrations and views) and the Alpaca and Discord connections are good. It writes nothing.

3. **The alert:** VM → **Stop**. Within about 10 minutes the email and the phone push should arrive. **Start** the VM again (the public IP stays the same: it's static).

---

## 9. The services (at the first deploy)

Do this once the release is checked out and `predeploy_check.py --env prod` passes (8f). Until then nothing runs on its own.

**What each file does**

| File | What it does |
|---|---|
| `noctis-bot.service`, `noctis-fill-stream.service` | Start at boot as `noctis`, with `NOCTIS_ENV=prod` and logs in `/var/log/noctis/bot` and `/var/log/noctis/fill_stream`. A crash restarts after 30 seconds, and each crash in a row waits longer, up to 10 minutes, so a crash loop can't flood Discord; it never gives up, since the bot may hold positions. A refusal (exit 78: a bad settings file) isn't restarted, since it would only refuse again. A stop sends SIGTERM, which the process treats like Ctrl+C: it finishes the tick it's in, and systemd waits up to 10 minutes before killing it. A tick has no time limit (cancels, slow Alpaca answers, a screen, the audit), so the wait is long; a normal stop ends as soon as the tick does |
| `noctis-watchdog.service` + `.timer` | Run one heartbeat check every 5 minutes on weekdays; the watchdog's own window (`WATCHDOG_START`-`WATCHDOG_END` New York time) decides when it looks. Runs missed while the VM was off aren't caught up |
| `apt-daily-upgrade.timer.d/override.conf` | Install updates at 08:00 UTC (3 or 4 AM New York), with no random delay. An update missed while the VM was off waits for the next 08:00 instead of running at boot, which could be during the trading day |
| `52noctis-reboot` | When an update needs a reboot, reboot at 08:30 UTC only. Both times stay before the premarket job and 30 minutes or more from the nightly health rollup (02:00 New York); a unit test checks this in winter and summer time |

**Install them**

```
timedatectl
sudo cp /opt/noctis/app/deploy/systemd/noctis-bot.service /opt/noctis/app/deploy/systemd/noctis-fill-stream.service /opt/noctis/app/deploy/systemd/noctis-watchdog.service /opt/noctis/app/deploy/systemd/noctis-watchdog.timer /etc/systemd/system/
sudo install -d /etc/systemd/system/apt-daily-upgrade.timer.d
sudo cp /opt/noctis/app/deploy/apt/apt-daily-upgrade.timer.d/override.conf /etc/systemd/system/apt-daily-upgrade.timer.d/
sudo cp /opt/noctis/app/deploy/apt/52noctis-reboot /etc/apt/apt.conf.d/
sudo systemctl daemon-reload
sudo systemctl enable --now noctis-bot noctis-fill-stream noctis-watchdog.timer
```

`timedatectl` must show `Time zone: Etc/UTC` (Azure's default): the reboot time is read in the VM's own time zone.

**Check them**

1. `systemctl status noctis-bot noctis-fill-stream`: both `active (running)`. The startup message arrives in Discord.
2. `systemctl list-timers`: `noctis-watchdog.timer` within 5 minutes (on a weekday) and `apt-daily-upgrade.timer` at 08:00 UTC.
3. **A clean stop** (outside market hours): `sudo systemctl stop noctis-bot`, then `sudo tail /var/log/noctis/bot/health.log` shows `Stop requested (SIGTERM); finishing the current step first`, and the stop is saved. `sudo systemctl start noctis-bot` again.
4. **A refusal isn't restarted:** set `TRADING_MODE=wrong` in `.env`, `sudo systemctl restart noctis-bot`, and `systemctl status noctis-bot` shows `failed` with `status=78`, not restarting. Put `TRADING_MODE` back and start it.

**Later changes**

- **Stop, restart and deploy outside market hours.** If a stop does run long and `journalctl -u noctis-bot -n 20` shows `State 'stop-sigterm' timed out. Killing`, the bot was killed mid-tick: start it again right away, so its startup steps finish any close it had begun (a position's stop and target may already be cancelled).
- **New code:** `sudo -u noctis git -C /opt/noctis/app fetch --tags`, `sudo -u noctis git -C /opt/noctis/app checkout <tag>`, `sudo -u noctis /opt/noctis/app/venv/bin/pip install -r /opt/noctis/app/requirements.txt`, then `sudo systemctl restart noctis-bot noctis-fill-stream`.
- **A changed unit file:** copy it again, `sudo systemctl daemon-reload`, then restart that service.
- **Output from before logging starts** (an import error): `journalctl -u noctis-bot -n 50`.
- **Logs:** `/var/log/noctis` belongs to `noctis`, so read it with `sudo`. Each process has its own folder: `bot`, `fill_stream`, `watchdog` (`sudo tail -n 50 /var/log/noctis/bot/errors.log`).

**Known limits**

- **A failed watchdog run alerts nobody** when it fails before it can post (for example Discord or Key Vault unreachable). `systemctl list-timers` and `systemctl status noctis-watchdog` show it.
- **A bot killed from outside** (out of memory, `kill -9`) can't send its crash alert. It restarts within 30 seconds, and only its startup message ("restart: ...") shows it happened.
- **Growing restart delays need systemd 254 or later** (`RestartSteps`, `RestartMaxDelaySec`; Ubuntu 24.04 and later have it). An older systemd ignores them with a warning and restarts every 30 seconds.

---

## 10. What comes later

- **The first deploy:** a release tag checked out on the VM, `predeploy_check.py --env prod` again, then the services (section 9).
- **The old VM:** removed, with its website, ports and logins, after the first deploy.

---

## 11. When things go wrong

| Problem | What to check |
|---|---|
| `ssh` times out | Your IP changed: update the port 22 rule (4c) |
| `ssh` says "Permission denied (publickey)" | Use `-i $HOME\.ssh\noctis_vm` and the admin username from 4b |
| The database login times out from the VM | The SQL firewall rule for the VM's IP (5b) |
| The check says a secret isn't in Key Vault | Its vault name (dashes, 6c); the VM's "Key Vault Secrets User" role (6b); the vault's network list includes the VM's IP (6a); `KEY_VAULT_URL` in `.env` |
| The check says `KEY_VAULT_URL ... isn't a Key Vault address` | It must be exactly `https://<vault>.vault.azure.net/` |
| `Can't open lib 'ODBC Driver 18 for SQL Server'` | 8b didn't finish; `odbcinst -q -d` must list it |
| A service shows `failed` with `status=78` | An identity refusal: `journalctl -u noctis-bot -n 20` and `sudo tail /var/log/noctis/bot/health.log` say which setting; fix `.env`, then start it |
| A service keeps restarting | It crashes after starting, each restart a little later: `sudo tail -n 50 /var/log/noctis/bot/errors.log` (or `fill_stream/errors.log`), and the crash alerts in Discord |
| The budget alert fires early | Cost analysis by resource: often Defender or a bigger disk switched on by default |
