"""
test_watchdog.py
Unit tests for the laptop watchdog
"""

#Standard Library
from datetime import datetime, time, timedelta, timezone
import inspect
import sys
import threading

#Third Party Libraries
import pytest

#Local Imports
import logger
from app import Environment, WatchdogSettings
from app.settings_check import configured
from storage.connections import set_lock_wait
from watchdog import WatchdogLog, in_window, main, run, watch

SETTINGS = WatchdogSettings(start=time(9, 0), end=time(16, 30), stale_minutes=5)

def utc(day: int, hour: int, minute: int) -> datetime:
    """Return a UTC time in November 2026 (New York is UTC-5 then)"""
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)

class Discord:
    """Stands in for notifications.send: keeps each (kind, message) and answers posted (True) unless told it's down"""

    def __init__(self, down=False):
        self.sent, self.down = [], down

    def send(self, kind, message, asset=None):
        self.sent.append((kind, message))
        return not self.down

def check(log, now, beats, discord):
    """Run one watchdog check at now with the given newest heartbeats"""
    watch(now, SETTINGS, read_heartbeats=lambda: beats, log=log, notify=discord.send)

def test_stale_heartbeat_is_alerted_critical_with_when_it_last_beat(tmp_path):
    """Alert critical for a process whose newest heartbeat is older than WATCHDOG_STALE_MINUTES, not a fresh one"""
    discord, now = Discord(), utc(25, 15, 30)

    check(WatchdogLog(tmp_path / "watchdog.log"), now, {"bot": now - timedelta(minutes=10),
                                                       "fill_stream": now - timedelta(minutes=1)}, discord)

    assert discord.sent == [("critical", "The bot hasn't responded since 10:20 AM ET. Check that it's running.")]

def test_stale_heartbeat_is_alerted_once_and_its_recovery_once(tmp_path, caplog):
    """Stay quiet on later checks while it's still stale, and alert once when it's fresh again"""
    discord, log, now = Discord(), WatchdogLog(tmp_path / "watchdog.log"), utc(25, 15, 30)
    stale = {"bot": now - timedelta(minutes=10), "fill_stream": now}

    caplog.set_level("INFO")
    check(log, now, stale, discord)
    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=5), stale, discord)
    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=10),
          {"bot": now + timedelta(minutes=9), "fill_stream": now + timedelta(minutes=9)}, discord)
    assert "bot recovered; last heartbeat 2026-11-25 15:39:00 UTC" in caplog.text

    assert [message.split(":")[0] for _, message in discord.sent] == ["The bot hasn't responded since 10",
                                                                      "The bot responds again."]

def test_alert_that_couldnt_be_posted_is_sent_again_next_check(tmp_path):
    """Write nothing when the alert wasn't posted, so the next check sends it again"""
    down, up, now = Discord(down=True), Discord(), utc(25, 15, 30)
    stale = {"bot": now - timedelta(minutes=10), "fill_stream": now}

    check(WatchdogLog(tmp_path / "watchdog.log"), now, stale, down)
    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=5), stale, up)

    assert len(up.sent) == 1

def test_each_weekday_starts_fresh(tmp_path):
    """Alert again the next morning for a process still down since yesterday"""
    discord = Discord()
    yesterday, today = utc(24, 21, 0), utc(25, 14, 0)

    check(WatchdogLog(tmp_path / "watchdog.log"), yesterday, {"bot": yesterday - timedelta(minutes=10),
                                                             "fill_stream": yesterday}, discord)
    check(WatchdogLog(tmp_path / "watchdog.log"), today, {"bot": yesterday - timedelta(minutes=10),
                                                         "fill_stream": today}, discord)

    assert len(discord.sent) == 2

def test_process_that_never_beat_is_stale(tmp_path):
    """Alert a process with no heartbeat saved at all"""
    discord, now = Discord(), utc(25, 15, 30)

    check(WatchdogLog(tmp_path / "watchdog.log"), now, {"bot": now}, discord)

    assert discord.sent == [("critical", "The fill stream hasn't responded yet. Check that it's running.")]

def unreachable():
    """Stands in for reading the heartbeats while the database is down"""
    raise ConnectionError("database down")

