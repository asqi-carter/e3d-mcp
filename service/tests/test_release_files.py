"""Release files exist and say what PRD 0015 task 2 requires."""
from __future__ import annotations

import re
from pathlib import Path

from service.tests.test_clean_room import internal_name_hits
from service.tests.test_contract import EXPECTED_TOOLS

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM_TOOLS = [
    "enumerate_document", "get_property", "get_scripts",
    "run_scripted_tests", "create_c_sharp_project", "modify_source_within_project",
]
FILES = ["LICENSE", "NOTICE", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md"]


def _text(name: str) -> str:
    """Return the text of a root file."""
    return (ROOT / name).read_text(encoding="utf-8")


def test_release_files_exist() -> None:
    """The five release files exist and are not empty."""
    for name in FILES:
        assert (ROOT / name).is_file(), name
        assert _text(name).strip(), name


def test_license_is_mit_with_disclaimer() -> None:
    """LICENSE is MIT for ASQI and carries the disclaimer of affiliation."""
    text = _text("LICENSE")
    assert text.startswith("MIT License")
    assert "Copyright (c) 2026 ASQI" in text
    assert "DISCLAIMER OF AFFILIATION" in text
    for word in ("Rockwell Automation, Inc.", "Emulate3D", "FactoryTalk", "not redistributed"):
        assert word in text, word


def test_notice_names_rockwell_emulate3d_and_nvidia() -> None:
    """NOTICE names Rockwell Automation, Emulate3D and NVIDIA Omniverse and points to LICENSE."""
    text = _text("NOTICE")
    assert text.startswith("e3d-mcp")
    for word in ("Rockwell Automation", "Emulate3D", "FactoryTalk", "NVIDIA", "Omniverse", "LICENSE"):
        assert word in text, word


def test_readme_names_every_tool_and_no_scaffold() -> None:
    """README names the 15 e3d_* tools and the six upstream tools, and drops "scaffold"."""
    text = _text("README.md")
    assert len(EXPECTED_TOOLS) == 15
    for tool in EXPECTED_TOOLS + UPSTREAM_TOOLS:
        assert f"`{tool}`" in text, tool
    assert "scaffold" not in text.lower()


def test_pyproject_release_metadata() -> None:
    """pyproject.toml is 0.1.0, MIT and reads README.md."""
    text = _text("pyproject.toml")
    assert re.search(r'^version\s*=\s*"0\.1\.0"', text, re.M)
    assert re.search(r'^license\s*=.*MIT', text, re.M)
    assert re.search(r'^readme\s*=\s*"README\.md"', text, re.M)


def test_changelog_shape() -> None:
    """CHANGELOG has [Unreleased] before [0.1.0], and the 0.1.0 heading carries the release date."""
    text = _text("CHANGELOG.md")
    assert 0 <= text.index("## [Unreleased]") < text.index("## [0.1.0]")
    assert "## [0.1.0] - 2026-11-25" in text


def test_release_notes_have_no_internal_ids() -> None:
    """README and CHANGELOG carry no PRD numbers or finding ids, and [Unreleased] has no bullets."""
    for name in ("README.md", "CHANGELOG.md"):
        assert not re.search(r"PRD \d", _text(name)), name
    changelog = _text("CHANGELOG.md")
    assert not re.search(r"E\d{1,2}:", changelog)
    unreleased = changelog.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    assert not re.search(r"^\s*[-*] ", unreleased, re.M)


def test_security_and_contributing_key_points() -> None:
    """SECURITY and CONTRIBUTING cover the points the PRD lists."""
    sec = _text("SECURITY.md")
    for word in ("document_reset", "mcp-base", "audit.jsonl", "E3D_TOKEN", "target_not_emulator", "private"):
        assert word in sec, word
    con = _text("CONTRIBUTING.md")
    for word in ("make test", "ci/validate-win.ps1", "REVIEW", ".localfeed/ref"):
        assert word in con, word


def test_no_internal_names_in_release_files() -> None:
    """The release files carry no LAN addresses, internal host names or user names."""
    for name in FILES + ["README.md"]:
        hits = internal_name_hits(_text(name))
        assert not hits, (name, hits)


def test_readme_lists_every_error_code() -> None:
    """README's "## Error codes" section lists every code in ERROR_CODES, in the order errors.py defines them (PRD 0033)."""
    from service.errors import ERROR_CODES

    text = _text("README.md")
    section = text.split("## Error codes", 1)[1].split("\n## ", 1)[0]
    listed = re.findall(r"^- `([a-z_]+)`", section, re.M)
    assert set(listed) == set(ERROR_CODES)
    assert len(listed) == len(ERROR_CODES)
    assert "forbidden_upstream_tool" in listed
    # ERROR_CODES is a frozenset (no order of its own): the order is that of the literal in errors.py.
    src = (ROOT / "service" / "errors.py").read_text(encoding="utf-8")
    literal = src[src.index("ERROR_CODES"):src.index("}\n)")]
    assert listed == re.findall(r'^\s+"([a-z_]+)",', literal, re.M)


def test_readme_links_pid_source() -> None:
    """README, the skill and the fixture README name the P&ID to Knowledge Graph source and its MIT licence."""
    url = "https://github.com/ScottDuncanAI/PID-to-Knowledge-Graph"
    paths = [
        ROOT / "README.md",
        ROOT / "skills" / "e3d-build-from-pid" / "SKILL.md",
        ROOT / "service" / "tests" / "fixtures" / "pid" / "README.md",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert url in text, path.name
        assert "Scott Duncan" in text and "MIT" in text, path.name
    assert "docs/" not in _text("README.md")
    notice = _text("NOTICE")
    assert "Third-party dependencies" in notice
    for word in ("mcp (MIT)", "httpx (BSD-3-Clause)", "pytest (MIT)", "PyYAML (MIT)", "usd-core", "Tomorrow Open Source"):
        assert word in notice, word


def test_shipped_text_names_no_internal_ci_server() -> None:
    """The shipped text never names the internal CI server (case-insensitive; the name is built from a reversed string)."""
    name = "aetig"[::-1]
    pattern = re.compile(re.escape(name), re.I)
    names = ["README.md", "CHANGELOG.md", "CONTRIBUTING.md", "NOTICE", "SECURITY.md", "ci/README.md",
             "agent/README.md", "bridge/README.md", "skills/README.md"]
    for name_ in names:
        assert not pattern.search(_text(name_)), name_
    for path in sorted((ROOT / "skills").rglob("*.md")) + sorted((ROOT / "evals").rglob("*")):
        if path.is_file():
            assert not pattern.search(path.read_text(encoding="utf-8", errors="ignore")), str(path)
    for text_name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "ci/README.md"):
        assert "docs/" not in _text(text_name), text_name


def test_public_tests_read_only_shipped_paths() -> None:
    """No public test reads the docs tree, the CI workflow dir or the spec; those tests live in service/tests/internal/ (PRD 0033)."""
    # built from pieces so this file does not match itself
    banned = ['"docs" / ' + '"spec"', '"docs" / ' + '"prd"', "docs" + "/spec", "docs" + "/prd", "." + "gitea"]
    tests_dir = ROOT / "service" / "tests"
    for path in sorted(tests_dir.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in banned:
            assert needle not in text, (path.name, needle)
