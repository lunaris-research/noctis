"""
wording.py
The wording every Discord message shares: its tags, times, days and plurals
"""

#Standard Library
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import MARKET_TIME_ZONE

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
KIND_TAGS = {"shadowing": "shadow", "summary_trades": "summary", "summary_shadow": "summary"}
"""The kinds whose tag isn't their own name"""

def tags(kind: str, label: str | None) -> str:
    """Return what a message starts with, e.g. "[critical] [live] "

    Parameters:
        kind (str): The message's kind
        label (str | None): Where it came from: "dev", "test", "paper" or "live"; None leaves that tag out

    Returns:
        The tags with a space after each
    """
    return "".join(f"[{tag}] " for tag in (KIND_TAGS.get(kind, kind), label) if tag)

def _new_york(moment: datetime) -> datetime:
    """Return a time in New York; one without a time zone is UTC, as the database stores it"""
    aware = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
    return aware.astimezone(ZoneInfo(MARKET_TIME_ZONE))

def et_time(moment: datetime) -> str:
    """Return a time as messages show it, e.g. "10:05 AM ET"

    Parameters:
        moment (datetime): The time; UTC when it has no time zone

    Returns:
        The 12-hour New York time
    """
    local = _new_york(moment)
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} ET"

def et_range(start: datetime, end: datetime) -> str:
    """Return a window as messages show it, e.g. "10:00 AM to 11:00 AM ET"

    Parameters:
        start (datetime): Its start; UTC when it has no time zone
        end (datetime): Its end; UTC when it has no time zone

    Returns:
        Both 12-hour New York times, with ET once
    """
    return f"{et_time(start).removesuffix(' ET')} to {et_time(end)}"

def et_day(day: date) -> str:
    """Return a day as messages show it, e.g. "Wed Dec 30"

    Parameters:
        day (date): A New York date, or a time (UTC when it has no time zone), whose New York day is used

    Returns:
        The weekday, month and day
    """
    local = _new_york(day) if isinstance(day, datetime) else day
    return f"{DAYS[local.weekday()]} {MONTHS[local.month - 1]} {local.day}"

def counted(number: int, word: str, plural: str | None = None) -> str:
    """Return a count with its word, plural when it isn't 1

    Parameters:
        number (int): The count
        word (str): The singular word, e.g. "buy"
        plural (str | None): Its plural when that isn't the word plus an s, e.g. "strategies"

    Returns:
        e.g. "1 buy" or "2 buys"
    """
    return f"{number} {word if number == 1 else plural or word + 's'}"
