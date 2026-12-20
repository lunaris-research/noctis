"""
test_deploy_files.py
Unit tests that the VM's systemd and update files match the code: entry points, exit code, stop wait, environment
and the night-only update times
"""

#Standard Library
from datetime import datetime, time
from pathlib import Path
import re
from zoneinfo import ZoneInfo

#Third Party Libraries
import pytest

#Local Imports
from app.loop import STOP_SIGNALS
from config.constants import (ENVIRONMENT_VARIABLE, FORCE_STOP_AFTER_SECONDS, HEALTH_ROLLUP_TIME,
                              LOG_DIR_VARIABLE, MARKET_TIME_ZONE, PREMARKET_JOB_TIME, REFUSED_EXIT_CODE,
                              WATCHDOG_STALE_MINUTES)

ROOT = Path(__file__).resolve().parents[2]
SYSTEMD = ROOT / "deploy" / "systemd"
APT = ROOT / "deploy" / "apt"
APP_DIR = "/opt/noctis/app"
LOG_DIR = "/var/log/noctis"
SERVICES = {"noctis-bot.service": "src/main.py", "noctis-fill-stream.service": "src/fill_stream.py"}
WATCHDOG = "noctis-watchdog.service"
NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)
UTC = ZoneInfo("UTC")
WINTER_AND_SUMMER = (datetime(2027, 1, 12), datetime(2027, 7, 13))
ROLLUP_CLEARANCE_MINUTES = 30
STOP_WAIT_SECONDS = 600
MAX_RESTART_DELAY_SECONDS = 600
GUIDE = ROOT / "docs" / "guides" / "vm.md"

def read_unit(path: Path) -> dict:
    """{section: {key: [values in order]}} from a systemd file; an empty value resets the key, like systemd"""
    sections, current = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, _, value = line.partition("=")
        values = current.setdefault(key.strip(), [])
        if value.strip():
            values.append(value.strip())
        else:
            values.clear()
    return sections

def one(unit: dict, section: str, key: str) -> str:
    """The single value of a key, failing the test when it's missing or set more than once"""
    values = unit[section][key]
    assert len(values) == 1, f"{key} in [{section}] is {values}"
    return values[0]

def environment(unit: dict) -> dict:
    """{NAME: [values in order]} from the [Service] section's Environment lines (systemd uses the last one)"""
    values = {}
    for line in unit["Service"].get("Environment", []):
        for pair in line.split():
            name, _, value = pair.partition("=")
            values.setdefault(name, []).append(value)
    return values

def live_lines(path: Path) -> list:
    """The lines of an apt config file that aren't blank or // comments"""
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("//")]

def new_york_time(utc_text: str, day: datetime) -> time:
    """The New York wall time of an HH:MM UTC time on a given day"""
    hour, minute = (int(part) for part in utc_text.split(":"))
    return day.replace(hour=hour, minute=minute, tzinfo=UTC).astimezone(NEW_YORK).time()

def minutes_apart(first: time, second: time) -> int:
    """Minutes between two times of day, the short way round midnight"""
    gap = abs((first.hour * 60 + first.minute) - (second.hour * 60 + second.minute))
    return min(gap, 24 * 60 - gap)

def parse_hhmm(text: str) -> time:
    """A time from HH:MM text"""
    return datetime.strptime(text, "%H:%M").time()

@pytest.mark.parametrize(("name", "script"), SERVICES.items())
def test_each_service_runs_its_entry_point_from_the_app_folder(name, script):
    """Run the bot and the fill stream with the app's venv Python, from the folder the guide clones into"""
    unit = read_unit(SYSTEMD / name)

    assert one(unit, "Service", "WorkingDirectory") == APP_DIR
    assert one(unit, "Service", "ExecStart") == f"{APP_DIR}/venv/bin/python {script}"
    assert (ROOT / script).is_file()

@pytest.mark.parametrize("name", SERVICES)
def test_an_identity_refusal_is_never_restarted(name):
    """Restart a crashed process, but never one that refused to start (exit 78): it would only refuse again"""
    unit = read_unit(SYSTEMD / name)

    assert one(unit, "Service", "Restart") == "on-failure"
    assert one(unit, "Service", "RestartPreventExitStatus") == str(REFUSED_EXIT_CODE)

@pytest.mark.parametrize("name", SERVICES)
def test_a_stop_waits_for_the_current_tick(name):
    """Stop with a Linux signal the bot treats as a clean stop, and wait 10 minutes for a tick (it has no time limit)"""
    unit = read_unit(SYSTEMD / name)
    wait = int(one(unit, "Service", "TimeoutStopSec"))

    assert one(unit, "Service", "KillSignal") in set(STOP_SIGNALS) & {"SIGTERM", "SIGINT"}
    assert wait >= STOP_WAIT_SECONDS and wait > FORCE_STOP_AFTER_SECONDS

