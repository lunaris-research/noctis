"""
set_secrets.py
Put Noctis's secrets into the keyring (Windows Credential Manager on the laptop): lists each as set or missing, then
asks for each one with a hidden prompt; Enter keeps the stored one. Never prints a value, writes nothing to disk.

Run from the repo root with the venv (the owner runs it; Claude never does):
    python scripts/tools/set_secrets.py --env dev       the bot's secrets for dev (keyring service noctis-dev)
    python scripts/tools/set_secrets.py --env test      the same for test (noctis-test)
    python scripts/tools/set_secrets.py --reader dev    claude_reader's password for read_db.py (noctis-reader, entry dev)

prod isn't offered: its secrets live in Key Vault on the VM, never on the laptop.
"""

#Standard Library
import argparse
from pathlib import Path
import sys

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Local Imports
from app import secrets_for
from credentials import READER_SERVICE, KeyringStore, service_name
from credentials.setup import run_setup

LAPTOP_ENVIRONMENTS = ("dev", "test")

def main() -> int:
    parser = argparse.ArgumentParser(description="Put Noctis's secrets into the keyring")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--env", choices=LAPTOP_ENVIRONMENTS, help="the bot's secrets for one environment")
    which.add_argument("--reader", metavar="ENTRY", help="claude_reader's password for one reader.local.json entry")
    args = parser.parse_args()
    if args.env:
        return run_setup(KeyringStore(service_name(args.env)), secrets_for(args.env, "paper"))
    return run_setup(KeyringStore(READER_SERVICE), [args.reader])

if __name__ == "__main__":
    sys.exit(main())
