"""Clean-room hygiene: tracked files carry no customer names, binaries or large blobs."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from service.cleanroom import (  # PRD 0022: the matchers are shared with tools/public_mirror.py
    FORBIDDEN_EXTENSIONS,
    MAX_BYTES,
    NAME_PATTERN,
    _INTERNAL_NAMES,
    _HWID_RE,
    _REPO_PATH,
    internal_name_hits,
)

ROOT = Path(__file__).resolve().parents[2]
# (repo-relative path, matched text) pairs that are allowed to match.
# PRD 0033: the design doc (never exported) names the trailers it forbids; strings are built at runtime.
_DESIGN_DOC = "/".join(["do" + "cs", "pr" + "d", "0033-public-release-scope.md"])
_TRAILER_HITS = ("yB-derohtuA-oC", "noisses-edualC")
ALLOWLIST: set[tuple[str, str]] = {
    (_DESIGN_DOC, form(t[::-1]) + ":")
    for t in _TRAILER_HITS
    for form in (str, str.lower, lambda x: "-".join(w.capitalize() for w in x.split("-")))
}


def _tracked_files() -> list[Path]:
    """Return tracked file paths from `git ls-files`, skipping when git is unavailable."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    proc = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=False
    )
    if proc.returncode != 0:
        pytest.skip("not a git work tree")
    names = [n for n in proc.stdout.decode("utf-8", "replace").split("\0") if n]
    return [ROOT / n for n in names if (ROOT / n).is_file()]


def _is_text(data: bytes) -> bool:
    """Return True when the bytes look like text (no NUL byte)."""
    return b"\0" not in data


def test_no_customer_names_in_tracked_text() -> None:
    """No tracked text file (or path) matches the customer-name pattern."""
    hits: list[str] = []
    for path in _tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if NAME_PATTERN.search(rel):
            hits.append(f"{rel} (path)")
            continue
        data = path.read_bytes()
        if _is_text(data) and NAME_PATTERN.search(data.decode("utf-8", "replace")):
            hits.append(rel)
    assert not hits, f"customer-name pattern matched in: {hits}"


def test_no_forbidden_extensions_tracked() -> None:
    """No tracked file has a forbidden binary/asset extension."""
    bad = [
        p.relative_to(ROOT).as_posix()
        for p in _tracked_files()
        if p.suffix.lower() in FORBIDDEN_EXTENSIONS
    ]
    assert not bad, f"forbidden extensions tracked: {bad}"


def test_no_tracked_file_over_1_mib() -> None:
    """No tracked file is larger than 1 MiB."""
    big = [
        p.relative_to(ROOT).as_posix()
        for p in _tracked_files()
        if p.stat().st_size > MAX_BYTES
    ]
    assert not big, f"files over 1 MiB: {big}"


def test_no_internal_names_in_tracked_files() -> None:
    """No tracked text file carries an internal host/user name, LAN IP or personal profile path."""
    reported: list[str] = []
    for path in _tracked_files():
        data = path.read_bytes()
        if not _is_text(data):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for hit in internal_name_hits(line):
                if (rel, hit) not in ALLOWLIST:
                    reported.append(f"{rel}:{lineno}: {hit}")
    assert not reported, "internal names found:\n" + "\n".join(reported)


def test_internal_name_matcher() -> None:
    """The matcher flags internal names and private IPs but not public, documentation or placeholder text."""
    names = _INTERNAL_NAMES
    positives = [f"connect to {n} for the run" for n in names]
    positives += [f"{n}-lab02 is the machine" for n in names]
    positives += [".".join(ip) for ip in (("192", "168", "1", "5"), ("10", "1", "2", "3"), ("172", "20", "0", "1"))]
    positives.append("C:" + chr(92) + "Users" + chr(92) + names[0] + chr(92) + "e3d-mcp")
    positives.append("/home/" + names[1] + "/x")
    positives.append(_REPO_PATH + "/tools")
    for text in positives:
        assert internal_name_hits(text), text
    negatives = [
        "127.0.0.1", "192.0.2.10", "10.0.19041.1", "Windows 11",
        "%USERPROFILE%" + chr(92) + "e3d-mcp",
        "C:" + chr(92) + "Users" + chr(92) + "example" + chr(92) + "e3d-mcp",
        "win-validate",
    ]
    for text in negatives:
        assert internal_name_hits(text) == [], text


def test_matcher_flags_site_name_and_personal_mail() -> None:
    """PRD 0022: the reversed site name and personal webmail addresses are hits; other mail is not."""
    site = "nattuR"[::-1]
    assert NAME_PATTERN.search(f"the {site} plant")
    mail = "someone" + "moc.liamg@"[::-1]
    assert internal_name_hits(f"contact {mail} please")
    assert internal_name_hits("contact oss@example.org please") == []


def test_scan_tree_flags_trailers_and_local_mail(tmp_path) -> None:
    """PRD 0033: trailers, the vendor mail domain and .local addresses are hits; ordinary mail is not."""
    from service.cleanroom import scan_tree

    trailer_a = "yB-derohtuA-oC"[::-1] + ": Someone"
    trailer_b = "noisses-edualC"[::-1].upper() + ": abc"
    vendor = "user@" + "moc.ciporhtna"[::-1]
    local = "user@" + "box" + "lacol."[::-1]
    for text in (trailer_a, trailer_b, trailer_a.lower(), vendor, vendor.upper(), local, local.upper(),
                 "user@sub." + "box" + "lacol."[::-1]):
        assert internal_name_hits(text), text
    for text in ("user@example.org", "see example.local docs", "user@localhost", "user@host.localdomain.example"):
        assert internal_name_hits(text) == [], text
    (tmp_path / "a.txt").write_text(f"{trailer_a}\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text(f"mail {local}\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("nothing here\n", encoding="utf-8")
    lines = scan_tree(tmp_path)
    assert any(x.startswith("a.txt: ") for x in lines)
    assert any(x.startswith("b.txt: ") for x in lines)
    assert not any(x.startswith("c.txt") for x in lines)


def test_matcher_flags_hardware_id() -> None:
    """PRD 0034: a hardware-id label followed by a 20+ character base64 run is a hit; 'REDACTED' is not."""
    label = "diWH"[::-1]  # built at runtime so this file never carries the label literally
    value = "".join(chr(ord("A") + (i * 7) % 26) for i in range(40))
    for text in (f"{label}: {value}", f"{label.lower()}={value}", f"{label.upper()} :  {value}/="):
        assert internal_name_hits(text), text
    for text in (f"{label}: REDACTED", f"{label}: {value[:19]}", "no label " + value):
        assert internal_name_hits(text) == [], text


def test_tracked_tree_has_no_hardware_id() -> None:
    """PRD 0034: no tracked text file carries a hardware-id label with a base64 value."""
    reported: list[str] = []
    for path in _tracked_files():
        data = path.read_bytes()
        if not _is_text(data):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if _HWID_RE.search(line):
                reported.append(f"{rel}:{lineno}")
    assert not reported, "hardware id found:\n" + "\n".join(reported)