@pytest.mark.parametrize("name", SERVICES)
def test_a_crash_loop_restarts_ever_more_slowly(name):
    """Keep restarting after crashes, but with growing gaps up to 10 minutes, so a crash loop can't flood the alerts"""
    unit = read_unit(SYSTEMD / name)

    assert int(one(unit, "Service", "RestartSteps")) >= 1
    assert int(one(unit, "Service", "RestartSec")) < int(one(unit, "Service", "RestartMaxDelaySec")) == (
        MAX_RESTART_DELAY_SECONDS)
    assert "StartLimitBurst" not in unit["Unit"] and "StartLimitIntervalSec" not in unit["Unit"]

@pytest.mark.parametrize("name", [*SERVICES, WATCHDOG])
def test_every_process_runs_as_prod_under_the_bot_user_with_the_vm_log_folder(name):
    """Run as the noctis user with no way to gain rights, in prod, writing logs to the VM's log folder"""
    unit = read_unit(SYSTEMD / name)

    assert one(unit, "Service", "User") == "noctis"
    assert one(unit, "Service", "NoNewPrivileges") == "yes"
    values = environment(unit)
    assert (values[ENVIRONMENT_VARIABLE], values[LOG_DIR_VARIABLE]) == (["prod"], [LOG_DIR])

@pytest.mark.parametrize("name", SERVICES)
def test_the_services_start_at_boot_after_the_network(name):
    """Start each long-running process at boot, once the network is up"""
    unit = read_unit(SYSTEMD / name)

    assert one(unit, "Install", "WantedBy") == "multi-user.target"
    assert "network-online.target" in unit["Unit"]["After"] and "network-online.target" in unit["Unit"]["Wants"]

def test_the_watchdog_runs_once_per_timer_tick():
    """Run the watchdog script once and exit; its own window decides the hours"""
    unit = read_unit(SYSTEMD / WATCHDOG)

    assert one(unit, "Service", "Type") == "oneshot"
    assert one(unit, "Service", "ExecStart") == f"{APP_DIR}/venv/bin/python src/watchdog.py"
    assert one(unit, "Service", "WorkingDirectory") == APP_DIR
    assert (ROOT / "src" / "watchdog.py").is_file()

def test_the_watchdog_timer_runs_every_5_minutes_on_weekdays():
    """Start the watchdog every 5 minutes Monday to Friday, without catching up runs missed while the VM was off"""
    timer = read_unit(SYSTEMD / "noctis-watchdog.timer")

    calendar = one(timer, "Timer", "OnCalendar")
    every = re.fullmatch(r"Mon\.\.Fri \*-\*-\* \*:00/(\d+):00 UTC", calendar)
    assert every is not None, calendar
    assert int(every.group(1)) <= WATCHDOG_STALE_MINUTES
    assert one(timer, "Timer", "Unit") == WATCHDOG
    assert one(timer, "Timer", "Persistent") == "false"
    assert one(timer, "Install", "WantedBy") == "timers.target"

def test_updates_and_reboots_only_run_at_their_set_time():
    """Run the upgrade at its set UTC time with no random delay, and allow a reboot only at its set time"""
    timer = read_unit(APT / "apt-daily-upgrade.timer.d" / "override.conf")
    reboot = live_lines(APT / "52noctis-reboot")

    assert one(timer, "Timer", "OnCalendar") == "*-*-* 08:00:00 UTC"
    assert one(timer, "Timer", "RandomizedDelaySec") == "0"
    assert one(timer, "Timer", "Persistent") == "false"
    assert [line for line in reboot if line.startswith("Unattended-Upgrade::Automatic-Reboot ")] == [
        'Unattended-Upgrade::Automatic-Reboot "true";']
    assert [line for line in reboot if line.startswith("Unattended-Upgrade::Automatic-Reboot-Time ")] == [
        'Unattended-Upgrade::Automatic-Reboot-Time "08:30";']

def test_the_guide_installs_every_deploy_file():
    """Name every file in deploy/ in the VM guide, so a new one isn't left out of the install"""
    guide = GUIDE.read_text(encoding="utf-8")
    files = [path.relative_to(ROOT).as_posix() for path in (ROOT / "deploy").rglob("*") if path.is_file()]

    assert files and [name for name in files if name not in guide] == []

@pytest.mark.parametrize("day", WINTER_AND_SUMMER)
@pytest.mark.parametrize("utc_text", ["08:00", "08:30"])
def test_updates_and_reboots_miss_the_trading_day_and_the_rollup(utc_text, day):
    """Keep the update and the reboot in the early New York morning, before premarket and clear of the nightly rollup"""
    local = new_york_time(utc_text, day)

    assert local < parse_hhmm(PREMARKET_JOB_TIME)
    assert minutes_apart(local, parse_hhmm(HEALTH_ROLLUP_TIME)) >= ROLLUP_CLEARANCE_MINUTES
