"""
discord_clean.py
Discord cleanup: counts every message in one environment's channels and, with --delete, deletes them all, so the
server starts clean before a deploy

Deleting can't be undone. Without --delete it only counts. With it, it counts, then asks for the environment's name.
Everything posted before the run started goes, whoever posted it, pinned or not; what arrives during the run stays.

The bot's role needs Read Message History and Manage Messages for the run only: take them off afterwards. The owner
runs it; it can't be scheduled. Run from the repo root with the venv (the token comes from the dev keyring):
    python scripts/tools/discord_clean.py --environment paper
    python scripts/tools/discord_clean.py --environment paper --delete

Messages under 14 days old go 100 at a time, older ones one by one (Discord's rule), which is much slower. After an
outage, run it again: it carries on with what's left.

Exit code 0 = counted, or everything deleted, 1 = something failed or was left, 2 = setup problem or the wrong name
typed, nothing deleted. Never prints the token.
"""

#Standard Library
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time

#Third Party Libraries
import requests

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Local Imports
import credentials
from app import IdentityError, load_environment
from config.constants import (DISCORD_API_BASE, DISCORD_CLEAN_MAX_WAIT_SECONDS, DISCORD_ROUTES,
                              DISCORD_TIMEOUT_SECONDS, MAX_RETRIES)
from errors import UNREADABLE_ERRORS
from notifications.connection import CHANNEL_REFUSALS, _channels
from notifications.discord import _retry_after
from notifications.routing import ENVIRONMENTS, check_routes

DISCORD_EPOCH_MS = 1420070400000
BATCH = 100
BATCH_MAX_AGE = timedelta(days=14) - timedelta(hours=1)
"""Discord refuses a whole batch when one message is over 14 days old; the hour covers clock differences"""
SYSTEM_MESSAGE = 50021
"""Discord's error code for a message nobody can delete; any other 403 means the bot lacks a permission"""


class DiscordDown(Exception):
    """Discord can't be used now (network error, bad token, 5xx or too long a rate limit): the run stops"""


class Refused(Exception):
    """Discord refused one request; the run goes on"""

    def __init__(self, status: int, code: int | None):
        super().__init__(f"refused ({status})")
        self.status = status
        self.no_permission = status == 403 and code != SYSTEM_MESSAGE


@dataclass
class Channel:
    """One channel's messages still to delete, newest first, and how it went"""
    id: str
    label: str
    left: list = field(default_factory=list)
    deleted: int = 0
    kept: int = 0
    problem: str | None = None


