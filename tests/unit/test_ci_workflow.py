"""
test_ci_workflow.py
Unit tests that the GitHub Actions workflow runs the unit tests, the secret scan and the dependency audit on every
push and pull request, with the same tool versions as the local checks, and that no check can pass without running
"""

#Standard Library
from pathlib import Path
import re

#Third Party Libraries
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PRE_COMMIT = ROOT / ".pre-commit-config.yaml"
REQUIREMENTS = ROOT / "requirements.txt"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
JOBS = {"unit-tests", "gitleaks", "pip-audit"}
SKIP_KEYS = {"if", "continue-on-error", "shell"}
INSTALL = re.compile(r"(python -m )?pip install -r requirements\.txt")
UNIT_TESTS = re.compile(r"(python -m )?pytest tests/unit( -q)?")
CHECKSUM = 'echo "${GITLEAKS_SHA256}  ${archive}" | sha256sum --check'
UNPACK = 'tar -xzf "$archive" gitleaks'
SCAN = "./gitleaks git --redact --no-banner --exit-code 1 ."
PIP_AUDIT_INSTALL = "pip install \"$(grep '^pip-audit==' requirements.txt)\""
PIP_AUDIT = re.compile(r"pip-audit -r requirements\.txt( --ignore-vuln CVE-\d{4}-\d+)*")
IGNORED = re.compile(r"--ignore-vuln[ =](\S+)")

@pytest.fixture(scope="module")
def workflow() -> dict:
    """Parse the workflow file"""
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

def steps(workflow: dict, job: str) -> list[dict]:
    """Return one job's steps"""
    return workflow["jobs"][job]["steps"]

def run_lines(workflow: dict, job: str) -> list[str]:
    """Return every shell line one job runs, in order"""
    return [line.strip() for step in steps(workflow, job) for line in step.get("run", "").splitlines()]

def gitleaks_rev() -> str:
    """Return the gitleaks version the pre-commit hook uses, without the v"""
    config = yaml.safe_load(PRE_COMMIT.read_text(encoding="utf-8"))
    repo = next(repo for repo in config["repos"] if repo["repo"].endswith("/gitleaks"))
    return repo["rev"].removeprefix("v")

def test_runs_on_every_push_and_pull_request(workflow):
    """Start on every push and pull request, with no branch or path filter"""
    triggers = workflow.get("on", workflow.get(True))    #YAML 1.1 reads a bare `on` key as True

    assert {"push", "pull_request"} <= set(triggers)
    assert not triggers["push"] and not triggers["pull_request"]

def test_has_a_job_per_check(workflow):
    """Give each check its own job, so a failure names the check"""
    assert JOBS <= set(workflow["jobs"])

def test_no_job_or_step_can_be_skipped_or_ignored(workflow):
    """Refuse a condition, an ignored failure or a changed shell on any job or step"""
    for name, job in workflow["jobs"].items():
        assert not SKIP_KEYS & set(job), f"job {name} sets {SKIP_KEYS & set(job)}"
        for step in job["steps"]:
            assert not SKIP_KEYS & set(step), f"a step in {name} sets {SKIP_KEYS & set(step)}"

def test_no_run_line_hides_a_failure(workflow):
    """Refuse a shell line that turns off stop-on-error or swallows a failed command"""
    for name in workflow["jobs"]:
        for line in run_lines(workflow, name):
            assert "||" not in line and not line.startswith("set +e"), f"{name}: {line}"

def test_token_can_only_read(workflow):
    """Limit the workflow's token to reading the repo, with no job widening it"""
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert "permissions" not in job, f"job {name} sets its own permissions"

def test_actions_are_pinned_to_a_commit(workflow):
    """Pin every action to a commit, which a moved tag can't change"""
    used = [step["uses"] for job in workflow["jobs"] for step in steps(workflow, job) if "uses" in step]

    assert used
    for action in used:
        assert COMMIT_SHA.fullmatch(action.partition("@")[2]), f"{action} is not pinned to a commit"

def test_unit_tests_install_the_requirements_and_run(workflow):
    """Run the whole unit suite on the pinned requirements"""
    lines = run_lines(workflow, "unit-tests")

    assert any(INSTALL.fullmatch(line) for line in lines)
    assert any(UNIT_TESTS.fullmatch(line) for line in lines)

def test_gitleaks_matches_the_pre_commit_version(workflow):
    """Use the pre-commit hook's gitleaks version, with a fixed checksum for its download"""
    env = workflow["jobs"]["gitleaks"]["env"]

    assert str(env["GITLEAKS_VERSION"]) == gitleaks_rev()
    assert re.fullmatch(r"[0-9a-f]{64}", str(env["GITLEAKS_SHA256"]))

def test_gitleaks_download_is_checked_before_unpacking(workflow):
    """Check the download's checksum before the archive is unpacked"""
    lines = run_lines(workflow, "gitleaks")

    assert CHECKSUM in lines and UNPACK in lines
    assert lines.index(CHECKSUM) < lines.index(UNPACK)

def test_gitleaks_scans_all_history(workflow):
    """Scan every commit and fail the job on a finding"""
    gitleaks_steps = steps(workflow, "gitleaks")
    checkout = next(step for step in gitleaks_steps if step.get("uses", "").startswith("actions/checkout@"))

    assert checkout["with"]["fetch-depth"] == 0
    assert SCAN in run_lines(workflow, "gitleaks")

def test_pip_audit_installs_the_pinned_version(workflow):
    """Install the pip-audit version pinned in requirements.txt"""
    assert re.search(r"^pip-audit==\d+\.\d+\.\d+$", REQUIREMENTS.read_text(encoding="utf-8"), re.MULTILINE)
    assert PIP_AUDIT_INSTALL in run_lines(workflow, "pip-audit")

def test_pip_audit_audits_the_requirements_with_their_dependencies(workflow):
    """Audit requirements.txt with every dependency, skipping only named CVEs"""
    assert any(PIP_AUDIT.fullmatch(line) for line in run_lines(workflow, "pip-audit"))

def test_every_ignored_vulnerability_says_why(workflow):
    """Require a comment naming each ignored vulnerability, so none is skipped without a reason"""
    ignored = IGNORED.findall(" ".join(run_lines(workflow, "pip-audit")))
    comments = [line for line in WORKFLOW.read_text(encoding="utf-8").splitlines() if line.strip().startswith("#")]

    for vuln in ignored:
        assert any(vuln in line for line in comments), f"{vuln} is ignored without a comment"
