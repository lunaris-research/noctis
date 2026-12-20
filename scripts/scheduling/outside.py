"""
outside.py
Everything the scheduler reaches outside itself, in one place so tests can swap it
"""

#Standard Library
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
import sys
import time

#Third Party Libraries
from alpaca.trading.client import TradingClient

#Local Imports
from alpaca_client import create_alpaca_trading_client
from app import Environment, check_app_settings, configured, load_dev, utc_now
import credentials
from data import get_calendar
from notifications import configure as configure_notifications
from notifications import retry_failed, send
from scheduling.jobs_file import Job
from scheduling.processes import RunResult, run_job
from scheduling.tickets import GitHubTickets, make_github_tickets

REPO_DIR = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_DIR / "scripts" / "tools"

def run_script(job: Job, report_path: Path, header: str) -> RunResult:
    """Run a job's script from the tools folder with this Python, within the job's time limit"""
    command = [sys.executable, str(TOOLS_DIR / job.script), *job.args]
    return run_job(command, job.time_limit_minutes * 60, report_path, header, cwd=REPO_DIR)

def paper_trading_client() -> TradingClient:
    """Build the paper account's trading client from the secret store, limited to the bot's share (never beside it)"""
    settings, _ = check_app_settings(configured(), environment="dev")
    return create_alpaca_trading_client(api_key=credentials.require("ALPACA_API_KEY_PAPER"),
                                        secret_key=credentials.require("ALPACA_SECRET_KEY_PAPER"), paper=True,
                                        max_calls=settings.trading_max_calls("bot", "paper"))

@dataclass(frozen=True)
class Outside:
    """The real environment, secrets, alerts, calendar, clock, scripts and tickets, each swappable"""
    load: Callable[[str], Environment] = load_dev
    configure_secrets: Callable[[str, str], None] = credentials.configure
    configure: Callable[..., list] = configure_notifications
    notify: Callable[[str], bool] = partial(send, "health")
    notify_critical: Callable[[str], bool] = partial(send, "critical")
    retry: Callable[[], int] = retry_failed
    get_secret: Callable[[str], str | None] = credentials.get
    trading_client: Callable[[], TradingClient] = paper_trading_client
    calendar: Callable[..., dict] = get_calendar
    clock: Callable[[], datetime] = utc_now
    sleep: Callable[[float], None] = time.sleep
    run: Callable[[Job, Path, str], RunResult] = run_script
    make_tickets: Callable[[str], GitHubTickets | None] = make_github_tickets
