"""
processes.py
Run one job as its own process, its output saved to a report, and end everything it started when it ends
"""

#Standard Library
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import time

#Third Party Libraries
import psutil

#Local Imports
from logger import health_log

STILL_RUNNING = ", but a process it started is still running"
KILL_WAIT_SECONDS = 10
KILL_CHECK_SECONDS = 0.05

@dataclass(frozen=True)
class RunResult:
    """How one run ended: passed, failed, killed or not_started, with its exit code when it had one, and whether a
    process it started outlived it"""
    outcome: str
    exit_code: int | None = None
    detail: str = ""
    still_running: bool = False

    def describe(self) -> str:
        """Return the result as one short line, like "failed, exit code 4\""""
        if self.exit_code is not None:
            return f"{self.outcome}, exit code {self.exit_code}"
        return f"{self.outcome} {self.detail}".strip() + (STILL_RUNNING if self.still_running else "")

def run_job(command: list, time_limit_seconds: float, report_path: Path, header: str, *, cwd: Path) -> RunResult:
    """Run one job as its own process, saving the header, everything it prints and how it ended to its report

    However it ends, every process it started ends with it. A start or report that fails is its result, not an error.

    Parameters:
        command (list): The program and its arguments
        time_limit_seconds (float): How long it may run before it's stopped
        report_path (Path): Where its report goes; replaced if there
        header (str): What the report starts with
        cwd (Path): The folder it runs in

    Returns:
        The RunResult
    """
    report_path = Path(report_path)
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(header.rstrip("\n") + "\n\n", encoding="utf-8")
        output = report_path.open("ab")
    except OSError as error:
        return RunResult("not_started", detail=f"(its report couldn't be written, {type(error).__name__}: {error})")
    with output:
        result = run_process(command, time_limit_seconds, output, cwd)
    try:
        with report_path.open("a", encoding="utf-8") as report:
            report.write(f"\nResult: {result.describe()}\n")
    except OSError as error:
        health_log.warning(f"Couldn't add the result ({result.describe()}) to {report_path.name} "
                           f"({type(error).__name__}: {error})")
    return result

def run_process(command: list, time_limit_seconds: float, output, cwd: Path) -> RunResult:
    """Run a command in its own ProcessGroup, its output going to an open file; return how it ended"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    try:
        with new_group() as group:
            process = group.start(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                  stderr=subprocess.STDOUT)
            try:
                code = process.wait(timeout=time_limit_seconds)
            except subprocess.TimeoutExpired:
                return RunResult("killed", detail=f"at the {time_limit_seconds:g} s time limit",
                                 still_running=not group.stop())
            return RunResult("passed" if code == 0 else "failed", exit_code=code)
    except OSError as error:
        return RunResult("not_started", detail=f"({type(error).__name__}: {error})")

class ProcessGroup:
    """One job's process and everything it starts, so nothing outlives the job; each system has its own kind"""

    def __init__(self):
        self.process = None

    def __enter__(self):
        return self

    def __exit__(self, *error):
        """End whatever the job left running"""
        if self.process is not None and not self.stop():
            health_log.error(f"A process job {self.process.args} started is still running after it was stopped")
        self.close()

    def start(self, command: list, **options) -> subprocess.Popen:
        """Start the command in the group and return its process; raise OSError when it can't be"""
        raise NotImplementedError

    def running(self) -> bool:
        """Return whether any process of the group is still running"""
        raise NotImplementedError

    def end(self):
        """Tell every process of the group to end at once"""
        raise NotImplementedError

    def close(self):
        """Let go of the group"""

    def stop(self) -> bool:
        """End every process in the group; return whether all ended within KILL_WAIT_SECONDS; never raises"""
        deadline = time.monotonic() + KILL_WAIT_SECONDS
        try:
            while self.running():
                if time.monotonic() > deadline:
                    return False
                self.end()
                time.sleep(KILL_CHECK_SECONDS)
            return True
        except OSError as error:
            health_log.error(f"Couldn't stop a job's processes ({type(error).__name__}: {error})")
            return False

