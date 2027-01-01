"""
test_channel_cleanup.py
Unit tests for the script that empties an environment's Discord channels, against a fake Discord: what it counts and
deletes, what stops it, and how a failure shows
"""

#Standard Library
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

#Third Party Libraries
import pytest
import requests

#Local Imports
from config.constants import DISCORD_CLEAN_MAX_WAIT_SECONDS, MAX_RETRIES

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
ROUTES = {"dev": {"critical": "11", "*": "22"}, "paper": {"critical": "33"}, "live": {"critical": "44"}}
TOKEN = "made-up-token"

@pytest.fixture
def script(monkeypatch):
    """Import the cleanup script with made-up routes, token and environment"""
    monkeypatch.syspath_prepend(str(ROOT / "scripts" / "tools"))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    try:
        module = importlib.import_module("discord_clean")
    except PermissionError:
        pytest.skip("Windows refuses this user the cleanup script; the owner and CI run these tests")
    monkeypatch.setattr(module, "DISCORD_ROUTES", ROUTES)
    monkeypatch.setattr(module, "load_environment", lambda name: None)
    monkeypatch.setattr(module, "credentials", SimpleNamespace(get=lambda name: TOKEN, where=lambda: "a fake store"))
    return module

def message_id(age: timedelta, number: int = 0) -> int:
    """Return the ID Discord gives a message posted that long before NOW"""
    return (int((NOW - age).timestamp() * 1000) - 1420070400000 << 22) + number

def recent(count: int) -> list:
    """Return the IDs of messages posted an hour before NOW"""
    return [message_id(timedelta(hours=1), number) for number in range(count)]

def answer(status: int = 200, body=None):
    """Return one Discord answer"""
    return SimpleNamespace(status_code=status, ok=status < 400, json=lambda: body)

class FakeDiscord:
    """Channels of message IDs behind Discord's rules; planned answers for (method, end of path) come first"""

    def __init__(self, channels):
        self.channels = {channel: set(ids) for channel, ids in channels.items()}
        self.last = {channel: max(ids, default=None) for channel, ids in channels.items()}
        self.planned = {}
        self.calls = []

    def plan(self, method, end, *answers):
        self.planned[(method, end)] = list(answers)

    def __call__(self, method, url, *, headers, timeout, params=None, json=None):
        path = url.split("/channels/")[1]
        self.calls.append((method, path))
        for (planned_method, end), answers in self.planned.items():
            if method == planned_method and path.endswith(end) and answers:
                planned = answers.pop(0)
                if isinstance(planned, Exception):
                    raise planned
                return planned
        channel, *rest = path.split("/")
        held = self.channels[channel]
        if not rest:
            return answer(body={"last_message_id": self.last[channel] and str(self.last[channel])})
        if rest[1:] == ["bulk-delete"]:
            return self.bulk_delete(held, [int(one) for one in json["messages"]])
        if len(rest) == 1:
            page = sorted((one for one in held if one < int(params["before"])), reverse=True)[:params["limit"]]
            return answer(body=[{"id": str(one)} for one in page])
        if int(rest[1]) not in held:
            return answer(404)
        if method == "DELETE":
            held.discard(int(rest[1]))
            return answer(204)
        return answer()

    def bulk_delete(self, held, ids):
        if not 2 <= len(ids) <= 100 or len(set(ids)) < len(ids) or min(ids) < message_id(timedelta(days=14)):
            return answer(400)
        held.difference_update(ids)
        return answer(204)

    def deletes(self):
        return [call for call in self.calls if call[0] == "DELETE" or call[1].endswith("bulk-delete")]

def run(script, discord, *options, typed="dev", sleep=lambda seconds: None):
    """Run the script on the dev channels, typing the given name when it asks"""
    return script.main(["--environment", "dev", *options], request=discord, ask=lambda prompt: typed, sleep=sleep,
                       clock=lambda: NOW)

