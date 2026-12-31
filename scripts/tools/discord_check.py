"""
discord_check.py
Discord check: posts one test message to every channel set in DISCORD_ROUTES for one environment through the real
notifications code; prints PASS / FAIL per channel

Proves the bot token, the bot's permissions and every channel ID. Run it for a new Discord environment and after a
token or channel change. Channels still None in DISCORD_ROUTES are listed as skipped. Critical test messages
@mention you (that's the point of critical).

Run from the repo root with the venv, once per Discord environment you filled in (the token comes from the dev
keyring unless --env says otherwise):
    python scripts/tools/discord_check.py --environment paper
    python scripts/tools/discord_check.py --environment dev
    python scripts/tools/discord_check.py --environment live

Exit code 0 = every set channel passed, 1 = something failed (the reason is in health.log and
routine.log, in logs/discord_check/; a 401 on every bot post means the token is wrong, or that Discord wants the bot to
connect to its gateway once), 2 = setup problem, nothing sent. Never prints the token. A failed post is saved to
scripts/reports/notifications_failed_bot.log, not logs/, so the bot never resends test messages.
"""

#Standard Library
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Local Imports
import credentials
from app import IdentityError, load_environment
from config.constants import DISCORD_ROUTES
import notifications
from notifications.routing import ASSET_KINDS, ASSETS, BOT_KINDS, ENVIRONMENTS, check_routes, resolve

OUTPUT_DIR = REPO_DIR / "scripts" / "reports"


def channels_to_check(table: dict) -> list:
    """Return (kind, asset, channel_id) for every route in one environment's table, None where not set up"""
    checks = []
    for kind in BOT_KINDS + ASSET_KINDS:
        for asset in ((None,) if kind in BOT_KINDS else ASSETS):
            checks.append((kind, asset, resolve(table, kind, asset).channel_id))
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="Post one test message to every Discord channel")
    parser.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    parser.add_argument("--env", choices=("dev", "test"), default="dev",
                        help="the Noctis environment whose secrets to use")
    args = parser.parse_args()
    environment = args.environment

    try:
        load_environment(args.env)
    except IdentityError as error:
        print(f"SETUP: the {args.env} environment didn't load ({error}); nothing sent.")
        return 2
    token = credentials.get("DISCORD_BOT_TOKEN")
    if not token:
        print(f"SETUP: DISCORD_BOT_TOKEN isn't in {credentials.where()}; nothing sent.")
        return 2
    clean, problems = check_routes(DISCORD_ROUTES)
    if problems:
        print("SETUP: DISCORD_ROUTES has bad entries (an ID must be digits in quotes); nothing sent:")
        for problem in problems:
            print(f"  - {problem}")
        return 2

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    notifications.configure(environment, token, DISCORD_ROUTES, process="bot", log_dir=OUTPUT_DIR)

    failed, seen = 0, set()
    print(f"Discord check, {environment}, {stamp}")
    for kind, asset, channel in channels_to_check(clean.get(environment)):
        label = kind if asset is None else f"{kind}/{asset}"
        if channel is None:
            print(f"  SKIP  {label:24} no channel ID yet")
            continue
        if channel in seen:
            print(f"  SKIP  {label:24} same channel as one above ({channel})")
            continue
        seen.add(channel)
        sent = notifications.send(kind, f"Discord check ({stamp}): {label} lands here.", asset=asset)
        failed += not sent
        print(f"  {'PASS' if sent else 'FAIL'}  {label:24} channel {channel}")

    print("ALL PASSED" if not failed else f"{failed} FAILED: see the logs in logs/discord_check/ for why")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
