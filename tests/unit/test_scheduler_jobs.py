"""
test_scheduler_jobs.py
Unit tests for reading the owner's jobs file: the jobs it lists, or every problem in it
"""

#Standard Library
from pathlib import Path
import re

#Third Party Libraries
import pytest

#Local Imports
from scheduling.jobs_file import (CALENDAR_WAIT_MINUTES, CHECK_EVERY_SECONDS, KEEP_REPORTS_DAYS, MISSED_GRACE_MINUTES,
                                  TIME_LIMIT_MINUTES, JobsFileError, Settings, read_jobs)

TWO_JOBS = """
JOBS = [
    {"name": "audit", "script": "paper_audit_check.py", "args": ["--dry-run"], "at": "close+20m"},
    {"name": "fills", "script": "paper_fill_check.py", "args": [], "at": "10:30"},
]
"""

def write_jobs(tmp_path: Path, text: str, scripts=("paper_audit_check.py", "paper_fill_check.py")) -> tuple:
    """Write a jobs file and a tools folder holding the named scripts; return (jobs path, tools folder)"""
    tools = tmp_path / "tools"
    tools.mkdir()
    for script in scripts:
        (tools / script).write_text("", encoding="utf-8")
    jobs_path = tmp_path / "jobs.py"
    jobs_path.write_text(text, encoding="utf-8")
    return jobs_path, tools

