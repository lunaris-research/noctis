# Running Claude Code as Its Own Windows User

A step-by-step guide to running Claude Code under a separate, standard Windows user, so Windows itself keeps it away from the owner's secrets: the settings files with keys and passwords, the owner's Windows Credential Manager, and every real database except through the reader role. The deny rules in `.claude/settings.json` match only the text of a command, so a command that never names a blocked file can get past them; a file Windows refuses to open can't be read by any command.

This is a setup guide, not a module guide: it follows the order you type in, not the eight sections of `docs/guide_style.md`. Values in `<angle brackets>` are yours to choose; keep them out of the repo. `<repo>` is the folder the repo is cloned to, `<computer>` is the computer's name (`hostname` prints it).

**Words used here**

- **Standard user:** a Windows account that isn't in the Administrators group. It can't change system settings, install for everyone, or read other users' folders.
- **ACL (access control list):** the list on each file and folder of who may read, change or delete it. `icacls` shows and changes it.
- **Deny entry:** an ACL line that refuses one user, even when a folder above allows them. Windows checks deny entries first.
- **Credential Manager:** Windows's store of saved passwords, one per user. The bot's `keyring` store lives in it.
- **Windows login (SQL Server):** a SQL Server login tied to a Windows user, used by `Trusted_Connection=yes`.

**What you need before you start**

- An administrator PowerShell on the desktop (right-click PowerShell → Run as administrator).
- SQL Server Management Studio or the VS Code SQL extension, connected to `localhost\SQLEXPRESS` as yourself.
- About an hour.

**Files**

| File | Job |
|---|---|
| `.claude/hooks/check_secret_wall.py` | At every Claude Code start, warns when a secret file can be opened |
| `.claude/settings.json` | Registers that hook; its deny rules stay as a second layer |
| `tests/unit/test_hooks_secret_wall.py` | Tests the hook: which files count as secret, the warning, the registration |
| `tests/integration/conftest.py` | Builds `noctis_test` with the Windows login of whoever runs the tests |
| `.claude/tools/read_db.py` | The only way to read real data: runs as the reader role with the password from Credential Manager |

---

## 1. The big picture

```
 Your Windows user (admin)                         Claude Windows user (standard)
 ├─ runs the bot, the fill stream, scripts         ├─ runs Claude Code (VS Code started as this user)
 ├─ reads .env, .env.dev, scripts/jobs.py          ├─ changes <repo>, not its secrets, venv or .git
 ├─ Credential Manager: every bot secret           ├─ Credential Manager: the reader password only
 ├─ SQL Server: admin                              ├─ SQL Server: may create a database, nothing else
 └─ reviews and commits                            └─ no GitHub credentials
```

The two users share the repo folder and one Python. Everything else is separate.

**Windows is the wall; the deny rules are a second layer.** The hook doesn't protect anything: it tells you when the wall is down.

| Step | What | About |
|---|---|---|
| 2 | Create the user | 5 min |
| 3 | Python for all users, rebuild the venv | 15 min |
| 4 | Repo folder permissions | 10 min |
| 5 | SQL Server login | 5 min |
| 6 | Reader password | 5 min |
| 7 | Claude Code for the new user | 15 min |
| 8 | Check the wall | 5 min |

---

## 2. Create the user

In the administrator PowerShell:

```powershell
$password = Read-Host -AsSecureString "Password for the Claude user"
New-LocalUser -Name "<claude-user>" -Password $password -PasswordNeverExpires -Description "Runs Claude Code"
Add-LocalGroupMember -Group "Users" -Member "<claude-user>"
```

**Never add it to Administrators.** An administrator can take ownership of any file, so the wall would be gone. Keep the password in your password manager; nothing else needs it.

Windows 11 Home has no Local Users screen, so these commands are the way in. `Get-LocalGroupMember Administrators` should not list the new user.

---

## 3. Python for all users

The venv's Python must be one both users can run. A Python installed for one user lives in that user's profile, which the other user can't open.

