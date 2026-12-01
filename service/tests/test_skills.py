"""Lint the bundled skills: layout, frontmatter, required sections, tool names and arguments."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Dict, List

import pytest

from service import mcp_app
from service.config import Config
from service.tests.fake_upstream import FakeUpstream
from service.tests.test_contract import EXPECTED_TOOLS

SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
EXPECTED_SKILLS = [
    "e3d-build-from-drawings",
    "e3d-build-from-parts",
    "e3d-build-from-pid",
    "e3d-record-omniverse",
    "e3d-replay-csv",
    "e3d-run-and-measure",
    "e3d-safe-documents",
    "e3d-screenshots-camera",
    "e3d-test-first",
    "e3d-troubleshoot-bridge",
]
TOKEN = re.compile(r"e3d_[a-z_]+")
CALL = re.compile(r"(e3d_[a-z]+)\(([^()]*(?:\[[^\]]*\][^()]*|\([^()]*\)[^()]*)*)\)")


def _folders() -> List[Path]:
    return sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir())


def _text(folder: Path) -> str:
    return (folder / "SKILL.md").read_text(encoding="utf-8")


def _frontmatter(text: str) -> Dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "missing YAML frontmatter"
    out: Dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


def _tool_params() -> Dict[str, set]:
    app = mcp_app.build_app(Config(), FakeUpstream())
    tools = asyncio.run(app.list_tools())
    return {t.name: set(t.inputSchema.get("properties", {})) for t in tools}


def test_expected_skills_present() -> None:
    """Exactly the ten skills exist."""
    assert [p.name for p in _folders()] == EXPECTED_SKILLS


@pytest.mark.parametrize("folder", _folders(), ids=lambda p: p.name)
def test_frontmatter_name_and_description(folder: Path) -> None:
    """Frontmatter name equals the folder and the description ends with a Use when sentence."""
    fm = _frontmatter(_text(folder))
    assert fm.get("name") == folder.name
    desc = fm.get("description", "")
    assert "Use when" in desc
    assert desc.endswith("."), "description should end with a full stop"


@pytest.mark.parametrize("folder", _folders(), ids=lambda p: p.name)
def test_sections(folder: Path) -> None:
    """Each skill has a title, numbered steps, Gotchas and Verify, in that order."""
    body = _text(folder).split("\n---\n", 1)[1]
    assert re.search(r"^# \S", body, re.M), "missing title"
    assert re.search(r"^1\. ", body, re.M), "missing numbered steps"
    gotchas = body.find("\n## Gotchas")
    verify = body.find("\n## Verify")
    assert gotchas != -1 and verify != -1 and gotchas < verify
    assert re.search(r"^- \[ \] ", body[verify:], re.M), "Verify needs a checklist"


@pytest.mark.parametrize("folder", _folders(), ids=lambda p: p.name)
def test_tool_names_exist(folder: Path) -> None:
    """Every e3d_* token is a registered tool."""
    for token in set(TOKEN.findall(_text(folder))):
        assert token in EXPECTED_TOOLS, f"{folder.name}: unknown tool {token}"


@pytest.mark.parametrize("folder", _folders(), ids=lambda p: p.name)
def test_call_arguments_exist(folder: Path) -> None:
    """Every keyword argument in a tool(...) example is a parameter of that tool."""
    params = _tool_params()
    for tool, args in CALL.findall(_text(folder)):
        if tool not in params:
            continue
        for name in re.findall(r"(?:^|[,\s])([a-z_]+)=", args):
            assert name in params[tool], f"{folder.name}: {tool} has no argument {name}"


@pytest.mark.parametrize("folder", _folders(), ids=lambda p: p.name)
def test_document_reset_only_as_prohibition(folder: Path) -> None:
    """document_reset appears only on a line that says never to call it (or that the service refuses it)."""
    for line in _text(folder).splitlines():
        if "document_reset" in line:
            assert re.search(r"[Nn]ever|not|refuses", line), f"{folder.name}: {line}"


def test_test_first_says_scripted_tests_not_exposed() -> None:
    """test-first states that run_scripted_tests is not exposed as a tool."""
    text = _text(SKILLS_DIR / "e3d-test-first")
    assert "run_scripted_tests" in text and "not exposed as a tool" in text


def test_safe_documents_covers_gate_and_save_copy() -> None:
    """safe-documents names the gate, save_copy to clear it, and the refused new."""
    text = _text(SKILLS_DIR / "e3d-safe-documents")
    for needle in ("unsaved_ai_changes", "save_copy", "mcp-base", "`new` is always refused"):
        assert needle in text


def test_readme_has_one_line_per_skill() -> None:
    """skills/README.md lists each skill once, on one line."""
    lines = (SKILLS_DIR / "README.md").read_text(encoding="utf-8").splitlines()
    for name in EXPECTED_SKILLS:
        assert len([ln for ln in lines if ln.startswith(f"- `{name}`")]) == 1, name
