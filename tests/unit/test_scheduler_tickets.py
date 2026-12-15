"""
test_scheduler_tickets.py
Unit tests for the GitHub tickets a failed job opens or comments on, through a fake HTTP call
"""

#Standard Library
import subprocess

#Third Party Libraries
import pytest
import requests

#Local Imports
import logger
from scheduling.tickets import GitHubTickets, TicketRefused, make_github_tickets, repo_from_remote

TOKEN = "github_pat_fake_token_for_tests_only"
REPO = "owner/repo"

class FakeResponse:
    """A fake HTTP answer with a status code and a JSON body"""

    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.body = body if body is not None else []

    def json(self):
        return self.body

class FakeGitHub:
    """A fake HTTP call: keeps each request and gives the queued answers in order, raising any queued error"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

def issue(number: int, title: str, pull_request: bool = False) -> dict:
    """Return one issue as GitHub lists it"""
    found = {"number": number, "title": title}
    if pull_request:
        found["pull_request"] = {}
    return found

@pytest.mark.parametrize("url", ["https://github.com/owner/repo.git", "https://github.com/owner/repo",
                                 "git@github.com:owner/repo.git", "https://github.com/owner/repo/"])
def test_repo_from_remote_reads_owner_and_repo(url):
    """Read owner/repo from an HTTPS or SSH GitHub remote, with or without .git"""
    assert repo_from_remote(url) == "owner/repo"

@pytest.mark.parametrize("url", ["", "https://gitlab.com/owner/repo.git", "not a url"])
def test_repo_from_remote_gives_none_for_anything_but_github(url):
    """Give None for an empty remote or one that isn't GitHub, so tickets turn off instead of going astray"""
    assert repo_from_remote(url) is None

def test_report_opens_a_ticket_when_the_job_has_none_open():
    """Open a new ticket titled for the job when no open ticket has its title"""
    github = FakeGitHub(FakeResponse(200, [issue(3, "Something else")]), FakeResponse(201, {"number": 7}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    ticket = tickets.report("audit", "facts")

    method, url, kwargs = github.calls[-1]
    assert (method, url) == ("POST", f"https://api.github.com/repos/{REPO}/issues")
    assert kwargs["json"] == {"title": "Scheduler: job audit failed", "body": "facts"}
    assert (ticket.action, ticket.number) == ("opened", 7)

def test_report_comments_on_the_jobs_open_ticket():
    """Comment on the job's open ticket instead of opening a second one"""
    github = FakeGitHub(FakeResponse(200, [issue(5, "Scheduler: job audit failed")]), FakeResponse(201, {"id": 1}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    ticket = tickets.report("audit", "facts again")

    method, url, kwargs = github.calls[-1]
    assert (method, url) == ("POST", f"https://api.github.com/repos/{REPO}/issues/5/comments")
    assert kwargs["json"] == {"body": "facts again"}
    assert (ticket.action, ticket.number) == ("commented", 5)

def test_report_looks_only_at_open_tickets():
    """Ask GitHub for open tickets only, so a ticket the owner closed is never commented on"""
    github = FakeGitHub(FakeResponse(200, []), FakeResponse(201, {"number": 8}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    tickets.report("audit", "facts")

    method, url, kwargs = github.calls[0]
    assert (method, url) == ("GET", f"https://api.github.com/repos/{REPO}/issues")
    assert kwargs["params"]["state"] == "open"

def test_report_ignores_a_pull_request_with_the_same_title():
    """Open a ticket even when a pull request has the job's title, since GitHub lists both"""
    github = FakeGitHub(FakeResponse(200, [issue(4, "Scheduler: job audit failed", pull_request=True)]),
                        FakeResponse(201, {"number": 9}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    ticket = tickets.report("audit", "facts")

    assert (ticket.action, ticket.number) == ("opened", 9)

def test_report_reads_every_page_of_open_tickets():
    """Find the job's ticket on a later page when the first page is full"""
    full_page = [issue(100 + n, f"Other {n}") for n in range(100)]
    github = FakeGitHub(FakeResponse(200, full_page), FakeResponse(200, [issue(6, "Scheduler: job audit failed")]),
                        FakeResponse(201, {"id": 2}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    ticket = tickets.report("audit", "facts")

    assert github.calls[1][2]["params"]["page"] == 2
    assert (ticket.action, ticket.number) == ("commented", 6)

def test_report_sends_the_token_as_a_bearer_header():
    """Send the token in the Authorization header of every request"""
    github = FakeGitHub(FakeResponse(200, []), FakeResponse(201, {"number": 8}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    tickets.report("audit", "facts")

    assert all(kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}" for _, _, kwargs in github.calls)

@pytest.mark.parametrize("answer, error, words", [
    (FakeResponse(401, {"message": "Bad credentials"}), TicketRefused, "GitHub answered 401"),
    (requests.ConnectionError("no route to host"), requests.ConnectionError, "no route to host"),
    (FakeResponse(200, {"not": "a list"}), ValueError, "not a list"),
])
def test_report_raises_when_no_ticket_was_made(answer, error, words):
    """Raise, for the day to say why once, when GitHub refuses, can't be reached or answers something unreadable"""
    tickets = GitHubTickets(TOKEN, REPO, request=FakeGitHub(answer))

    with pytest.raises(error, match=words):
        tickets.report("audit", "facts")

def test_report_masks_secrets_in_the_ticket():
    """Replace every masked secret in a ticket's text before it leaves, since the repo is public"""
    logger.mask("secret-value-1234567890")
    github = FakeGitHub(FakeResponse(200, []), FakeResponse(201, {"number": 8}))
    tickets = GitHubTickets(TOKEN, REPO, request=github)

    tickets.report("audit", "the key secret-value-1234567890 leaked")

    assert "secret-value-1234567890" not in github.calls[-1][2]["json"]["body"]

@pytest.mark.parametrize("answer", [OSError("no git"), subprocess.TimeoutExpired("git", 15),
                                    subprocess.CompletedProcess([], 1, stdout="", stderr="dubious ownership"),
                                    subprocess.CompletedProcess([], 0, stdout="https://gitlab.com/a/b", stderr="")])
def test_tickets_are_off_when_the_repository_cant_be_read(monkeypatch, caplog, answer):
    """Turn tickets off, logging why, when git fails or the remote isn't on GitHub"""
    def run(*args, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(subprocess, "run", run)

    tickets = make_github_tickets("fake-token")

    assert tickets is None
    assert any("GitHub" in record.getMessage() for record in caplog.records)