def test_unreachable_database_is_alerted_once_and_leaves_process_alerts_as_they_are(tmp_path):
    """Alert once that the database can't be read, keep a process alert open meanwhile, and alert when it's back"""
    discord, now = Discord(), utc(25, 15, 30)
    stale = {"bot": now - timedelta(minutes=10), "fill_stream": now}
    check(WatchdogLog(tmp_path / "watchdog.log"), now, stale, discord)

    for minutes in (5, 10):
        watch(now + timedelta(minutes=minutes), SETTINGS, read_heartbeats=unreachable,
              log=WatchdogLog(tmp_path / "watchdog.log"), notify=discord.send)
    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=15),
          {"bot": now - timedelta(minutes=10), "fill_stream": now + timedelta(minutes=15)}, discord)

    assert [message.split(":")[0] for _, message in discord.sent] == [
        "The bot hasn't responded since 10",
        "The watchdog can't reach the database, so it can't tell whether the bot is running.",
        "The watchdog reaches the database again."]

def test_bad_line_in_the_log_is_skipped(tmp_path, caplog):
    """Skip and log a line that isn't readable JSON, and still use the good lines"""
    path, discord, now = tmp_path / "watchdog.log", Discord(), utc(25, 15, 30)
    stale = {"bot": now - timedelta(minutes=10), "fill_stream": now}
    check(WatchdogLog(path), now, stale, discord)
    with path.open("a", encoding="utf-8") as file:
        file.write("not json\n")

    check(WatchdogLog(path), now + timedelta(minutes=5), stale, discord)

    assert len(discord.sent) == 1
    assert "line 2 can't be read" in caplog.text

def test_watchdog_setting_problems_are_alerted_once(tmp_path):
    """Alert the watchdog's own setting problems once, not at every check"""
    discord, now = Discord(), utc(25, 15, 30)
    fresh = {"bot": now, "fill_stream": now}

    for minutes in (0, 5):
        watch(now + timedelta(minutes=minutes), SETTINGS, read_heartbeats=lambda: fresh,
              log=WatchdogLog(tmp_path / "watchdog.log"), notify=discord.send,
              problems=["WATCHDOG_STALE_MINUTES 0 isn't a whole number of 1 or more; using 5"])

    assert discord.sent == [("critical", "Some of the watchdog's settings are wrong. Safe values are used until "
                                         "they're fixed:\n- WATCHDOG_STALE_MINUTES 0 isn't a whole number of 1 or "
                                         "more; using 5")]

def test_heartbeat_exactly_stale_minutes_old_is_still_fresh(tmp_path):
    """Alert only once a heartbeat is more than WATCHDOG_STALE_MINUTES old"""
    discord, now = Discord(), utc(25, 15, 30)

    check(WatchdogLog(tmp_path / "watchdog.log"), now, {"bot": now - timedelta(minutes=5),
                                                       "fill_stream": now - timedelta(minutes=5, seconds=1)}, discord)

    assert [message.split(":")[0] for _, message in discord.sent] == ["The fill stream hasn't responded since 10"]

def test_recovery_that_couldnt_be_posted_is_sent_again_next_check(tmp_path):
    """Keep the alert open when its recovery wasn't posted, so the next check sends the recovery again"""
    discord, now = Discord(), utc(25, 15, 30)
    fresh = lambda moment: {"bot": moment, "fill_stream": moment}
    check(WatchdogLog(tmp_path / "watchdog.log"), now, {"bot": now - timedelta(minutes=10), "fill_stream": now},
          discord)
    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=5), fresh(now + timedelta(minutes=5)),
          Discord(down=True))

    check(WatchdogLog(tmp_path / "watchdog.log"), now + timedelta(minutes=10), fresh(now + timedelta(minutes=10)),
          discord)

    assert [message.split(":")[0] for _, message in discord.sent] == ["The bot hasn't responded since 10",
                                                                      "The bot responds again."]

class UnwritableLog(WatchdogLog):
    """A watchdog log whose file can't be written (a locked file, a full disk)"""

    def _append(self, line: str):
        raise PermissionError("watchdog.log is locked")

def test_log_that_cant_be_written_is_logged_and_the_other_checks_go_on(tmp_path, caplog):
    """Log a log line that can't be written and still alert every other process"""
    discord, now = Discord(), utc(25, 15, 30)

    check(UnwritableLog(tmp_path / "watchdog.log"), now, {}, discord)

    assert len(discord.sent) == 2
    assert "Couldn't write the watchdog log" in caplog.text

