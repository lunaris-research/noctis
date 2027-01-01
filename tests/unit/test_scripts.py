"""
test_scripts.py
Unit tests that every script in scripts/tools finds the repo root and imports only what exists, read as text, never run
"""

#Standard Library
import ast
import importlib
import importlib.util
import inspect
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "tools"
ROOT_EXPRESSION = "Path(__file__).resolve().parents[2]"
PATH_FROM_FILE = re.compile(r"Path\(__file__\)[\w.()\[\]]*")
EXITS_REVIEWED = {"check_rate_limiter.py": "exits 1 when no call shows a remaining count",
                  "discord_check.py": "exits 1 when a post fails, 2 on a setup problem",
                  "discord_clean.py": "never scheduled; exits 1 when anything fails or is left, 2 on a setup problem",
                  "iex_freshness_check.py": "exits 1 when the order facts can't be built",
                  "paper_audit_check.py": "exits with its part's code, 1 when a check fails",
                  "paper_cycle_check.py": "exits 1 when a check fails",
                  "paper_helpers.py": "shared helpers, not a check",
                  "predeploy_check.py": "exits 1 on a problem, 3 when not fully checked, 78 when refused",
                  "risk_snapshot_check.py": "only prints; it fails by raising",
                  "screener_check.py": "exits 1 when the screen finds nothing",
                  "set_secrets.py": "never scheduled"}
"""Scripts without a full_run, whose exit code a person checked: why a failure can't exit 0"""

def is_refused(path: Path) -> bool:
    """Return whether Windows refuses this user the file, as it does Claude's user the owner's own scripts"""
    try:
        path.open("rb").close()
    except PermissionError:
        return True
    return False

def script_files(folder: Path = TOOLS) -> list:
    """Return every Python script in the folder this user may open (the owner and CI open them all)"""
    return sorted(path for path in folder.glob("*.py") if not is_refused(path))

def test_script_files_leaves_out_only_a_refused_script(tmp_path, monkeypatch):
    """Leave out the script Windows refuses and keep checking the others"""
    for name in ("open.py", "refused.py"):
        (tmp_path / name).write_text("", encoding="utf-8")
    real_open = Path.open

    def refusing_open(path, *args, **kwargs):
        if path.name == "refused.py":
            raise PermissionError("access denied")
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", refusing_open)

    files = script_files(tmp_path)

    assert files == [tmp_path / "open.py"]

def top_level_names(path: Path) -> set:
    """Return the names a script defines or imports at its top level"""
    names = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)}
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {(alias.asname or alias.name).split(".")[0] for alias in node.names}
    return names

def module_exists(name: str, folder: Path) -> bool:
    """Return whether a module is a script in the folder, or importable from src/ or the installed packages"""
    if (folder / f"{name}.py").is_file():
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False

def module_has(module: str, name: str, folder: Path) -> bool:
    """Return whether a module defines the name or holds a submodule by that name"""
    sibling = folder / f"{module}.py"
    if sibling.is_file():
        return name in top_level_names(sibling)
    return hasattr(importlib.import_module(module), name) or module_exists(f"{module}.{name}", folder)

def missing_imports(path: Path, folder: Path = TOOLS) -> list:
    """Return "file:line: name" for each module or name a script imports that doesn't exist"""
    missing = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        where = f"{path.name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            missing += [f"{where}: {alias.name}" for alias in node.names if not module_exists(alias.name, folder)]
        elif isinstance(node, ast.ImportFrom) and not module_exists(node.module, folder):
            missing.append(f"{where}: {node.module}")
        elif isinstance(node, ast.ImportFrom):
            missing += [f"{where}: {node.module}.{alias.name}" for alias in node.names
                        if not module_has(node.module, alias.name, folder)]
    return missing

def wrong_root_paths(path: Path) -> list:
    """Return each path a script builds from its own file that isn't the repo root"""
    return [found for found in PATH_FROM_FILE.findall(path.read_text(encoding="utf-8")) if found != ROOT_EXPRESSION]

def calls_to(tree, name: str) -> list:
    """Return every call to a plain function name in the tree"""
    return [node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name]