1. From python.org, download the 64-bit Windows installer for the Python version `venv/pyvenv.cfg` shows.
2. Run it, pick **Customize installation**, and on the advanced page tick **Install Python for all users** and **Add Python to environment variables**. It installs under `C:\Program Files\`.
3. Rebuild the venv in `<repo>`, as yourself, with the bot stopped:

```powershell
Remove-Item -Recurse -Force venv
& "C:\Program Files\Python<version>\python.exe" -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\pre-commit.exe install
.\venv\Scripts\python.exe -m pytest tests/unit -q
```

**A rebuilt venv isn't locked:** run the venv's `icacls` line from section 4 after every rebuild.

Git must also be installed for all users (Git for Windows does this by default: `C:\Program Files\Git`).

---

## 4. Repo folder permissions

Give the new user change rights on the repo, then refuse it every secret file and lock the venv and `.git`. In the administrator PowerShell:

```powershell
cd <repo>
icacls . /grant "<claude-user>:(OI)(CI)M"
icacls .env /deny "<claude-user>:(F)"
icacls .env.dev /deny "<claude-user>:(F)"
icacls scripts\jobs.py /deny "<claude-user>:(F)"
takeown /f scripts\tools\discord_clean.py
icacls scripts\tools\discord_clean.py /deny "<claude-user>:(F)"
icacls venv /deny "<claude-user>:(OI)(CI)(WD,AD,WEA,WA,DE,DC)"
takeown /f .git /r /d y
icacls .git /deny "<claude-user>:(OI)(CI)(WD,AD,WEA,WA,DE,DC)"
```

**Why the venv is locked:** the bot, the scheduled tasks and the commit hook run its Python as you, so code planted there could read every secret you can. Git ignores the folder, so a review before a commit never shows a change in it. The new user can still run the venv's Python and the tests, but can't add, change or delete anything in it: you install packages yourself. `icacls venv /remove:d "<claude-user>"` takes the lock off.

**Why `.git` is locked:** git follows the hooks and settings in it when you run it, as you, and `git status` never shows a change there. Claude can still read everything (`git status`, `git diff`, `git log`), but can't stage, commit, fetch, or create and switch branches: you do those. **Why the whole folder:** git replaces `.git\config` with a new file when a setting changes, and a lock on that one file would go with it. New files in a locked folder get its lock. **Why `takeown` first:** the new user may own files in there, and an owner can always change a file's ACL.

`discord_clean.py` holds no secret; it's refused because it deletes Discord messages for good. **Why `takeown` first:** Claude wrote that file, and a file's owner can always change its ACL, so the deny entry only holds once the file is yours.

**It's the one refused file git tracks.** When git writes it again (a clone, a pull that changes it, switching from a branch without it), the new copy has no deny entry: run its two lines again. The hook in section 8 warns when they're missing.

**Delete its compiled copy too**, if there is one: `scripts\tools\__pycache__\discord_clean.*.pyc`. Python runs that copy without opening the refused file. The tests don't write one, and running the script doesn't either.

Do the same for every other `.env.*` file except `.env.example`, and for `.claude\settings.local.json` if it exists. Leave `.claude\reader.local.json` readable: it holds only the reader's server, database and user name, and `read_db.py` needs it (the password lives in Credential Manager).

**Why a deny entry on each file:** a folder's ACL can't match file names, and the new user needs to change everything else in the repo. **Why `(F)` and not `(R)`:** it also stops the user from rewriting or replacing the file.

**A new or rewritten secret file has no deny entry.** An editor that saves by writing a new file and renaming it, or a fresh `.env.test`, gets the folder's permissions. The hook in section 8 warns about it at the next Claude Code start; run the `icacls ... /deny` line for that file again.

The new user's git refuses a repo owned by someone else until told it's safe. As the new user (section 7 opens a terminal as it):

```powershell
git config --global --add safe.directory <repo-with-forward-slashes>
```

---

## 5. SQL Server login

The integration tests log in as whoever runs them (`Trusted_Connection=yes`) and rebuild `noctis_test`. Your own login is the server's admin, so tests run by you could read any database. The new user gets only the right to create a database; it then owns `noctis_test` and nothing else.

As yourself, in SSMS on `localhost\SQLEXPRESS`:

```sql
USE master;
CREATE LOGIN [<computer>\<claude-user>] FROM WINDOWS;
GRANT CREATE ANY DATABASE TO [<computer>\<claude-user>];
IF DB_ID('noctis_test') IS NOT NULL
BEGIN
    ALTER DATABASE noctis_test SET SINGLE_USER WITH ROLLBACK IMMEDIATE;
    DROP DATABASE noctis_test;
