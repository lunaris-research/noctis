"""
tickets.py
One GitHub ticket per failing job, in the repository this clone came from
"""

#Standard Library
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

#Third Party Libraries
import requests

#Local Imports
from logger import health_log, redact

REPO_DIR = Path(__file__).resolve().parents[2]
GITHUB_API = "https://api.github.com"
GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z")
GITHUB_TIMEOUT_SECONDS = 20
GITHUB_PAGE_SIZE = 100
GITHUB_MAX_PAGES = 10
GIT_TIMEOUT_SECONDS = 15

@dataclass(frozen=True)
class Ticket:
    """What happened to a job's ticket: opened or commented, and its number"""
    action: str
    number: int

class TicketRefused(Exception):
    """GitHub answered a ticket request with an error status"""

class GitHubTickets:
    """Opens one GitHub ticket per failing job, or comments on the job's ticket while it's open"""

    def __init__(self, token: str, repo: str, *, request=requests.request):
        self.repo = repo
        self.request = request
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "noctis-scheduler"}

    def report(self, job_name: str, body: str) -> Ticket:
        """Comment on the job's open ticket, or open one; secrets are masked first

        Parameters:
            job_name (str): The job, which titles its ticket
            body (str): The text of a new ticket or a comment

        Returns:
            What happened, as a Ticket

        Raises:
            What kept it from being made: GitHub out of reach, a refusal or an unreadable answer
        """
        title = f"Scheduler: job {job_name} failed"
        body = redact(body)
        number = self.find_open(title)
        if number is None:
            answer = self.send("POST", f"/repos/{self.repo}/issues", json={"title": title, "body": body})
            return Ticket("opened", int(answer["number"]))
        self.send("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body})
        return Ticket("commented", number)

    def find_open(self, title: str) -> int | None:
        """Return the number of the open ticket (not pull request) with this title, None if there is none"""
        for page in range(1, GITHUB_MAX_PAGES + 1):
            found = self.send("GET", f"/repos/{self.repo}/issues",
                              params={"state": "open", "per_page": GITHUB_PAGE_SIZE, "page": page})
            if not isinstance(found, list):
                raise ValueError(f"the open tickets came back as {type(found).__name__}, not a list")
            for item in found:
                if item["title"] == title and "pull_request" not in item:
                    return int(item["number"])
            if len(found) < GITHUB_PAGE_SIZE:
                return None
        return None

    def send(self, method: str, path: str, **kwargs):
        """Send one request and return its JSON; raise TicketRefused unless GitHub says it worked"""
        answer = self.request(method, f"{GITHUB_API}{path}", headers=self.headers, timeout=GITHUB_TIMEOUT_SECONDS,
                              **kwargs)
        if not 200 <= answer.status_code < 300:
            raise TicketRefused(f"GitHub answered {answer.status_code} to {method} {path}")
        return answer.json()

def repo_from_remote(url: str) -> str | None:
    """Return "owner/repo" from a GitHub remote address (HTTPS or SSH), None for anything else"""
    found = GITHUB_REMOTE.search(url.strip())
    return found["repo"] if found else None

def read_github_repo() -> str | None:
    """Return "owner/repo" of this clone's origin remote on GitHub; None, logging why, when it can't be read"""
    try:
        answer = subprocess.run(["git", "remote", "get-url", "origin"], cwd=REPO_DIR, capture_output=True, text=True,
                                timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        health_log.warning(f"Couldn't ask git for the GitHub repository ({type(error).__name__}: {error})")
        return None
    if answer.returncode != 0:
        health_log.warning(f"git couldn't give the GitHub repository (exit code {answer.returncode}): "
                           f"{(answer.stderr or '').strip()}")
        return None
    repo = repo_from_remote(answer.stdout)
    if repo is None:
        health_log.warning("The remote named origin isn't a GitHub repository")
    return repo

def make_github_tickets(token: str) -> GitHubTickets | None:
    """Return GitHubTickets for this repo, None when its GitHub address can't be read"""
    repo = read_github_repo()
    return GitHubTickets(token, repo) if repo else None