def unreported_failures(path: Path) -> list:
    """Return each way a check can fail and still exit 0: its full run or cleanup not going through paper_helpers' exits"""
    functions = {node.name: node for node in ast.parse(path.read_text(encoding="utf-8")).body
                 if isinstance(node, ast.FunctionDef)}
    main = functions.get("main", ast.Module(body=[], type_ignores=[]))
    problems = []
    if "full_run" not in functions and path.name not in EXITS_REVIEWED:
        problems.append(f"{path.name}: has no full_run, and EXITS_REVIEWED doesn't say how it reports a failure")
    exits = {id(call) for exit_call in calls_to(main, "exit_with") for call in calls_to(exit_call, "full_run")}
    if "full_run" in functions and (not exits or len(exits) < len(calls_to(main, "full_run"))):
        problems.append(f"{path.name}: main doesn't give full_run's result to exit_with")
    if calls_to(main, "flatten"):
        problems.append(f"{path.name}: main cleans up by itself instead of with exit_after_cleanup")
    return problems

def called_objects(tree, folder: Path) -> list:
    """Return (call, what it calls) for each call to a function or class the script imports from src/"""
    imported = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and is_ours(node.module, folder):
            imported |= {alias.asname or alias.name: getattr(importlib.import_module(node.module), alias.name, None)
                         for alias in node.names}
        elif isinstance(node, ast.Import):
            imported |= {alias.asname or alias.name: importlib.import_module(alias.name) for alias in node.names
                         if is_ours(alias.name, folder)}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            calls.append((node, imported.get(node.func.id)))
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            calls.append((node, getattr(imported.get(node.func.value.id), node.func.attr, None)))
    return [(call, found) for call, found in calls if callable(found)]

def is_ours(module: str, folder: Path) -> bool:
    """Return whether a module is in src/ (not a script beside this one, the standard library or a package)"""
    top = ROOT / "src" / module.split(".")[0]
    return not (folder / f"{module}.py").is_file() and (top.is_dir() or top.with_suffix(".py").is_file())

def wrong_calls(path: Path, folder: Path = TOOLS) -> list:
    """Return "file:line: why" for each call to a function from src/ whose arguments don't fit it"""
    wrong = []
    for call, found in called_objects(ast.parse(path.read_text(encoding="utf-8")), folder):
        positional = [arg for arg in call.args if not isinstance(arg, ast.Starred)]
        named = {keyword.arg: None for keyword in call.keywords if keyword.arg}
        unpacked = len(positional) < len(call.args) or len(named) < len(call.keywords)
        try:
            signature = inspect.signature(found)
        except ValueError:
            continue
        try:
            (signature.bind_partial if unpacked else signature.bind)(*positional, **named)
        except TypeError as error:
            wrong.append(f"{path.name}:{call.lineno}: {found.__name__}: {error}")
    return wrong

def test_wrong_calls_finds_a_missing_and_an_unknown_argument(tmp_path):
    """Flag a call that leaves out a needed argument or names one that doesn't exist, and accept a right one"""
    script = tmp_path / "check.py"
    script.write_text("from fills.stream import FillStream\nimport notifications\n\nFillStream(broker)\n"
                      "FillStream(broker, process='fill_stream')\nFillStream(broker, proces='x', **more)\n"
                      "notifications.send('health')\n", encoding="utf-8")

    wrong = wrong_calls(script, folder=tmp_path)

    assert [found.split(": ")[0] for found in wrong] == ["check.py:4", "check.py:6", "check.py:7"]

def test_every_script_calls_src_with_arguments_that_fit():
    """Call every function from src/ with the arguments it takes today, so a check can't crash on a changed one"""
    wrong = [found for path in script_files() for found in wrong_calls(path)]

    assert not wrong, "\n".join(wrong)

def test_unreported_failures_flags_a_script_nobody_classified(tmp_path):
    """Flag a script without a full_run until EXITS_REVIEWED says how it reports a failure"""
    script = tmp_path / "new_check.py"
    script.write_text("def main():\n    print('done')\n", encoding="utf-8")

    problems = unreported_failures(script)

    assert problems == ["new_check.py: has no full_run, and EXITS_REVIEWED doesn't say how it reports a failure"]

