"""
test_no_plan_references.py
Unit tests that no plan reference (task, decision or phase ID) is left in the code, the scripts, the SQL or the docs
"""

#Standard Library
from pathlib import Path
import re

#Third Party Libraries
import pytest

ROOT = Path(__file__).resolve().parents[2]
ROOT_FILES = ("README.md", "CONTRIBUTING.md", "pyproject.toml")
PREFIXES = ("ML", "AUD", "EXE", "DB", "MON", "APP", "BUG", "STR", "RISK", "DATA", "SEC", "TEST", "WL", "CFG", "OPT",
            "DOC", "BT", "PBI")
PLAN_IDS = r"(?:[AE][1-3]|R[12]|D(?:1[0-2]|[1-9])|T(?:1[0-3]|[1-9]))"
DOC_REFERENCE = re.compile(rf"\b(?:{'|'.join(PREFIXES)})-\d+"
                           r"|\bORD-PROBE\b"
                           r"|\b[A-Z]-\d+\b"
                           r"|\bdef test_(?:\w+_)?[adert]\d{1,2}_"
                           r"|\b\d\.\d+[a-z]? [DT]\d+\b"
                           r"|\b\d\.\d[a-d]\b"
                           rf"|\b{PLAN_IDS}\b(?! (?:score|bars?|candles?))"
                           rf"|\b(?:{'|'.join(PREFIXES)}) tickets?\b"
                           r"|(?i:\bphases? \d|\bdecisions? \d|\bredesign plan\b|\bthe ticket\b|\bPR #\d)")
REFERENCE = re.compile(rf"{DOC_REFERENCE.pattern}|(?i:\bsteps? \d)")

def scanned_files(root: Path = ROOT) -> list:
    """Return the Python under src/ and tests/ (except this file), the scripts, the SQL, the root docs and docs/"""
    scripts = [path for pattern in ("*.py", "*.ps1") for path in sorted((root / "scripts").rglob(pattern))
               if "reports" not in path.relative_to(root / "scripts").parts]
    docs = [path for path in sorted((root / "docs").rglob("*.md"))
            if "personal" not in path.relative_to(root / "docs").parts]
    files = [*sorted((root / "src").rglob("*.py")), *sorted((root / "tests").rglob("*.py")), *scripts,
             *sorted((root / "sql").rglob("*.sql")), *(root / name for name in ROOT_FILES), *docs]
    return [path for path in files if path.resolve() != Path(__file__).resolve()]

def references(path: Path, root: Path = ROOT) -> list:
    """Return "file:line: reference" for each plan reference in one file; a doc under docs/ may number its own steps"""
    name = path.relative_to(root).as_posix()
    pattern = DOC_REFERENCE if name.startswith("docs/") else REFERENCE
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        found += [f"{name}:{number}: {match.group()}" for match in pattern.finditer(line)]
    return found

@pytest.mark.parametrize("text", ["(MON-13, 6.5b D6)", "DB-20", "BT-3", "PBI-2", "(ORD-PROBE)", "6.6 D4", "6.2a T1",
                                  "(D10)", "D10's path", "E1 saves the row", "as in R1 / R2", "A2 checks shares", "D12",
                                  "T13", "ticket E2-1", "decision 6's race", "A1 decisions 2, 4", "Phase 5",
                                  "Phases 2-3", "the redesign plan", "(L-2)", "M-2", "(6.5b, failure checklist 1)",
                                  "(6.7c)", "finished in 6.5b", "come with the OPT tickets", "as the ticket lists them",
                                  "step 3", "Step 6a", "PR #38", "def test_e2_skip_codes_are_seeded(",
                                  "def test_sell_from_e3_uses_the_orders_exit_reason("])
def test_reference_matches(text):
    """Match every form a plan reference takes"""
    assert REFERENCE.search(text)