def test_counts_and_deletes_nothing_by_default(script, capsys):
    """Count every message past the first page and delete none without --delete"""
    discord = FakeDiscord({"11": recent(250), "22": recent(3)})

    code = run(script, discord)

    assert code == 0
    assert discord.deletes() == []
    assert "253 messages" in capsys.readouterr().out

def test_delete_empties_every_channel(script):
    """Delete new messages in batches and those over 14 days old one at a time"""
    old = [message_id(timedelta(days=20), number) for number in range(3)]
    discord = FakeDiscord({"11": recent(201) + old, "22": recent(1)})

    code = run(script, discord, "--delete")

    assert code == 0
    assert discord.channels == {"11": set(), "22": set()}
    assert len([call for call in discord.deletes() if call[0] == "POST"]) == 2

def test_a_message_close_to_14_days_is_deleted_alone(script):
    """Keep a message about to turn 14 days old out of a batch, since it would fail the whole batch"""
    close = [message_id(timedelta(days=13, hours=23, minutes=30), number) for number in range(2)]
    discord = FakeDiscord({"11": close, "22": []})

    run(script, discord, "--delete")

    assert [call[0] for call in discord.deletes()] == ["DELETE", "DELETE"]

def test_a_message_posted_after_the_start_stays(script):
    """Leave a message that arrived once the run had started"""
    arrived = message_id(timedelta(seconds=-5))
    discord = FakeDiscord({"11": recent(2) + [arrived], "22": []})

    run(script, discord, "--delete")

    assert discord.channels["11"] == {arrived}

@pytest.mark.parametrize("typed", ["", "paper", "DEV", "yes"])
def test_a_wrong_name_deletes_nothing(script, typed):
    """Exit 2 with nothing deleted unless the environment's exact name is typed"""
    discord = FakeDiscord({"11": recent(2), "22": []})

    code = run(script, discord, "--delete", typed=typed)

    assert code == 2
    assert discord.deletes() == []

def test_only_the_chosen_environment_is_touched(script):
    """Ask Discord only about the chosen environment's channels"""
    discord = FakeDiscord({"11": recent(2), "22": recent(2)})

    run(script, discord, "--delete")

    assert {path.split("/")[0] for _, path in discord.calls} == {"11", "22"}

def test_missing_read_permission_fails_instead_of_counting_zero(script, capsys):
    """Fail a channel whose history the bot can't read, and still count the others"""
    ids = recent(2)
    discord = FakeDiscord({"11": ids, "22": recent(3)})
    discord.plan("GET", f"11/messages/{max(ids)}", answer(403))

    code = run(script, discord)

    printed = capsys.readouterr().out
    assert code == 1
    assert "Read Message History" in printed
    assert "3 messages" in printed

def test_a_deleted_last_message_is_not_a_failure(script):
    """Accept an emptied channel whose last message ID no longer exists, so a second run passes"""
    discord = FakeDiscord({"11": recent(2), "22": []})
    run(script, discord, "--delete")

    code = run(script, discord, "--delete")

    assert code == 0

def test_missing_manage_permission_stops_that_channel_only(script, capsys):
    """Stop a channel at its first refused delete, say which permission is missing and empty the others"""
    discord = FakeDiscord({"11": recent(300), "22": recent(2)})
    discord.plan("POST", "11/messages/bulk-delete", answer(403, {"code": 50013}))

    code = run(script, discord, "--delete")

    assert code == 1
    assert len([call for call in discord.deletes() if call[1].startswith("11/")]) == 1
    assert discord.channels["22"] == set()
    assert "Manage Messages" in capsys.readouterr().out

def test_one_refused_message_does_not_stop_the_rest(script, capsys):
    """Delete a refused batch one at a time, leave only the refused message and exit 1"""
    ids = recent(3)
    discord = FakeDiscord({"11": ids, "22": []})
    discord.plan("POST", "11/messages/bulk-delete", answer(400))
    discord.plan("DELETE", f"/{ids[1]}", answer(403, {"code": 50021}))

    code = run(script, discord, "--delete")

    assert code == 1
    assert discord.channels["11"] == {ids[1]}
    assert "2 deleted, 1 left" in capsys.readouterr().out

