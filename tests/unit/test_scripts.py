"""
test_scripts.py
Unit tests that every script in scripts/tools finds the repo root and imports only what exists, read as text, never run
"""

#Standard Library
import ast
import importlib
import importlib.util
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "scripts" / "tools"
ROOT_EXPRESSION = "Path(__file__).resolve().parents[2]"
PATH_FROM_FILE = re.compile(r"Path\(__file__\)[\w.()\[\]]*")

def script_files(folder: Path = TOOLS) -> list:
    """Return every Python script in the folder"""
    return sorted(folder.glob("*.py"))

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