@pytest.mark.parametrize("text", ["New York is UTC-5", "UTF-8", "buy-ABC-150000", "the plan's data calls",
                                  'VERSION = "1.0.0"', "2026-11-03T14:30:00", "1Day", "waits 6.5 seconds",
                                  "Cycle took 4.21s", "waits 1.5s", "SCREEN_FAILED_SHARE_ALERT (0.5)",
                                  "a redesign of the checks", "METADATA-1", "an E2E test", "YYYY-MM-DD",
                                  "def test_e2e_flow(", "a STOP-LIMIT order", "IEX-SIP", "NOT-NULL", "R2 score",
                                  "D1 bars", "A4 paper", "E5", "T0", "D13", "R3"])
def test_ordinary_text_does_not_match(text):
    """Leave time zones, encodings, test data, versions, timestamps, durations and order types alone"""
    assert not REFERENCE.search(text)

def test_scans_every_kind_of_file():
    """Scan Python in src/ and tests/, the scripts, SQL, the root docs and docs/, but not this file"""
    files = scanned_files()
    assert any(path.is_relative_to(ROOT / "src") for path in files)
    assert any(path.is_relative_to(ROOT / "tests") for path in files)
    assert ROOT / "scripts" / "tools" / "paper_helpers.py" in files
    assert ROOT / "scripts" / "tools" / "update_azure_sql_firewall.ps1" in files
    assert any(path.suffix == ".sql" for path in files)
    assert all((ROOT / name).is_file() and ROOT / name in files for name in ROOT_FILES)
    assert ROOT / "docs" / "code_style.md" in files
    assert ROOT / "docs" / "guides" / "engine.md" in files
    assert Path(__file__).resolve() not in [path.resolve() for path in files]

def test_references_names_the_file_line_and_reference(tmp_path):
    """Return each reference a file holds as "file:line: reference", read from the file itself"""
    path = tmp_path / "module.py"
    path.write_text('"""\nmodule.py\nThe watch (MON-13)\n"""\n', encoding="utf-8")
    assert references(path, root=tmp_path) == ["module.py:3: MON-13"]

def test_scans_scripts_but_not_their_reports(tmp_path):
    """Scan Python and PowerShell under scripts/, in subfolders too, but nothing under scripts/reports/"""
    for name in ("src/a.py", "tests/b.py", "sql/c.sql", *ROOT_FILES, "scripts/tools/d.py", "scripts/tools/e.ps1",
                 "scripts/reports/f.py", "scripts/tools/g.txt"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")

    scripts = [path for path in scanned_files(tmp_path) if path.is_relative_to(tmp_path / "scripts")]

    assert scripts == [tmp_path / "scripts" / "tools" / "d.py", tmp_path / "scripts" / "tools" / "e.ps1"]

def test_doc_steps_are_not_references(tmp_path):
    """Let a doc number its own steps, but still find every other reference in it"""
    path = tmp_path / "docs" / "guides" / "a.md"
    path.parent.mkdir(parents=True)
    path.write_text("### Step 2: check the prices\nIf step 1 fails (MON-13)\n", encoding="utf-8")

    assert references(path, root=tmp_path) == ["docs/guides/a.md:2: MON-13"]

def test_code_steps_are_references(tmp_path):
    """Find a step number outside docs/"""
    path = tmp_path / "module.py"
    path.write_text("# step 3 of the plan\n", encoding="utf-8")

    assert references(path, root=tmp_path) == ["module.py:1: step 3"]

def test_scans_docs_but_not_personal_docs(tmp_path):
    """Scan Markdown under docs/, in subfolders too, but nothing under docs/personal/"""
    for name in (*ROOT_FILES, "docs/a.md", "docs/guides/b.md", "docs/personal/c.md", "docs/d.txt"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")

    docs = [path for path in scanned_files(tmp_path) if path.is_relative_to(tmp_path / "docs")]

    assert docs == [tmp_path / "docs" / "a.md", tmp_path / "docs" / "guides" / "b.md"]

def test_no_plan_references():
    """Find no plan reference in any scanned file"""
    found = [reference for path in scanned_files() for reference in references(path)]
    assert not found, f"{len(found)} plan references:\n" + "\n".join(found)