class PosixGroup(ProcessGroup):
    """A process group on Linux or macOS: it ends with the job, but not when the scheduler itself is killed"""

    def start(self, command: list, **options) -> subprocess.Popen:
        self.process = subprocess.Popen(command, start_new_session=True, **options)
        return self.process

    def running(self) -> bool:
        self.process.poll()
        try:
            os.killpg(self.process.pid, 0)
            return True
        except ProcessLookupError:
            return False

    def end(self):
        os.killpg(self.process.pid, signal.SIGKILL)

class JobLimits(ctypes.Structure):
    """Windows' JOBOBJECT_EXTENDED_LIMIT_INFORMATION, flat: only flags is set"""
    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", ctypes.c_uint32),
                ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
                ("active_limit", ctypes.c_uint32), ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32),
                ("scheduling", ctypes.c_uint32), ("io_counters", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

class JobAccounting(ctypes.Structure):
    """Windows' JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: only active is read"""
    _fields_ = [("times", ctypes.c_int64 * 4), ("page_faults", ctypes.c_uint32), ("total", ctypes.c_uint32),
                ("active", ctypes.c_uint32), ("terminated", ctypes.c_uint32)]

class WindowsGroup(ProcessGroup):
    """A Windows job object: it ends with the job, and Windows ends it when the scheduler itself is killed"""
    CREATE_SUSPENDED = 0x4
    KILL_ON_CLOSE = 0x2000
    LIMITS = 9
    ACCOUNTING = 1
    ASSIGN_ACCESS = 0x0101

    def __init__(self):
        super().__init__()
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, number, pointer = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p
        for name, result, arguments in (("CreateJobObjectW", handle, [pointer, ctypes.c_wchar_p]),
                                        ("SetInformationJobObject", number, [handle, ctypes.c_int, pointer, number]),
                                        ("QueryInformationJobObject", number,
                                         [handle, ctypes.c_int, pointer, number, pointer]),
                                        ("OpenProcess", handle, [number, number, number]),
                                        ("AssignProcessToJobObject", number, [handle, handle]),
                                        ("TerminateJobObject", number, [handle, number]),
                                        ("CloseHandle", number, [handle])):
            function = getattr(self.api, name)
            function.restype, function.argtypes = result, arguments
        self.handle = self.check(self.api.CreateJobObjectW(None, None))
        limits = JobLimits(flags=self.KILL_ON_CLOSE)
        try:
            self.check(self.api.SetInformationJobObject(self.handle, self.LIMITS, ctypes.byref(limits),
                                                        ctypes.sizeof(limits)))
        except OSError:
            self.close()
            raise

    def check(self, answer):
        """Return a Windows call's answer; raise its error as OSError when it failed"""
        if not answer:
            raise ctypes.WinError(ctypes.get_last_error())
        return answer

    def start(self, command: list, **options) -> subprocess.Popen:
        """Start the command held still, put it in the job, then let it run, so nothing it starts is outside the job"""
        process = subprocess.Popen(command, creationflags=self.CREATE_SUSPENDED, **options)
        try:
            self.add(process.pid)
            psutil.Process(process.pid).resume()
        except (OSError, psutil.Error) as error:
            process.kill()
            raise OSError(f"couldn't be put in its Windows job: {type(error).__name__}: {error}") from error
        self.process = process
        return process

    def add(self, pid: int):
        """Put a process in the job; what it starts from now on is in it too"""
        process = self.check(self.api.OpenProcess(self.ASSIGN_ACCESS, False, pid))
        try:
            self.check(self.api.AssignProcessToJobObject(self.handle, process))
        finally:
            self.api.CloseHandle(process)

    def running(self) -> bool:
        counts = JobAccounting()
        self.check(self.api.QueryInformationJobObject(self.handle, self.ACCOUNTING, ctypes.byref(counts),
                                                      ctypes.sizeof(counts), None))
        return counts.active > 0

    def end(self):
        self.check(self.api.TerminateJobObject(self.handle, 1))

    def close(self):
        """Let go of the job; Windows then ends whatever still runs in it"""
        self.api.CloseHandle(self.handle)

def new_group(system: str = os.name) -> ProcessGroup:
    """Return an empty group of the kind this system has"""
    return WindowsGroup() if system == "nt" else PosixGroup()
