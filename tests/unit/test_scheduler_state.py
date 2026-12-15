"""
test_scheduler_state.py
Unit tests for what the scheduler keeps on disk: the day's record, the problems already alerted, the lock and old reports
"""

#Standard Library
from datetime import datetime, timedelta, timezone
import json
import os

#Third Party Libraries
import pytest

#Local Imports
from scheduling import state
from scheduling.errors import NothingRuns
from scheduling.state import DayRecord, JobEntry, KnownProblems, delete_old_reports, take_lock, write_safely

NOW = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)

def test_day_record_refuses_a_record_it_cant_read(tmp_path):
    """Say nothing runs for a record that isn't JSON, so the day stops instead of rerunning jobs"""
    record_path = tmp_path / "record.json"
    record_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(NothingRuns, match="couldn't be read"):
        DayRecord(record_path)

@pytest.mark.parametrize("record", [{"audit": "passed"}, {"audit": {"state": "odd"}}, {"audit": {}},
                                    {"audit": {"state": "passed", "started": "noon"}},
                                    {"audit": {"state": "passed", "surprise": 1}}])
def test_day_record_refuses_a_damaged_entry(tmp_path, record):
    """Say nothing runs for an entry without a state it knows, so the job isn't run twice or forgotten"""
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(NothingRuns, match="couldn't be read"):
        DayRecord(record_path)

def test_day_record_reads_back_what_it_saved(tmp_path):
    """Give a restarted scheduler the same entries, times included, and whether the day is done"""
    record = DayRecord(tmp_path / "record.json")
    record.update("audit", state="running", scheduled=NOW, started=NOW, report="r.txt")
    record.update("audit", state="killed", ended=NOW, still_running=True)
    record.finish_day()

    again = DayRecord(tmp_path / "record.json")

    assert again.entries == {"audit": JobEntry(state="killed", scheduled=NOW, started=NOW, ended=NOW,
                                               still_running=True, report="r.txt")}
    assert (again.state("audit"), again.state("other"), again.done) == ("killed", None, True)

def test_write_safely_tries_again_while_another_program_holds_the_file(tmp_path, monkeypatch):
    """Swap the new file in once another program lets go of the old one, leaving no temporary file"""
    real, tries = os.replace, []
    def replace(source, target):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("locked")
        real(source, target)
    monkeypatch.setattr(state.os, "replace", replace)
    monkeypatch.setattr(state.time, "sleep", lambda seconds: None)

    write_safely(tmp_path / "record.json", "{}")

    assert [path.name for path in tmp_path.iterdir()] == ["record.json"]

def test_known_problems_starts_over_when_its_file_is_damaged(tmp_path):
    """Alert again rather than fail when the file of known problems can't be read"""
    path, alerts = tmp_path / "scheduler.state.json", []
    path.write_text("{broken", encoding="utf-8")

    KnownProblems(path, alerts.append).broken("tickets", "broken")

    assert alerts == ["broken"]

def test_take_lock_refuses_a_second_holder_until_the_first_lets_go(tmp_path):
    """Give the lock to one holder at a time, and again once the first closes it"""
    first = take_lock(tmp_path / "scheduler.lock")

    second = take_lock(tmp_path / "scheduler.lock")
    first.close()
    third = take_lock(tmp_path / "scheduler.lock")

    assert second is None
    assert third is not None
    third.close()

def test_take_lock_raises_on_an_error_that_isnt_another_scheduler(tmp_path):
    """Raise when the lock file can't be opened, instead of taking it for another scheduler"""
    with pytest.raises(OSError):
        take_lock(tmp_path / "missing" / "scheduler.lock")

def test_delete_old_reports_deletes_only_old_scheduler_files(tmp_path):
    """Delete scheduler reports and records past the age, keeping newer ones and other scripts' reports"""
    files = {"scheduler_audit_20261001_1620.txt": 40, "scheduler_2026-10-01.json": 40, "scheduler_new_1.txt": 2,
             "paper_audit_check_20261001.txt": 40}
    for name, days in files.items():
        path = tmp_path / name
        path.write_text("x", encoding="utf-8")
        stamp = (NOW - timedelta(days=days)).timestamp()
        os.utime(path, (stamp, stamp))

    deleted = delete_old_reports(tmp_path, 30, NOW)

    assert sorted(path.name for path in deleted) == ["scheduler_2026-10-01.json", "scheduler_audit_20261001_1620.txt"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["paper_audit_check_20261001.txt",
                                                               "scheduler_new_1.txt"]

def test_delete_old_reports_is_fine_without_a_reports_folder(tmp_path):
    """Delete nothing, and don't fail, when the reports folder doesn't exist yet"""
    assert delete_old_reports(tmp_path / "missing", 30, NOW) == []