def test_log_with_bytes_that_arent_text_is_read_around_them(tmp_path):
    """Read the good lines of a log with bytes that aren't UTF-8 instead of failing on the whole file"""
    path, discord, now = tmp_path / "watchdog.log", Discord(), utc(25, 15, 30)
    stale = {"bot": now - timedelta(minutes=10), "fill_stream": now}
    path.write_bytes(b"\xff\xfe broken\n")
    check(WatchdogLog(path), now, stale, discord)

    check(WatchdogLog(path), now + timedelta(minutes=5), stale, discord)

    assert len(discord.sent) == 1

def test_settings_problems_are_saved_once_when_first_alerted(tmp_path):
    """Save the setting problems (settings_problem rows) when their alert first goes out, not at every check"""
    saved, now = [], utc(25, 15, 30)
    problems = ["WATCHDOG_STALE_MINUTES 0 isn't a whole number of 1 or more; using 5"]

    for minutes in (0, 5):
        watch(now + timedelta(minutes=minutes), SETTINGS, read_heartbeats=lambda: {"bot": now, "fill_stream": now},
              log=WatchdogLog(tmp_path / "watchdog.log"), notify=Discord().send, problems=problems,
              save_problems=saved.append)

    assert saved == [problems]

@pytest.mark.parametrize("now, inside", [
    (utc(25, 13, 59), False), (utc(25, 14, 0), True), (utc(25, 21, 30), True), (utc(25, 21, 31), False),
    (utc(28, 17, 0), False), (utc(25, 21, 30).replace(second=59), True),
    (datetime(2026, 7, 15, 12, 59, tzinfo=timezone.utc), False),
    (datetime(2026, 7, 15, 13, 0, tzinfo=timezone.utc), True),
    (datetime(2026, 7, 17, 20, 30, tzinfo=timezone.utc), True),
    (datetime(2026, 7, 17, 20, 31, tzinfo=timezone.utc), False),
])
def test_window_is_weekdays_from_start_to_end_new_york_time(now, inside):
    """Check only on weekdays between WATCHDOG_START and WATCHDOG_END, both included, in New York time"""

    assert in_window(now, SETTINGS) is inside

class Recorder:
    """Stands in for a function the watchdog calls: keeps each call and returns a value"""

    def __init__(self, returns=None):
        self.calls, self.returns = [], returns

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.returns

def test_run_outside_the_window_touches_nothing(tmp_path):
    """Exit at once outside the window: no environment, database or Discord"""
    enter, configure, read, lock_wait = Recorder(), Recorder(), Recorder(), Recorder()

    code = run([], now=lambda: utc(28, 17, 0), enter=enter, configure=configure, read=read,
               log=WatchdogLog(tmp_path / "watchdog.log"), lock_wait=lock_wait)

    assert (code, enter.calls, configure.calls, read.calls, lock_wait.calls) == (0, [], [], [], [])

def test_run_inside_the_window_checks_with_its_own_discord_setup(tmp_path):
    """Enter the environment, set up Discord without a failed-message file, and check the heartbeats"""
    now, discord = utc(25, 15, 30), Discord()
    enter = Recorder(returns=Environment(name="dev", trading_mode="paper", settings_file=".env.dev"))
    configure = Recorder(returns=[])

    run(["--env", "dev"], now=lambda: now, enter=enter, configure=configure,
        read=lambda: {"bot": now - timedelta(minutes=10), "fill_stream": now}, notify=discord.send,
        log=WatchdogLog(tmp_path / "watchdog.log"))

    assert enter.calls == [(("watchdog", ["--env", "dev"]), {})]
    assert configure.calls[0][0][0] == "dev"
    assert configure.calls[0][1] == {"process": "watchdog", "label": "dev", "save_failed": False}
    assert [message.split(":")[0] for _, message in discord.sent] == ["The bot hasn't responded since 10"]

@pytest.mark.parametrize("name, trading_mode, channel, label", [("test", "paper", "dev", "test"),
                                                                ("prod", "paper", "paper", "paper"),
                                                                ("prod", "live", "live", "live")])
def test_run_labels_its_messages_with_where_it_runs(tmp_path, name, trading_mode, channel, label):
    """Post to the environment's channels, with test told apart from dev and prod named by its account"""
    now = utc(25, 15, 30)
    configure = Recorder(returns=[])

    run(["--env", name], now=lambda: now, configure=configure, read=lambda: {"bot": now, "fill_stream": now},
        enter=Recorder(returns=Environment(name=name, trading_mode=trading_mode, settings_file=".env")),
        notify=Discord().send, log=WatchdogLog(tmp_path / "watchdog.log"))

    assert (configure.calls[0][0][0], configure.calls[0][1]["label"]) == (channel, label)

