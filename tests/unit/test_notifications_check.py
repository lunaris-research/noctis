"""
test_notifications_check.py
Unit tests for notifications.check_connection: the read-only Discord check, with a fake Discord
"""

#Third Party Libraries
import pytest
import requests

#Local Imports
from notifications import check_connection

TOKEN = "made-up-token"
CRITICAL = "111111111111111111"
HEALTH = "222222222222222222"
TRADES = "333333333333333333"

class FakeResponse:
    """Just enough of a requests.Response: a status"""
    def __init__(self, status_code):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

class FakeDiscord:
    """Answer each URL with its queued status (200 when not set), or raise it, and record every call"""
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        answer = self.answers.get(url.rsplit("/", 1)[-1], 200)
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(answer)

def routes(**table):
    """Return DISCORD_ROUTES with one dev table: critical and health set, everything else unset unless given"""
    return {"dev": {"critical": CRITICAL, "health": HEALTH, "audit": None, "routine": None, **table}}

def check(discord, token=TOKEN, table=None):
    """Run the check for dev against the fake Discord"""
    return check_connection("dev", token, routes() if table is None else table, http_get=discord)

def lines(results, status):
    """Return the texts of the results with one status"""
    return [text for found, text in results if found == status]

def test_accepted_token_and_channels_are_ok():
    """Pass the token and every set channel when Discord answers 200"""
    discord = FakeDiscord()

    results = check(discord)

    assert lines(results, "PROBLEM") == [] and lines(results, "MISSING") == []
    assert results[0] == ("OK", "Discord token (dev): accepted")
    assert any(CRITICAL in text and "critical" in text for text in lines(results, "OK"))
    assert any(HEALTH in text and "health" in text for text in lines(results, "OK"))

def test_every_request_carries_the_bot_token_and_timeout():
    """Ask Discord for the bot, then each set channel, with the bot token and the Discord timeout on every request"""
    discord = FakeDiscord()

    check(discord)

    assert discord.calls[0]["url"].endswith("/users/@me")
    assert {call["url"].rsplit("/", 1)[-1] for call in discord.calls[1:]} == {CRITICAL, HEALTH}
    assert all(call["headers"] == {"Authorization": f"Bot {TOKEN}"} and call["timeout"] for call in discord.calls)

@pytest.mark.parametrize("status", [401, 403])
def test_refused_token_is_a_problem_and_skips_the_channels(status):
    """Report a refused token and leave the channels unchecked: they'd only repeat the refusal"""
    discord = FakeDiscord({"@me": status})

    results = check(discord)

    assert any(f"refused ({status})" in text for text in lines(results, "PROBLEM"))
    assert len(discord.calls) == 1
    assert any("channels not checked" in text for text in lines(results, "MISSING"))

@pytest.mark.parametrize("answer", [429, 503, requests.Timeout("read timed out")])
def test_discord_not_answering_is_not_checked(answer):
    """Mark the token not checked, not refused, on a rate limit, a server error or a timeout"""
    discord = FakeDiscord({"@me": answer})

    results = check(discord)

    assert lines(results, "PROBLEM") == []
    assert any("didn't answer" in text for text in lines(results, "MISSING"))
    assert len(discord.calls) == 1

@pytest.mark.parametrize("status, meaning", [(404, "wrong channel ID"), (403, "the bot can't see it"),
                                             (401, "the token was refused")])
def test_refused_channel_is_a_problem_and_the_others_are_still_checked(status, meaning):
    """Report a channel Discord refuses with why, and still check the channels after it"""
    discord = FakeDiscord({CRITICAL: status})

    results = check(discord)

    assert any(CRITICAL in text and meaning in text for text in lines(results, "PROBLEM"))
    assert any(HEALTH in text for text in lines(results, "OK"))

@pytest.mark.parametrize("answer", [429, 500, requests.ConnectionError("reset")])
def test_channel_not_answering_is_not_checked(answer):
    """Mark one channel not checked when Discord doesn't answer for it, and still check the rest"""
    discord = FakeDiscord({HEALTH: answer})

    results = check(discord)

    assert lines(results, "PROBLEM") == []
    assert any(HEALTH in text for text in lines(results, "MISSING"))
    assert any(CRITICAL in text for text in lines(results, "OK"))

def test_shared_channel_is_checked_once_naming_every_route():
    """Ask Discord once for a channel several routes share, and name them all on its line"""
    discord = FakeDiscord()

    results = check(discord, table=routes(health=CRITICAL, audit=CRITICAL))

    assert [call["url"].rsplit("/", 1)[-1] for call in discord.calls].count(CRITICAL) == 1
    assert any("critical, audit, health" in text for text in lines(results, "OK"))

def test_unset_channel_is_skipped():
    """Skip a route whose channel isn't set up yet"""
    discord = FakeDiscord()

    results = check(discord, table=routes(trades={"day": TRADES}))

    assert any(text.startswith("Discord routine") for text in lines(results, "SKIP"))
    assert any(text.startswith("Discord trades/swing") for text in lines(results, "SKIP"))
    assert any(TRADES in text and "trades/day" in text for text in lines(results, "OK"))

def test_unset_critical_channel_is_a_problem():
    """Report a missing critical channel: critical alerts would only be saved, never sent"""
    discord = FakeDiscord()

    results = check(discord, table=routes(critical=None))

    assert any(text.startswith("Discord critical") and "never sent" in text for text in lines(results, "PROBLEM"))

def test_environment_with_no_routes_is_a_problem():
    """Report an environment DISCORD_ROUTES doesn't list"""
    discord = FakeDiscord()

    results = check_connection("paper", TOKEN, routes(), http_get=discord)

    assert any("paper" in text for text in lines(results, "PROBLEM"))

def test_bad_route_entry_is_a_problem():
    """Report a route entry that isn't a channel ID, as startup would"""
    discord = FakeDiscord()

    results = check(discord, table=routes(health=12345))

    assert any("Discord routing" in text and "health" in text for text in lines(results, "PROBLEM"))

@pytest.mark.parametrize("token, answers", [(None, {}), (TOKEN, {"@me": 401}), (TOKEN, {"@me": 503})])
def test_unset_critical_channel_and_bad_routes_are_found_without_an_accepted_token(token, answers):
    """Report a missing critical channel and a bad route even when the token is missing, refused or unanswered"""
    discord = FakeDiscord(answers)

    results = check(discord, token=token, table=routes(critical=None, health=12345))

    problems = lines(results, "PROBLEM")
    assert any(text.startswith("Discord critical") and "never sent" in text for text in problems)
    assert any("Discord routing" in text and "health" in text for text in problems)
    assert len(discord.calls) == (0 if token is None else 1)

@pytest.mark.parametrize("token", [None, ""])
def test_missing_token_checks_nothing(token):
    """Ask Discord nothing without a token, and say so"""
    discord = FakeDiscord()

    results = check(discord, token=token)

    assert discord.calls == []
    assert any("DISCORD_BOT_TOKEN" in text for text in lines(results, "MISSING"))

def test_token_never_appears_in_a_result():
    """Keep the token out of every line, even when the error quotes it"""
    discord = FakeDiscord({"@me": requests.ConnectionError(f"failed with Bot {TOKEN}")})

    results = check(discord)

    assert all(TOKEN not in text for _, text in results)
