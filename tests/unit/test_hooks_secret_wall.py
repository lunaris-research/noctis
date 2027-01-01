"""
test_hooks_secret_wall.py
Unit tests for the Claude Code hook that warns at session start when a secret file is readable
"""

#Standard Library
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

REPO_DIR = Path(__file__).parent.parent.parent
HOOK_PATH = REPO_DIR / ".claude" / "hooks" / "check_secret_wall.py"

SECRET_NAMES = [".env", ".env.dev", ".env.test", ".env.prod", ".claude/settings.local.json", "scripts/jobs.py",
                "scripts/tools/discord_clean.py"]
SAFE_NAMES = [".env.example", ".claude/settings.json", ".claude/reader.local.json", "scripts/scheduler.py",
              "src/app/environment.py", "docs/.env.notes"]

def load_hook():
    """Import the hook script from .claude/hooks, which isn't on the import path"""
    spec = importlib.util.spec_from_file_location("check_secret_wall", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def make_files(root: Path, names: list) -> None:
    """Create empty files under root, folders included"""
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

def run_hook(root: Path) -> subprocess.CompletedProcess:
    """Run the hook the way Claude Code does, with the project folder in CLAUDE_PROJECT_DIR"""
    environ = {**os.environ, "CLAUDE_PROJECT_DIR": str(root)}
    return subprocess.run([sys.executable, str(HOOK_PATH)], input="{}", capture_output=True, text=True,
                          env=environ, check=False)

def test_secret_files_found(tmp_path):
    """List every settings file, the local Claude settings file and the owner's two scripts, and nothing else"""
    make_files(tmp_path, SECRET_NAMES + SAFE_NAMES)

    found = load_hook().secret_files(tmp_path)

    assert sorted(path.relative_to(tmp_path).as_posix() for path in found) == sorted(SECRET_NAMES)

def test_secret_files_empty_folder(tmp_path):
    """Find nothing in a folder without secret files"""
    assert load_hook().secret_files(tmp_path) == []

def test_readable_keeps_only_files_that_open(tmp_path):
    """Keep a file that opens; drop one the opener refuses or that is gone"""
    make_files(tmp_path, [".env", ".env.dev"])
    open_path = tmp_path / ".env"
    denied_path = tmp_path / ".env.dev"
    gone_path = tmp_path / ".env.gone"

    def opener(path, mode):
        if path == denied_path:
            raise PermissionError("access denied")
        return open(path, mode)

    assert load_hook().readable([open_path, denied_path, gone_path], opener=opener) == [open_path]

def test_readable_opens_without_reading(tmp_path):
    """Open each file in binary mode and close it, never reading its contents"""
    make_files(tmp_path, [".env"])
    calls = []

    class Handle:
        def read(self, *args):
            raise AssertionError("the hook read a secret file")

        def close(self):
            calls.append("close")

    def opener(path, mode):
        calls.append(mode)
        return Handle()

    load_hook().readable([tmp_path / ".env"], opener=opener)

    assert calls == ["rb", "close"]

def test_hook_warns_when_a_secret_file_is_readable(tmp_path):
    """Print a warning for the owner and for Claude naming the readable file, never its contents"""
    make_files(tmp_path, [".env.example"])
    (tmp_path / ".env.dev").write_text("NOT_A_REAL_VALUE=abc123")

    result = run_hook(tmp_path)

    output = json.loads(result.stdout)
    assert result.returncode == 0
    assert ".env.dev" in output["systemMessage"]
    assert ".env.example" not in output["systemMessage"]
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert ".env.dev" in output["hookSpecificOutput"]["additionalContext"]
    assert "abc123" not in result.stdout

def test_hook_stays_silent_when_no_secret_file_is_readable(tmp_path):
    """Print nothing when the folder has no readable secret file"""
    make_files(tmp_path, [".env.example", "src/main.py"])

    result = run_hook(tmp_path)

    assert result.returncode == 0
    assert result.stdout == ""

def test_hook_is_registered_at_session_start():
    """Run the hook from the project settings on every session start"""
    settings = json.loads((REPO_DIR / ".claude" / "settings.json").read_text(encoding="utf-8"))

    commands = [hook["command"] for entry in settings["hooks"]["SessionStart"] for hook in entry["hooks"]]

    assert any("check_secret_wall.py" in command for command in commands)
