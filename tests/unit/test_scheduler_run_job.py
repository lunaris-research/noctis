"""
test_scheduler_run_job.py
Unit tests for running one job as its own process: its exit code, its saved output and the time limit, on tiny real
scripts
"""

#Standard Library
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

#Third Party Libraries
import psutil
import pytest

#Local Imports
import scheduler
from scheduling import outside, processes
from scheduling.jobs_file import Job
from scheduling.processes import run_job

ROOT = Path(__file__).resolve().parents[2]

HANGS_WITH_A_CHILD = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(sys.argv[1], "w").write(str(child.pid))
print("started a child", flush=True)
time.sleep(120)
"""

def write_script(tmp_path: Path, text: str) -> Path:
    """Write a tiny script into the temp folder and return its path"""
    path = tmp_path / "job.py"
    path.write_text(text, encoding="utf-8")
    return path

def run(tmp_path: Path, text: str, limit: float = 30, extra=()):
    """Run a tiny script through run_job; return (result, the saved report's text)"""
    report = tmp_path / "report.txt"
    result = run_job([sys.executable, str(write_script(tmp_path, text)), *extra], limit, report,
                               "job 'audit' header", cwd=tmp_path)
    return result, report.read_text(encoding="utf-8")

def test_run_job_passes_a_script_that_exits_0(tmp_path):
    """Call a run that exits 0 passed"""
    result, _ = run(tmp_path, "print('fine')")

    assert (result.outcome, result.exit_code) == ("passed", 0)

def test_run_job_fails_a_script_that_exits_non_zero(tmp_path):
    """Call a run that exits 3 failed, keeping the code"""
    result, _ = run(tmp_path, "import sys; sys.exit(3)")

    assert (result.outcome, result.exit_code) == ("failed", 3)

def test_run_job_fails_a_script_that_crashes(tmp_path):
    """Call a run that raises failed, since Python exits 1"""
    result, _ = run(tmp_path, "raise RuntimeError('boom')")

    assert (result.outcome, result.exit_code) == ("failed", 1)

def test_run_job_saves_the_header_then_everything_printed(tmp_path):
    """Save the header, then the printed output and the errors, in order, in the report"""
    _, text = run(tmp_path, "import sys\nprint('to out', flush=True)\nprint('to err', file=sys.stderr)")

    assert text.index("job 'audit' header") < text.index("to out") < text.index("to err")

def test_run_job_saves_output_that_isnt_plain_ascii(tmp_path):
    """Save a check mark and an accented letter as written, never crash the script on them"""
    result, text = run(tmp_path, "print('\\u2713 caf\\u00e9')")

    assert result.outcome == "passed"
    assert "✓ café" in text

def test_run_job_ends_the_report_with_the_result(tmp_path):
    """End the report with a line saying how the run ended"""
    _, text = run(tmp_path, "import sys; sys.exit(4)")

    assert text.rstrip().splitlines()[-1] == "Result: failed, exit code 4"

def test_run_job_kills_a_script_at_its_time_limit_with_its_children(tmp_path):
    """Kill a run that passes its time limit, and the process it started, and call it killed"""
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()

    result, text = run(tmp_path, HANGS_WITH_A_CHILD, limit=8, extra=(str(pid_file),))

    child = int(pid_file.read_text(encoding="utf-8"))
    assert result.outcome == "killed"
    assert time.monotonic() - started < 30
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    assert "Result: killed at the 8 s time limit" in text

def test_run_job_reports_a_script_that_cant_start(tmp_path):
    """Call a run whose program can't be started not_started, saying why in the report"""
    report = tmp_path / "report.txt"

    result = run_job([str(tmp_path / "no_such_program.exe")], 5, report, "header", cwd=tmp_path)

    assert (result.outcome, result.exit_code) == ("not_started", None)
    assert "Result: not_started" in report.read_text(encoding="utf-8")

LEAVES_A_CHILD = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open(sys.argv[1], "w").write(str(child.pid))
"""

RUNS_A_JOB = """
import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from scheduling.processes import run_job
folder = Path(sys.argv[3])
run_job([sys.executable, str(folder / "job.py"), sys.argv[4]], 60, folder / "report.txt", "header", cwd=folder)
"""

def is_gone(pid: int, seconds: float = 10) -> bool:
    """Return whether a process ends within some seconds"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.1)
    return False

def read_pid(pid_file: Path, seconds: float = 30) -> int:
    """Wait for a script to write its child's process ID and return it"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pid_file.exists() and (text := pid_file.read_text(encoding="utf-8")):
            return int(text)
        time.sleep(0.1)
    raise AssertionError(f"{pid_file} was never written")

def test_run_job_stops_what_a_finished_script_left_running(tmp_path):
    """Stop a process the script started and left behind, so it can't disturb the next job"""
    pid_file = tmp_path / "child.pid"

    result, _ = run(tmp_path, LEAVES_A_CHILD, extra=(str(pid_file),))

    assert result.outcome == "passed"
    assert is_gone(int(pid_file.read_text(encoding="utf-8")))

@pytest.mark.skipif(sys.platform != "win32", reason="only Windows ends a job's processes with the scheduler")
def test_a_job_ends_when_its_scheduler_is_killed(tmp_path):
    """End the job and what it started when the scheduler itself is killed, so the next one never runs beside it"""
    pid_file = tmp_path / "child.pid"
    write_script(tmp_path, HANGS_WITH_A_CHILD)
    runner = tmp_path / "runner.py"
    runner.write_text(RUNS_A_JOB, encoding="utf-8")
    owner = subprocess.Popen([sys.executable, str(runner), str(ROOT / "src"), str(ROOT / "scripts"),
                              str(tmp_path), str(pid_file)])
    child = read_pid(pid_file)

    for process in [psutil.Process(owner.pid)] + psutil.Process(owner.pid).children():
        if str(runner) in process.cmdline():
            process.kill()
    owner.wait(timeout=10)

    assert is_gone(child)

def test_run_job_doesnt_start_a_script_whose_report_cant_be_written(tmp_path):
    """Call a run not_started, never raise, when its report can't be written"""
    blocked = tmp_path / "a_file"
    blocked.write_text("not a folder", encoding="utf-8")

    result = run_job([sys.executable, "-c", "pass"], 5, blocked / "report.txt", "header", cwd=tmp_path)

    assert result.outcome == "not_started"
    assert "report" in result.detail

def test_run_job_says_when_a_stopped_script_wont_end(tmp_path, monkeypatch):
    """Say in the result that a process is still running when stopping it at the time limit doesn't work"""
    monkeypatch.setattr(processes.ProcessGroup, "stop", lambda self: False)

    result, text = run(tmp_path, "import time; time.sleep(5)", limit=1)

    assert (result.outcome, result.still_running) == ("killed", True)
    assert "a process it started is still running" in text

def test_run_script_runs_the_tool_with_its_arguments_within_its_minutes(monkeypatch, tmp_path):
    """Run the job's script from scripts/tools with this Python and its arguments, its minutes turned into seconds"""
    calls = []
    monkeypatch.setattr(outside, "run_job", lambda *args, **kwargs: calls.append((args, kwargs)))
    job = Job(name="a", script="check.py", args=("--part", "all"), at="10:00", time_limit_minutes=7)

    outside.run_script(job, tmp_path / "report.txt", "header")

    command = [sys.executable, str(ROOT / "scripts" / "tools" / "check.py"), "--part", "all"]
    assert calls == [((command, 420, tmp_path / "report.txt", "header"), {"cwd": ROOT})]

def test_the_scheduler_looks_in_the_real_folders():
    """Point the tools folder, the jobs file and the reports at this repository's scripts folder"""
    scripts = ROOT / "scripts"

    assert outside.TOOLS_DIR.is_dir()
    assert (outside.TOOLS_DIR, scheduler.JOBS_PATH, scheduler.REPORTS_DIR) == (
        scripts / "tools", scripts / "jobs.py", scripts / "reports")

@pytest.mark.parametrize("system, expected", [("nt", "WindowsGroup"), ("posix", "PosixGroup")])
def test_new_group_fits_the_system(monkeypatch, system, expected):
    """Pick Windows' job object on Windows and a process group anywhere else"""
    monkeypatch.setattr(processes, "WindowsGroup", lambda: "WindowsGroup")
    monkeypatch.setattr(processes, "PosixGroup", lambda: "PosixGroup")

    assert processes.new_group(system) == expected

def test_posix_group_kills_the_whole_group_until_its_gone(monkeypatch):
    """Kill the job's whole process group, not only its first process, and stop once none is left"""
    sent = []
    def killpg(group, number):
        sent.append((group, number))
        if number == 0 and (77, 9) in sent:
            raise ProcessLookupError
    monkeypatch.setattr(processes.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(processes.signal, "SIGKILL", 9, raising=False)
    group = processes.PosixGroup()
    group.process = SimpleNamespace(pid=77, poll=lambda: 0)

    stopped = group.stop()

    assert (stopped, sent) == (True, [(77, 0), (77, 9), (77, 0)])
