"""
connection.py
Check, without posting, that Discord accepts the bot token and that the bot sees every channel set for an environment
"""

#Third Party Libraries
import requests

#Local Imports
from config.constants import DISCORD_API_BASE, DISCORD_TIMEOUT_SECONDS
from notifications.routing import ASSET_KINDS, ASSETS, BOT_KINDS, check_routes, resolve

OK = "OK"
PROBLEM = "PROBLEM"
MISSING = "MISSING"
SKIP = "SKIP"
CHANNEL_REFUSALS = {401: "the token was refused", 403: "the bot can't see it", 404: "wrong channel ID"}

def _ask(http_get, url: str, token: str, meanings: dict | None = None) -> tuple:
    """Return (status, why) for one GET: OK, PROBLEM for a refusal, MISSING when Discord didn't answer"""
    try:
        response = http_get(url, headers={"Authorization": f"Bot {token}"}, timeout=DISCORD_TIMEOUT_SECONDS)
    except requests.RequestException as error:
        return MISSING, f"didn't answer ({type(error).__name__}: {str(error).replace(token, '********')})"
    code = response.status_code
    if response.ok:
        return OK, ""
    if code == 429 or code >= 500:
        return MISSING, f"didn't answer ({code})"
    meaning = (meanings or {}).get(code)
    return PROBLEM, f"refused ({code})" + (f": {meaning}" if meaning else "")

def _channels(table: dict) -> tuple:
    """Return ({channel: [route labels]} for the set channels, [labels of unset routes])"""
    channels, unset = {}, []
    for kind in BOT_KINDS + ASSET_KINDS:
        for asset in (None,) if kind in BOT_KINDS else ASSETS:
            label = kind if asset is None else f"{kind}/{asset}"
            channel = resolve(table, kind, asset).channel_id
            if channel is None:
                unset.append(label)
            else:
                channels.setdefault(channel, []).append(label)
    return channels, unset

def check_connection(environment: str, token: str | None, routes: dict, *, http_get=requests.get) -> list:
    """Check Discord accepts the token and the bot can see each channel set for one environment; posts nothing

    Proves the token and every channel ID, not the right to post (discord_check.py and the startup message do).

    Parameters:
        environment (str): "live", "paper" or "dev"
        token (str | None): The Discord bot token
        routes (dict): DISCORD_ROUTES
        http_get (callable): How to ask, like requests.get

    Returns:
        [(status, text)], status OK, PROBLEM (startup would fail or lose messages), MISSING (not checked) or SKIP;
        the token never appears in a text
    """
    if token:
        status, why = _ask(http_get, f"{DISCORD_API_BASE}/users/@me", token)
        results = [(status, f"Discord token ({environment}): {why or 'accepted'}")]
    else:
        status, results = MISSING, [(MISSING, "Discord: not checked, DISCORD_BOT_TOKEN isn't set")]
    clean, problems = check_routes(routes)
    results += [(PROBLEM, f"Discord routing: {problem}") for problem in problems]
    if environment not in clean:
        return results + [(PROBLEM, f"Discord: DISCORD_ROUTES has no routes for {environment!r}")]
    channels, unset = _channels(clean[environment])
    accepted = status == OK
    if token and channels and not accepted:
        results.append((MISSING, "Discord channels not checked: the token wasn't accepted"))
    for channel, labels in channels.items() if accepted else ():
        found, why = _ask(http_get, f"{DISCORD_API_BASE}/channels/{channel}", token, CHANNEL_REFUSALS)
        results.append((found, f"Discord {', '.join(labels)}: channel {channel} {why or 'visible'}"))
    for label in unset:
        if label == "critical":
            results.append((PROBLEM, "Discord critical: no channel set up, so critical alerts would be saved but never "
                                     "sent"))
        else:
            results.append((SKIP, f"Discord {label}: no channel set up yet"))
    return results
