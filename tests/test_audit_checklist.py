"""Keeps AUDIT_CHECKLIST.md honest: cited tests exist, Part B mirrors the report template."""

from __future__ import annotations

import re
from pathlib import Path

from reconciler.domain.reconcile import FindingKind
from tests.test_readme import _defined_test_functions

ROOT = Path(__file__).resolve().parent.parent
CHECKLIST = (ROOT / "AUDIT_CHECKLIST.md").read_text(encoding="utf-8")
TEMPLATE = (ROOT / "reconciler" / "templates" / "report.html").read_text(encoding="utf-8")


def _in_this_repo_paragraphs() -> list[str]:
    paragraphs = re.split(r"\n\s*\n", CHECKLIST)
    return [p for p in paragraphs if p.lstrip().startswith("**In this repo:**")]


def _template_block(name: str) -> str:
    return TEMPLATE.split(f"{{%- set {name} = {{", 1)[1].split("} -%}", 1)[0]


def _template_checks() -> list[tuple[str, str]]:
    """(kind, check name) pairs from the template's KIND map, in template order."""
    block = _template_block("KIND")
    kinds = re.findall(r'^ {2}"(\w+)": \{', block, re.MULTILINE)
    checks = re.findall(r'"check": "([^"]+)"', block)
    assert len(kinds) == len(checks)
    return list(zip(kinds, checks, strict=True))


def _template_severity_labels() -> dict[str, str]:
    return dict(
        re.findall(r'"(\w+)":\s*\{"cls": "[^"]+", "label": "([^"]+)"', _template_block("SEV"))
    )


def _part_b() -> str:
    return CHECKLIST.split("## Part B:", 1)[1].split("\n## ", 1)[0]


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def test_checklist_cites_tests() -> None:
    paragraphs = _in_this_repo_paragraphs()
    assert len(paragraphs) >= 14
    refs = [r for p in paragraphs for r in re.findall(r"`(test_\w+)`", p)]
    assert len(refs) >= 35


def test_every_test_cited_in_checklist_exists() -> None:
    defined = _defined_test_functions()
    missing: list[str] = []
    for paragraph in _in_this_repo_paragraphs():
        missing += [r for r in re.findall(r"`(test_\w+)`", paragraph) if r not in defined]
        for path in re.findall(r"\]\((tests/[^)#]+)\)", paragraph):
            if not (ROOT / path).is_file():
                missing.append(path)
    assert not missing, f"AUDIT_CHECKLIST.md cites tests that do not exist: {missing}"


def test_template_checks_follow_canonical_kind_order() -> None:
    assert [kind for kind, _ in _template_checks()] == [k.value for k in FindingKind]


def test_part_b_headings_match_report_checks() -> None:
    headings = re.findall(r"^### (B\d)\. (.+)$", _part_b(), re.MULTILINE)
    assert [hid for hid, _ in headings] == [f"B{i}" for i in range(1, len(FindingKind) + 1)]
    assert [name for _, name in headings] == [check for _, check in _template_checks()]


def test_part_b_table_matches_report_checks_and_severities() -> None:
    rows = re.findall(r"^\| \[(B\d)\]\(#[^)]+\) \| ([^|]+) \| `(\w+)` \|", _part_b(), re.MULTILINE)
    labels = _template_severity_labels()
    expected = [
        (f"B{i}", check, labels[FindingKind(kind).severity.value])
        for i, (kind, check) in enumerate(_template_checks(), start=1)
    ]
    assert [(hid, name.strip(), sev) for hid, name, sev in rows] == expected


def test_internal_anchors_resolve() -> None:
    headings = re.findall(r"^#{1,6} (.+)$", CHECKLIST, re.MULTILINE)
    slugs = {_slug(h) for h in headings}
    targets = set(re.findall(r"\]\(#([^)]+)\)", CHECKLIST))
    assert targets, "expected internal links"
    assert not targets - slugs, f"broken anchors: {sorted(targets - slugs)}"