def test_read_jobs_returns_each_job_in_file_order(tmp_path):
    """Return every job in the file, in order, with its name, script, arguments and time"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS)

    jobs = read_jobs(jobs_path, tools).jobs

    assert [(job.name, job.script, job.args, job.at) for job in jobs] == [
        ("audit", "paper_audit_check.py", ("--dry-run",), "close+20m"),
        ("fills", "paper_fill_check.py", (), "10:30"),
    ]

@pytest.mark.parametrize("key, job", [("name", "job 1"), ("script", "job 'audit'"), ("at", "job 'audit'")])
def test_read_jobs_refuses_a_job_missing_a_required_key(tmp_path, key, job):
    """Refuse a job without a name, script or time, naming the job by its place when it has no name"""
    entry = {"name": "audit", "script": "paper_audit_check.py", "at": "10:30"}
    del entry[key]
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(f"{job} is missing {key!r}")):
        read_jobs(jobs_path, tools)

def test_read_jobs_gives_a_job_without_args_no_arguments(tmp_path):
    """Run a job that leaves out args with no arguments"""
    text = 'JOBS = [{"name": "audit", "script": "paper_audit_check.py", "at": "10:30"}]'
    jobs_path, tools = write_jobs(tmp_path, text)

    jobs = read_jobs(jobs_path, tools).jobs

    assert jobs[0].args == ()

def test_read_jobs_refuses_a_job_with_an_unknown_key(tmp_path):
    """Refuse a job with a key the scheduler doesn't know, so a misspelled key never goes unnoticed"""
    text = 'JOBS = [{"name": "audit", "script": "paper_audit_check.py", "at": "10:30", "when": "10:45"}]'
    jobs_path, tools = write_jobs(tmp_path, text)

    with pytest.raises(JobsFileError, match=re.escape("job 'audit' has an unknown key 'when'")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("name", ["audit", "Audit2", "paper-fill_2", "x" * 40])
def test_read_jobs_accepts_a_name_of_letters_digits_underscores_and_dashes(tmp_path, name):
    """Accept a name of up to 40 letters, digits, underscores and dashes"""
    text = f'JOBS = [{{"name": "{name}", "script": "paper_audit_check.py", "at": "10:30"}}]'
    jobs_path, tools = write_jobs(tmp_path, text)

    jobs = read_jobs(jobs_path, tools).jobs

    assert jobs[0].name == name

@pytest.mark.parametrize("name", ["", "my audit", "audit/../x", "audit\\x", "audit.v2", "audité", " audit",
                                  "x" * 41, 5, None])
def test_read_jobs_refuses_a_name_unsafe_in_a_file_name(tmp_path, name):
    """Refuse a name that isn't 1 to 40 letters, digits, underscores and dashes, since it goes into file names"""
    entry = {"name": name, "script": "paper_audit_check.py", "at": "10:30"}
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(f"job 1 has a bad name {name!r}")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("second", ["audit", "Audit"])
def test_read_jobs_refuses_two_jobs_with_the_same_name(tmp_path, second):
    """Refuse a second job with a name already used, ignoring case, since names label reports and tickets"""
    text = (f'JOBS = [{{"name": "audit", "script": "paper_audit_check.py", "at": "10:30"}},\n'
            f'        {{"name": "{second}", "script": "paper_fill_check.py", "at": "11:00"}}]')
    jobs_path, tools = write_jobs(tmp_path, text)

    with pytest.raises(JobsFileError, match=re.escape(f"job {second!r} has the same name as job 1")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("at", ["9:30", "16:00", "00:00", "23:59", "open", "close", "open+5m", "close-60m"])
def test_read_jobs_accepts_each_time_format(tmp_path, at):
    """Accept a New York clock time, or the open or close with an optional number of minutes after or before"""
    text = f'JOBS = [{{"name": "audit", "script": "paper_audit_check.py", "at": "{at}"}}]'
    jobs_path, tools = write_jobs(tmp_path, text)

    jobs = read_jobs(jobs_path, tools).jobs

    assert jobs[0].at == at

@pytest.mark.parametrize("at", ["25:00", "10:60", "10:5", "1030", "", "noon", "close+abc", "close+20", "close+20h",
                                "close+-5m", "lunch+5m", " close", 1030])
def test_read_jobs_refuses_a_bad_time(tmp_path, at):
    """Refuse a time that isn't a real clock time or the open or close with whole minutes"""
    entry = {"name": "audit", "script": "paper_audit_check.py", "at": at}
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(f"job 'audit' has a bad time {at!r}")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("script", ["set_secrets.py", "missing_check.py", "../../src/main.py",
                                    "update_azure_sql_firewall.ps1", "subfolder/paper_audit_check.py"])
def test_read_jobs_refuses_a_script_that_isnt_allowed(tmp_path, script):
    """Refuse set_secrets.py, a script not in the tools folder, a path out of it and anything but a .py there"""
    text = f'JOBS = [{{"name": "bad", "script": "{script}", "args": [], "at": "10:30"}}]'
    jobs_path, tools = write_jobs(tmp_path, text, scripts=("set_secrets.py", "update_azure_sql_firewall.ps1",
                                                          "paper_audit_check.py"))
    (tools / "subfolder").mkdir()
    (tools / "subfolder" / "paper_audit_check.py").write_text("", encoding="utf-8")

    with pytest.raises(JobsFileError, match=re.escape(f"job 'bad': script {script!r} isn't allowed")):
        read_jobs(jobs_path, tools)

def test_read_jobs_gives_a_job_without_a_time_limit_the_default(tmp_path):
    """Give a job that leaves out time_limit_minutes the scheduler's TIME_LIMIT_MINUTES"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS)

    jobs = read_jobs(jobs_path, tools).jobs

    assert [job.time_limit_minutes for job in jobs] == [TIME_LIMIT_MINUTES] * 2

def test_read_jobs_keeps_a_jobs_own_time_limit(tmp_path):
    """Keep a job's own time_limit_minutes, for a script that runs longer than the default"""
    text = 'JOBS = [{"name": "long", "script": "paper_audit_check.py", "at": "close-60m", "time_limit_minutes": 55}]'
    jobs_path, tools = write_jobs(tmp_path, text)

    jobs = read_jobs(jobs_path, tools).jobs

    assert jobs[0].time_limit_minutes == 55

@pytest.mark.parametrize("limit", [0, -5, "20", 2.5, True, None])
def test_read_jobs_refuses_a_time_limit_that_isnt_a_positive_whole_number(tmp_path, limit):
    """Refuse a time limit of zero, below zero, text, a fraction, True or None"""
    entry = {"name": "audit", "script": "paper_audit_check.py", "at": "10:30", "time_limit_minutes": limit}
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(f"job 'audit' has a bad time_limit_minutes {limit!r}")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("args", ["--dry-run", ["--part", 2], [None], {"part": "all"}])
def test_read_jobs_refuses_args_that_arent_a_list_of_text(tmp_path, args):
    """Refuse args that aren't a list of text, since each is passed to the script as one argument"""
    entry = {"name": "audit", "script": "paper_audit_check.py", "at": "10:30", "args": args}
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(f"job 'audit' has bad args {args!r}")):
        read_jobs(jobs_path, tools)

def test_read_jobs_uses_the_default_settings_when_the_file_sets_none(tmp_path):
    """Use the scheduler's defaults for every whole-file setting the jobs file leaves out"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS)

    settings = read_jobs(jobs_path, tools).settings

    assert settings == Settings(missed_grace_minutes=MISSED_GRACE_MINUTES, keep_reports_days=KEEP_REPORTS_DAYS,
                                check_every_seconds=CHECK_EVERY_SECONDS,
                                calendar_wait_minutes=CALENDAR_WAIT_MINUTES)

def test_read_jobs_uses_the_settings_the_file_sets(tmp_path):
    """Use MISSED_GRACE_MINUTES, KEEP_REPORTS_DAYS and CHECK_EVERY_SECONDS from the jobs file when it sets them"""
    text = TWO_JOBS + "MISSED_GRACE_MINUTES = 5\nKEEP_REPORTS_DAYS = 7\nCHECK_EVERY_SECONDS = 10\n"
    jobs_path, tools = write_jobs(tmp_path, text)

    settings = read_jobs(jobs_path, tools).settings

    assert settings == Settings(missed_grace_minutes=5, keep_reports_days=7, check_every_seconds=10)

@pytest.mark.parametrize("value", [0, -1, "5", 1.5, False])
def test_read_jobs_refuses_a_setting_that_isnt_a_positive_whole_number(tmp_path, value):
    """Refuse a whole-file setting of zero, below zero, text, a fraction or a True / False"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS + f"KEEP_REPORTS_DAYS = {value!r}\n")

    with pytest.raises(JobsFileError, match=re.escape(f"KEEP_REPORTS_DAYS is {value!r}")):
        read_jobs(jobs_path, tools)

def test_read_jobs_refuses_an_unknown_setting(tmp_path):
    """Refuse a name the scheduler doesn't know, so a misspelled setting never goes unnoticed"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS + "KEEP_REPORT_DAYS = 7\n")

    with pytest.raises(JobsFileError, match=re.escape("unknown setting 'KEEP_REPORT_DAYS'")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("line", ["import os", "print('hi')", "JOBS += []", "def f():\n    pass"])
def test_read_jobs_refuses_anything_but_name_equals_value(tmp_path, line):
    """Refuse a line that isn't NAME = value, since the file is read as data and never run"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS + line + "\n")

    with pytest.raises(JobsFileError, match=re.escape("only NAME = value lines are allowed")):
        read_jobs(jobs_path, tools)

def test_read_jobs_refuses_a_value_that_isnt_plain_data(tmp_path):
    """Refuse a value that would need code to run, like a function call"""
    jobs_path, tools = write_jobs(tmp_path, "JOBS = list()\n")

    with pytest.raises(JobsFileError, match=re.escape("JOBS isn't plain data")):
        read_jobs(jobs_path, tools)

def test_read_jobs_refuses_a_missing_file(tmp_path):
    """Refuse a jobs file that isn't there"""
    _, tools = write_jobs(tmp_path, TWO_JOBS)

    with pytest.raises(JobsFileError, match=re.escape("couldn't be read")):
        read_jobs(tmp_path / "no_jobs.py", tools)

def test_read_jobs_refuses_a_file_that_isnt_valid_python(tmp_path):
    """Refuse a jobs file with a syntax error, naming its line"""
    jobs_path, tools = write_jobs(tmp_path, 'JOBS = [\n    {"name": "audit",\n')

    with pytest.raises(JobsFileError, match=re.escape("isn't valid Python (line")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("text, problem", [("MISSED_GRACE_MINUTES = 5\n", "has no JOBS"),
                                           ("JOBS = {'name': 'audit'}\n", "JOBS isn't a list"),
                                           ("JOBS = ['audit']\n", "job 1 isn't a dictionary")])
def test_read_jobs_refuses_a_file_without_a_list_of_jobs(tmp_path, text, problem):
    """Refuse a file with no JOBS, a JOBS that isn't a list or a job that isn't a dictionary"""
    jobs_path, tools = write_jobs(tmp_path, text)

    with pytest.raises(JobsFileError, match=re.escape(problem)):
        read_jobs(jobs_path, tools)

def test_read_jobs_accepts_an_empty_list_of_jobs(tmp_path):
    """Accept JOBS = [], so every job can be paused without deleting the file"""
    jobs_path, tools = write_jobs(tmp_path, "JOBS = []\n")

    assert read_jobs(jobs_path, tools).jobs == []

def test_read_jobs_reports_every_problem_at_once(tmp_path):
    """Name every problem in the file in one error, so one fix doesn't uncover the next"""
    text = ('JOBS = [{"name": "audit", "script": "set_secrets.py", "at": "10:30"},\n'
            '        {"name": "fills", "script": "paper_fill_check.py", "at": "25:00"},\n'
            '        {"name": "FILLS", "script": "paper_fill_check.py", "at": "11:00"}]\n'
            'CHECK_EVERY_SECONDS = 0\n')
    jobs_path, tools = write_jobs(tmp_path, text, scripts=("set_secrets.py", "paper_fill_check.py"))

    with pytest.raises(JobsFileError) as raised:
        read_jobs(jobs_path, tools)

    lines = str(raised.value).splitlines()[1:]
    expected = ["job 'audit': script 'set_secrets.py' isn't allowed", "job 'fills' has a bad time '25:00'",
                "job 'FILLS' has the same name as job 2", "CHECK_EVERY_SECONDS is 0"]
    assert len(lines) == len(expected) and all(line.startswith(start) for line, start in zip(lines, expected)), lines

@pytest.mark.parametrize("script", ["Set_Secrets.py", "SET_SECRETS.PY", "paper_helpers.py", "discord_clean.py"])
def test_read_jobs_refuses_a_blocked_script_however_its_spelled(tmp_path, script):
    """Refuse set_secrets.py in any capitals (Windows opens the same file), the shared helpers and the Discord cleanup"""
    text = f'JOBS = [{{"name": "bad", "script": "{script}", "at": "10:30"}}]'
    jobs_path, tools = write_jobs(tmp_path, text, scripts=(script,))

    with pytest.raises(JobsFileError, match=re.escape(f"job 'bad': script {script!r} isn't allowed")):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("line", ["KEEP_REPORTS_DAYS = 1000000", "MISSED_GRACE_MINUTES = 100000",
                                  "CHECK_EVERY_SECONDS = 86400", "CALENDAR_WAIT_MINUTES = 99999"])
def test_read_jobs_refuses_a_setting_too_big_to_mean(tmp_path, line):
    """Refuse a setting far past its highest sensible value, a typing slip that would break the day later"""
    jobs_path, tools = write_jobs(tmp_path, TWO_JOBS + line + "\n")

    with pytest.raises(JobsFileError, match=re.escape(line.replace(" = ", " is "))):
        read_jobs(jobs_path, tools)

@pytest.mark.parametrize("key, value, problem", [("at", "close+99999999999m", "has a bad time"),
                                                 ("at", "open+1441m", "has a bad time"),
                                                 ("time_limit_minutes", 1441, "has a bad time_limit_minutes")])
def test_read_jobs_refuses_a_job_longer_than_a_day(tmp_path, key, value, problem):
    """Refuse a time or a time limit more than a day from the open or close"""
    entry = {"name": "audit", "script": "paper_audit_check.py", "at": "10:30", key: value}
    jobs_path, tools = write_jobs(tmp_path, f"JOBS = [{entry!r}]")

    with pytest.raises(JobsFileError, match=re.escape(problem)):
        read_jobs(jobs_path, tools)

def test_read_jobs_refuses_a_file_too_deeply_nested_to_read(tmp_path):
    """Refuse, not crash on, a damaged file Python can't parse for its depth"""
    jobs_path, tools = write_jobs(tmp_path, "JOBS = " + "(" * 5000 + ")" * 5000 + "\n")

    with pytest.raises(JobsFileError):
        read_jobs(jobs_path, tools)

def test_the_default_time_limit_outlasts_the_longest_paper_check():
    """Give a job without its own limit more than the cycle check's 50 minutes, so a healthy check isn't killed"""
    assert TIME_LIMIT_MINUTES >= 60