def first_id_at(moment: datetime) -> int:
    """Return the lowest message ID Discord could give at that moment"""
    return (int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22


def error_code(response) -> int | None:
    """Return Discord's own error code from a refusal, or None when it can't be read"""
    try:
        return response.json()["code"]
    except UNREADABLE_ERRORS:
        return None


class Discord:
    """Sends requests with the bot token, waiting out rate limits"""

    def __init__(self, token: str, request, sleep):
        self.token = token
        self.request = request
        self.sleep = sleep

    def call(self, method: str, path: str, **options):
        """Return Discord's answer to one request; raise Refused or DiscordDown"""
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = self.request(method, f"{DISCORD_API_BASE}/channels/{path}",
                                        headers={"Authorization": f"Bot {self.token}"},
                                        timeout=DISCORD_TIMEOUT_SECONDS, **options)
            except requests.RequestException as error:
                raise DiscordDown(f"Discord didn't answer ({type(error).__name__})") from None
            if response.ok:
                return response
            if response.status_code == 401:
                raise DiscordDown("the bot token was refused (401)")
            if response.status_code >= 500:
                raise DiscordDown(f"Discord is down ({response.status_code})")
            if response.status_code != 429:
                raise Refused(response.status_code, error_code(response))
            wait = _retry_after(response)
            if wait is None or wait > DISCORD_CLEAN_MAX_WAIT_SECONDS:
                raise DiscordDown(f"Discord's rate limit asks for too long a wait ({wait} seconds)")
            if attempt < MAX_RETRIES:
                self.sleep(wait)
        raise DiscordDown(f"still rate limited after {MAX_RETRIES} waits")


def check_history(discord: Discord, channel: Channel) -> None:
    """Set the channel's problem when the bot can't read its history, which Discord otherwise shows as no messages"""
    last = discord.call("GET", channel.id).json()["last_message_id"]
    if last is None:
        return
    try:
        discord.call("GET", f"{channel.id}/messages/{last}")
    except Refused as error:
        if error.status == 403:
            channel.problem = "the bot's role needs Read Message History"
        elif error.status != 404:
            raise


def find_messages(discord: Discord, channel: Channel, before: int) -> None:
    """Fill channel.left with every message posted before that ID, or set its problem"""
    try:
        check_history(discord, channel)
        found = []
        while channel.problem is None:
            page = discord.call("GET", f"{channel.id}/messages", params={"before": str(before), "limit": BATCH}).json()
            if not isinstance(page, list):
                raise TypeError("not a list of messages")
            ids = sorted((int(message["id"]) for message in page), reverse=True)
            if not ids:
                channel.left = found
                return
            if ids[0] >= before:
                raise ValueError("messages out of order")
            found += ids
            before = ids[-1]
    except Refused as error:
        meaning = CHANNEL_REFUSALS.get(error.status)
        channel.problem = f"{error}{': ' + meaning if meaning else ''}"
    except UNREADABLE_ERRORS as error:
        channel.problem = f"its messages couldn't be read ({type(error).__name__})"


def delete_one(discord: Discord, channel: Channel, message: int) -> None:
    """Delete one message; one already gone counts as deleted, one Discord won't delete is kept"""
    try:
        discord.call("DELETE", f"{channel.id}/messages/{message}")
    except Refused as error:
        if error.no_permission:
            raise
        if error.status != 404:
            channel.kept += 1
            channel.left.remove(message)
            print(f"    message {message} {error}")
            return
    channel.left.remove(message)
    channel.deleted += 1


def delete_messages(discord: Discord, channel: Channel, clock) -> None:
    """Delete the channel's messages, in batches while they're new enough; stop at a missing permission"""
    try:
        while channel.left:
            oldest = first_id_at(clock() - BATCH_MAX_AGE)
            batch = [message for message in channel.left[:BATCH] if message > oldest]
            if len(batch) > 1:
                try:
                    discord.call("POST", f"{channel.id}/messages/bulk-delete",
                                 json={"messages": [str(message) for message in batch]})
                    channel.left = channel.left[len(batch):]
                    channel.deleted += len(batch)
                    continue
                except Refused as error:
                    if error.no_permission:
                        raise
            for message in batch or channel.left[:BATCH]:
                delete_one(discord, channel, message)
            if channel.left:
                print(f"    {len(channel.left)} left")
    except Refused:
        channel.problem = "the bot's role needs Manage Messages"


def report_deleted(channels: list) -> bool:
    """Print how each channel went; return whether every one is empty"""
    all_clean = True
    for channel in channels:
        left = len(channel.left) + channel.kept
        clean = channel.problem is None and not left
        all_clean = all_clean and clean
        print(f"  {'PASS' if clean else 'FAIL'}  {channel.label}: {channel.deleted} deleted, {left} left"
              + (f" ({channel.problem})" if channel.problem else ""))
    return all_clean


def typed_name(ask, environment: str) -> str:
    """Ask for the environment's name; return what was typed, empty when nobody can type"""
    try:
        return ask(f"This can't be undone. Type {environment} to delete them: ").strip()
    except EOFError:
        return ""


def main(argv=None, *, request=requests.request, ask=input, sleep=time.sleep,
         clock=lambda: datetime.now(timezone.utc)) -> int:
    parser = argparse.ArgumentParser(description="Count, or delete, every message in one environment's channels")
    parser.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    parser.add_argument("--delete", action="store_true", help="delete them, after typing the environment's name")
    args = parser.parse_args(argv)
    started = first_id_at(clock())

    try:
        load_environment("dev")
    except IdentityError as error:
        print(f"SETUP: the dev environment didn't load ({error}); nothing deleted.")
        return 2
    token = credentials.get("DISCORD_BOT_TOKEN")
    if not token:
        print(f"SETUP: DISCORD_BOT_TOKEN isn't in {credentials.where()}; nothing deleted.")
        return 2
    clean, problems = check_routes(DISCORD_ROUTES)
    if problems:
        print("SETUP: DISCORD_ROUTES has bad entries; nothing deleted:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    routed, unset = _channels(clean.get(args.environment))
    if not routed:
        print(f"SETUP: DISCORD_ROUTES has no channels for {args.environment}; nothing deleted.")
        return 2

    discord = Discord(token, request, sleep)
    channels = [Channel(channel, ", ".join(labels)) for channel, labels in routed.items()]
    print(f"Discord cleanup, {args.environment}")
    for label in unset:
        print(f"  SKIP  {label}: no channel ID yet")
    try:
        for channel in channels:
            find_messages(discord, channel, started)
            print(f"  {'FAIL' if channel.problem else 'OK'}  {channel.label}: "
                  f"{channel.problem or f'{len(channel.left)} messages'}")
    except DiscordDown as error:
        print(f"STOPPED while counting: {error}. Nothing deleted.")
        return 1
    failed = any(channel.problem for channel in channels)
    total = sum(len(channel.left) for channel in channels)
    print(f"{total} messages in all" + (", not counting the failed channels" if failed else ""))
    if not args.delete or not total:
        return 1 if failed else 0

    if typed_name(ask, args.environment) != args.environment:
        print("The name doesn't match; nothing deleted.")
        return 2
    stopped = None
    try:
        for channel in channels:
            if channel.left:
                print(f"  deleting {len(channel.left)} from {channel.label}")
                delete_messages(discord, channel, clock)
    except DiscordDown as error:
        stopped = error
    all_clean = report_deleted(channels)
    if stopped:
        print(f"STOPPED: {stopped}. Run it again to go on.")
    print("ALL CLEAN" if all_clean else "NOT CLEAN: see the FAIL lines")
    print("When you're done, take Read Message History and Manage Messages off the bot's role.")
    return 0 if all_clean else 1


if __name__ == "__main__":
    sys.exit(main())