END
```

The new user's first integration run creates `noctis_test` and owns it, so it can drop and rebuild it every run.

**Not `dbcreator`:** that role can also drop or restore any database, `noctis_dev` included.

If you run the integration tests yourself, `noctis_test` becomes yours again and the new user's next run fails to drop it. Hand it back:

```sql
ALTER AUTHORIZATION ON DATABASE::noctis_test TO [<computer>\<claude-user>];
```

---

## 6. Reader password

`read_db.py` reads the reader role's password from the Credential Manager of the user running it. Save it in the new user's, from a real terminal running as that user:

```powershell
runas /user:<claude-user> powershell
```

In the new window:

```powershell
cd <repo>
.\venv\Scripts\python.exe scripts/tools/set_secrets.py --reader dev
```

This is the only secret the new user holds. Claude can read it, which is fine: the reader role's permissions are the limit, not the password. Don't save any other secret as this user, and don't sign in to GitHub as it: the repo is public, and you push and open pull requests.

---

## 7. Claude Code for the new user

1. Sign in to Windows as the new user once (Start → your name → switch user). This creates its profile.
2. Install VS Code (the user installer is fine) and the Claude Code extension, and sign in to Claude.
3. Run the `git config` line from section 4.
4. Sign out and back in as yourself.
5. Copy Claude's memory for this project into the new profile, in the administrator PowerShell:

```powershell
Copy-Item -Recurse "C:\Users\<you>\.claude\projects\<project-folder>\memory" "C:\Users\<claude-user>\.claude\projects\<project-folder>\"
```

`<project-folder>` is the folder name under your own `.claude\projects\` for this repo. Copy your user-level `.claude\settings.json` the same way if you have one.

To work with Claude, start VS Code as the new user from your own desktop:

```powershell
runas /user:<claude-user> "\"C:\Users\<claude-user>\AppData\Local\Programs\Microsoft VS Code\Code.exe\" <repo>"
```

The repo path goes on the command line because the new user can't list your profile folder, so File → Open Folder can't click its way there (typing the full path in that dialog works too). A desktop shortcut with that command saves typing. Don't add `/savecred`: it stores the new user's password in your Credential Manager. Keep your own VS Code for reviewing and committing.

---

## 8. Check the wall

1. **The hook:** start Claude Code as the new user. No "Secret wall down" message should appear. Started as yourself, it appears and names the files: that's expected.
2. **Credential Manager:** in the `runas` terminal, `cmdkey /list` shows the reader entry and nothing of yours.
3. **SQL Server:** in the `runas` terminal, list the databases the new user can open:

```powershell
sqlcmd -S localhost\SQLEXPRESS -E -C -Q "SELECT name FROM sys.databases WHERE HAS_DBACCESS(name) = 1"
```

   `noctis_dev` must not be in the list (`master`, `tempdb`, `msdb` and `noctis_test` are fine). `-C` trusts the server's self-signed certificate, which ODBC Driver 18 otherwise refuses. If `noctis_test` is missing after the new user has run the integration tests, you probably ran them last: hand it back with the `ALTER AUTHORIZATION` line in section 5.

4. **Tests:** ask Claude to run `pytest tests/unit` and `pytest tests/integration`. The integration tests pass, and `noctis_test` is rebuilt by the new user. Two unit tests fail with `PermissionError` when the private jobs file exists: `test_no_plan_references` and `test_scripts_read_the_logs_from_the_log_folder` read every script, and Windows refuses them that one. That's the wall working. Both must pass when you run them as yourself, and any other failure is real. The tests in `test_channel_cleanup.py` that load `discord_clean.py` are skipped for the new user, and `test_scripts.py` leaves that script out: they run in full as yourself and in CI.
5. **Your own profile:** in the `runas` terminal, `dir C:\Users\<you>` says access denied.
6. **The venv and `.git`:** in the `runas` terminal, in `<repo>`, `New-Item venv\lock_test.txt` and `New-Item .git\lock_test.txt` both say access denied. If one creates the file, delete it and run that folder's lines from section 4.

---

## 9. Known limits

- **The repo's code is shared.** Claude can change code that you later run as yourself (the bot, the scripts, the tests). For files git tracks, and for untracked files `git status` lists, your review is the wall, as long as you review before you run them, not only before you commit.
- **Your review doesn't cover files git ignores.** Claude can leave compiled Python files (`__pycache__`, `*.pyc`) beside the code, and those can run as you without `git status` showing them. Only a separate copy of the repo, one Claude can't write to, closes this.
- **The hook doesn't check the locks on the venv and `.git`.** After a rebuilt venv or a fresh clone nothing warns that they're missing: check them as in section 8.
- **The hook checks only the repo's secret files.** It finds `.env`, `.env.*` (except `.env.example`), `.claude/settings.local.json`, `scripts/jobs.py` and `scripts/tools/discord_clean.py`; a secret kept under another name needs its own deny entry and a line in `SECRET_PATTERNS`.
- **Claude can edit `.claude/settings.json` and the hook.** They catch mistakes; the wall is the ACLs and the separate Credential Manager, which the new user can't change.
- **Claude can still read the committed text of `discord_clean.py`.** It's in git's history and the repo is public. The deny entry stops Claude from opening, running or changing the file; without your Discord token, a copy couldn't delete anything.
- **Integration tests run as one user at a time.** Whoever ran them last owns `noctis_test` (section 5).
- **The Linux laptop needs the same setup:** a second Linux user, the repo group-writable, and `chmod 600` on the secret files.
