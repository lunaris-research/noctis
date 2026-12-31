"""
test_notifications_wording.py
Unit tests for the wording every Discord message shares: its tags, times, days and plurals
"""

#Standard Library
from datetime import date, datetime, timedelta, timezone

#Third Party Libraries
import pytest

#Local Imports
from notifications import ASSET_KINDS, BOT_KINDS, counted, et_day, et_range, et_time
from notifications.wording import tags

@pytest.mark.parametrize("kind, tag", [("critical", "[critical]"), ("audit", "[audit]"), ("health", "[health]"),
                                       ("routine", "[routine]"), ("trades", "[trades]"), ("shadowing", "[shadow]"),
                                       ("summary_trades", "[summary]"), ("summary_shadow", "[summary]")])
def test_every_kind_has_its_tag(kind, tag):
    """Name each kind of message in plain words, followed by where it came from"""
    assert tags(kind, "paper") == f"{tag} [paper] "

def test_every_kind_is_covered_by_the_tag_test():
    """Fail when a kind is added without choosing its tag"""
    assert set(BOT_KINDS + ASSET_KINDS) == {"critical", "audit", "health", "routine", "trades", "shadowing",
                                            "summary_trades", "summary_shadow"}

def test_tags_without_a_label_name_only_the_kind():
    """Leave the second tag out before notifications are set up"""
    assert tags("critical", None) == "[critical] "

@pytest.mark.parametrize("hour, minute, text", [(5, 0, "12:00 AM ET"), (14, 5, "9:05 AM ET"), (17, 0, "12:00 PM ET"),
                                                (21, 30, "4:30 PM ET")])
def test_time_is_12_hour_new_york_time(hour, minute, text):
    """Show a UTC time as 12-hour New York time, with midnight and noon as 12"""
    assert et_time(datetime(2026, 12, 30, hour, minute, tzinfo=timezone.utc)) == text

def test_time_follows_daylight_saving():
    """Show the same UTC hour one hour later in summer"""
    assert et_time(datetime(2026, 7, 1, 14, 0, tzinfo=timezone.utc)) == "10:00 AM ET"

def test_time_from_the_database_is_read_as_utc():
    """Read a time without a time zone as UTC, as the database stores it"""
    assert et_time(datetime(2026, 12, 30, 15, 35)) == "10:35 AM ET"

def test_time_in_another_time_zone_is_converted():
    """Convert a time that carries its own time zone"""
    local = datetime(2026, 12, 30, 9, 35, tzinfo=timezone(timedelta(hours=-6)))

    assert et_time(local) == "10:35 AM ET"

def test_day_names_the_weekday_month_and_day():
    """Show a date in words"""
    assert et_day(date(2026, 12, 30)) == "Wed Dec 30"

@pytest.mark.parametrize("moment", [datetime(2026, 12, 31, 3, 0), datetime(2026, 12, 31, 3, 0, tzinfo=timezone.utc)])
def test_day_of_a_time_is_its_new_york_day(moment):
    """Show the New York day of a late evening, not the UTC day after it"""
    assert et_day(moment) == "Wed Dec 30"

@pytest.mark.parametrize("number, text", [(0, "0 buys"), (1, "1 buy"), (2, "2 buys")])
def test_count_is_plural_unless_it_is_one(number, text):
    """Add an s to every count but 1"""
    assert counted(number, "buy") == text

def test_time_range_names_the_zone_once():
    """Write a window as two 12-hour times with ET at its end"""
    noon = datetime(2026, 11, 25, 17, 0, tzinfo=timezone.utc)

    assert et_range(noon - timedelta(minutes=90), noon) == "10:30 AM to 12:00 PM ET"

def test_count_takes_an_irregular_plural():
    """Use the plural given for a word that doesn't just add an s"""
    assert (counted(1, "strategy", "strategies"), counted(2, "strategy", "strategies")) == ("1 strategy",
                                                                                            "2 strategies")
