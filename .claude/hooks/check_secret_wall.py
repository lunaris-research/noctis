"""
check_secret_wall.py
Claude Code SessionStart hook: warn when Claude Code can open a secret file, which means it runs as the owner or a
new secret file has no deny entry for the Claude Windows user
"""

#Standard Library
import json
import os
from pathlib import Path

SECRET_PATTERNS = [".env", ".env.*", ".claude/settings.local.json", "scripts/jobs.py",
                   "scripts/tools/discord_clean.py"]
NOT_SECRET = {".env.example"}

def secret_files(root: Path) -> list:
    """List the secret files under the project folder

    Parameters:
        root (Path): The project folder

    Returns:
        The settings files, the local Claude settings file, the private jobs file and the Discord cleanup script
        (no secret, but only the owner may use it) that exist, .env.example left out; .claude/reader.local.json holds
        no secret and read_db.py needs it
    """
    found = {path for pattern in SECRET_PATTERNS for path in root.glob(pattern) if path.is_file()}
    return sorted(path for path in found if path.name not in NOT_SECRET)

def readable(paths: list, opener=open) -> list:
    """Keep the files this process can open, closing each without reading it

    Parameters:
        paths (list): The files to try
        opener (callable): Opens a file as opener(path, mode)

    Returns:
        The files that opened; a refused or missing file is left out
    """
    opened = []
    for path in paths:
        try:
            opener(path, "rb").close()
        except OSError:
            continue
        opened.append(path)
    return opened

def main():
    """Print a warning for the owner and for Claude when a secret file is readable"""
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).parent.parent.parent)
    names = [path.relative_to(root).as_posix() for path in readable(secret_files(root))]
    if not names:
        return
    message = (f"Secret wall down: Claude Code can open {', '.join(names)}. Start Claude Code as the Claude Windows "
               "user, or deny that user read on the new file (docs/guides/claude_user.md).")
    print(json.dumps({"systemMessage": message,
                      "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))

if __name__ == "__main__":
    main()