def test_run_sets_the_real_lock_wait_by_default():
    """Hand the lock wait to storage.connections unless a test passes its own"""
    assert inspect.signature(run).parameters["lock_wait"].default is set_lock_wait

def test_run_sets_the_lock_wait_before_reading_the_heartbeats(tmp_path):
    """Give every database connection the checked lock wait before the heartbeats are read, so a lock can't hang it"""
    now, order = utc(25, 15, 30), []

    def read():
        order.append("read")
        return {"bot": now, "fill_stream": now}

    run(["--env", "dev"], now=lambda: now, raw={**configured(), "DB_LOCK_WAIT_SECONDS": 12},
        enter=Recorder(returns=Environment(name="dev", trading_mode="paper", settings_file=".env.dev")),
        configure=Recorder(returns=[]), read=read, notify=Discord().send, log=WatchdogLog(tmp_path / "watchdog.log"),
        lock_wait=lambda seconds: order.append(("lock_wait", seconds)))

    assert order == [("lock_wait", 12), "read"]

def test_discord_routing_problems_are_alerted_with_the_settings_once(tmp_path):
    """Alert the routing problems configure found together with the watchdog's settings, once, not at every run"""
    now, discord = utc(25, 15, 30), Discord()
    enter = Recorder(returns=Environment(name="dev", trading_mode="paper", settings_file=".env.dev"))

    for minutes in (0, 5):
        run(["--env", "dev"], now=lambda: now + timedelta(minutes=minutes), enter=enter,
            configure=Recorder(returns=["Unknown kind 'helth' in dev; skipped"]),
            read=lambda: {"bot": now + timedelta(minutes=5), "fill_stream": now + timedelta(minutes=5)},
            notify=discord.send, log=WatchdogLog(tmp_path / "watchdog.log"), save_problems=lambda problems: None)

    assert discord.sent == [("critical", "Some of the watchdog's settings are wrong. Safe values are used until "
                                         "they're fixed:\n- Unknown kind 'helth' in dev; skipped")]

def test_log_folder_problem_is_alerted_with_the_settings(tmp_path, monkeypatch):
    """Alert a log folder that couldn't be written with the watchdog's settings problems, after its own, once"""
    now, discord = utc(25, 15, 30), Discord()
    monkeypatch.setattr(logger, "LOG_DIR_PROBLEMS", ("NOCTIS_LOG_DIR can't be written (PermissionError), so the "
                                                     "logs go to logs/",))

    run(["--env", "dev"], now=lambda: now,
        enter=Recorder(returns=Environment(name="dev", trading_mode="paper", settings_file=".env.dev")),
        configure=Recorder(returns=["Unknown kind 'helth' in dev; skipped"]),
        read=lambda: {"bot": now, "fill_stream": now}, notify=discord.send,
        log=WatchdogLog(tmp_path / "watchdog.log"), save_problems=lambda problems: None)

    assert discord.sent == [("critical", "Some of the watchdog's settings are wrong. Safe values are used until "
                                         "they're fixed:\n- NOCTIS_LOG_DIR can't be written (PermissionError), so the "
                                         "logs "
                                         "go to logs/\n- Unknown kind 'helth' in dev; skipped")]

class Crashes:
    """Stands in for run: raises until told it works"""

    def __init__(self):
        self.works = False

    def __call__(self, argv):
        if not self.works:
            raise RuntimeError("bad day")
        return 0

def test_crash_is_alerted_once_until_a_check_runs_again(tmp_path, monkeypatch):
    """Report the first crash, stay quiet about the same day's later ones, and alert once a check runs again"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    reports, discord, now = [], Discord(), utc(25, 15, 30)
    log, crashing = WatchdogLog(tmp_path / "watchdog.log"), Crashes()
    report = lambda process, error: reports.append(str(error)) or True

    for minutes in (0, 5):
        with pytest.raises(RuntimeError):
            main([], run_check=crashing, now=lambda: now + timedelta(minutes=minutes), log=log, report=report)
    check(log, now + timedelta(minutes=10), {"bot": now + timedelta(minutes=10),
                                             "fill_stream": now + timedelta(minutes=10)}, discord)

    assert reports == ["bad day"]
    assert discord.sent == [("critical", "The watchdog runs again.")]