def test_a_message_already_gone_counts_as_deleted(script):
    """Take a 404 on a delete as done"""
    discord = FakeDiscord({"11": recent(1), "22": []})
    discord.plan("DELETE", "", answer(404))

    assert run(script, discord, "--delete") == 0

def test_waits_out_a_rate_limit(script):
    """Wait as long as Discord asks, then go on"""
    waits = []
    discord = FakeDiscord({"11": recent(2), "22": []})
    discord.plan("POST", "bulk-delete", answer(429, {"retry_after": 7.5}))

    code = run(script, discord, "--delete", sleep=waits.append)

    assert code == 0
    assert waits == [7.5]
    assert discord.channels["11"] == set()

@pytest.mark.parametrize("answers", [
    [requests.ConnectionError(f"failed with {TOKEN}")],
    [answer(401)],
    [answer(503)],
    [answer(429, {"retry_after": DISCORD_CLEAN_MAX_WAIT_SECONDS + 1})],
    [answer(429, None)],
    [answer(429, {"retry_after": 1})] * (MAX_RETRIES + 1),
])
def test_an_outage_stops_the_run_and_says_what_is_left(script, capsys, answers):
    """Stop at the first outage, report what was deleted and left, exit 1 and never print the token"""
    discord = FakeDiscord({"11": recent(101), "22": recent(2)})
    discord.plan("DELETE", "", *answers)

    code = run(script, discord, "--delete")

    printed = capsys.readouterr().out
    assert code == 1
    assert "100 deleted, 1 left" in printed
    assert "0 deleted, 2 left" in printed
    assert discord.channels["22"] == set(recent(2))
    assert TOKEN not in printed

def test_an_outage_while_counting_deletes_nothing(script):
    """Exit 1 without deleting when Discord goes down before every channel is counted"""
    discord = FakeDiscord({"11": recent(2), "22": recent(2)})
    discord.plan("GET", "22", answer(503))

    code = run(script, discord, "--delete")

    assert code == 1
    assert discord.deletes() == []

@pytest.mark.parametrize("body", [None, {"id": "1"}, [{"no_id": 1}], [{"id": "abc"}], ["text"]])
def test_an_unreadable_page_fails_only_its_channel(script, body):
    """Fail a channel whose messages can't be read and still empty the other"""
    discord = FakeDiscord({"11": recent(2), "22": recent(2)})
    discord.plan("GET", "11/messages", answer(body=body))

    code = run(script, discord, "--delete")

    assert code == 1
    assert discord.channels["22"] == set()

@pytest.mark.parametrize("routes, token", [
    (ROUTES, None),
    ({"dev": {"critical": 11}}, TOKEN),
    ({"dev": {"critical": None}}, TOKEN),
    ({"paper": {"critical": "33"}}, TOKEN),
])
def test_a_setup_problem_exits_2_before_asking_discord(script, monkeypatch, routes, token):
    """Exit 2 with no call when the token is missing, a route is bad or no channel is set"""
    monkeypatch.setattr(script, "DISCORD_ROUTES", routes)
    monkeypatch.setattr(script.credentials, "get", lambda name: token)
    discord = FakeDiscord({})

    assert run(script, discord, "--delete") == 2
    assert discord.calls == []

def test_claude_is_locked_out_of_the_script():
    """Deny Claude reading, editing and naming the script in a command"""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    expected = {"Read(./scripts/tools/discord_clean.py)", "Edit(./scripts/tools/discord_clean.py)",
                "Bash(*discord_clean*)", "PowerShell(*discord_clean*)"}
    assert expected <= set(settings["permissions"]["deny"])