def test_unreported_failures_flags_a_check_with_its_own_exits(tmp_path):
    """Flag a main that drops its full run's result and one that cleans up by itself"""
    script = tmp_path / "check.py"
    script.write_text("def full_run(client):\n    return 1\n\n"
                      "def main():\n    if cleanup:\n        flatten(client)\n    else:\n"
                      "        full_run(client)\n", encoding="utf-8")

    problems = unreported_failures(script)

    assert problems == ["check.py: main doesn't give full_run's result to exit_with",
                        "check.py: main cleans up by itself instead of with exit_after_cleanup"]

def test_unreported_failures_accepts_a_check_that_uses_the_shared_exits(tmp_path):
    """Accept a main that ends in exit_with or exit_after_cleanup"""
    script = tmp_path / "check.py"
    script.write_text("def full_run(client):\n    return 1\n\n"
                      "def main():\n    if cleanup:\n        exit_after_cleanup(client)\n"
                      "    exit_with(full_run(client))\n", encoding="utf-8")

    assert unreported_failures(script) == []

def test_every_check_exits_non_zero_when_a_check_fails():
    """Exit non-zero from every check's full run and cleanup when anything failed, so the scheduler can tell"""
    problems = [found for path in script_files() for found in unreported_failures(path)]

    assert not problems, "\n".join(problems)

def test_missing_imports_finds_each_missing_module_and_name(tmp_path):
    """Name a missing module, a missing name in a real module and a missing name in a sibling script"""
    (tmp_path / "helpers.py").write_text("import os\nTICKER = 'SPY'\n\ndef connect():\n    pass\n", encoding="utf-8")
    script = tmp_path / "check.py"
    script.write_text("import json\nimport market_data_gone\nfrom os import path, nothing_here\n"
                      "from helpers import TICKER, connect, os, flatten\nfrom storage.connections import get_connection\n"
                      "from execution import place_order, no_such_name\nfrom alpaca.trading.enums import OrderSide\n",
                      encoding="utf-8")

    missing = missing_imports(script, folder=tmp_path)

    assert missing == ["check.py:2: market_data_gone", "check.py:3: os.nothing_here", "check.py:4: helpers.flatten",
                       "check.py:6: execution.no_such_name"]

def test_missing_imports_finds_a_missing_module_inside_a_function(tmp_path):
    """Check imports wherever they are, not only at the top of the script"""
    script = tmp_path / "check.py"
    script.write_text("def main():\n    from alpaca_client import api\n", encoding="utf-8")

    missing = missing_imports(script, folder=tmp_path)

    assert missing == ["check.py:2: alpaca_client.api"]

def test_wrong_root_paths_flags_any_other_path_from_the_file(tmp_path):
    """Flag parent.parent and parents[1], and accept parents[2]"""
    script = tmp_path / "check.py"
    script.write_text("A = Path(__file__).resolve().parents[2]\nB = Path(__file__).resolve().parent.parent\n"
                      "C = Path(__file__).parents[1]\n", encoding="utf-8")

    wrong = wrong_root_paths(script)

    assert wrong == ["Path(__file__).resolve().parent.parent", "Path(__file__).parents[1]"]

def test_finds_the_real_scripts():
    """Find the shared helpers and the known checks, so a moved folder can't make the checks pass empty"""
    files = script_files()

    assert TOOLS / "paper_helpers.py" in files
    assert TOOLS / "set_secrets.py" in files
    assert len(files) >= 13

def test_every_script_finds_the_repo_root():
    """Build every path from a script's own file as the repo root, two folders up"""
    wrong = {path.name: found for path in script_files() if (found := wrong_root_paths(path))}

    assert not wrong, wrong

def test_every_script_import_exists():
    """Import only modules and names that exist in src/, the installed packages or the scripts folder"""
    missing = [found for path in script_files() for found in missing_imports(path)]

    assert not missing, "\n".join(missing)
