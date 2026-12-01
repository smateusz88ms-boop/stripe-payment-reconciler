"""Keeps the README's failure-mode table honest: every test it cites must exist."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "tests"


def _failure_mode_table_refs() -> list[str]:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Failure modes handled", 1)[1].split("\n## ", 1)[0]
    refs: list[str] = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 3 or cells[2] in ("Test", "---"):
            continue
        refs.extend(re.findall(r"`([^`]+)`", cells[2]))
    return refs


def _defined_test_functions() -> set[str]:
    names: set[str] = set()
    for path in TESTS_DIR.rglob("test_*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test_"
            ):
                names.add(node.name)
    return names


def test_readme_table_is_parsed() -> None:
    assert len(_failure_mode_table_refs()) >= 10


def test_every_test_cited_in_readme_exists() -> None:
    defined = _defined_test_functions()
    missing = []
    for ref in _failure_mode_table_refs():
        if ref.endswith(".py"):
            if not list(TESTS_DIR.rglob(ref)):
                missing.append(ref)
        elif ref not in defined:
            missing.append(ref)
    assert not missing, f"README cites tests that do not exist: {missing}"
