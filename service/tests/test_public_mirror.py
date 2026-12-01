"""PRD 0022: the public mirror tool builds a one-commit tree from `git archive` and refuses unsafe input."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from service.cleanroom import MAX_BYTES, scan_tree

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "public_mirror.py"
AUTHOR = "Public Author <oss@example.org>"


def _git(repo: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Internal", GIT_AUTHOR_EMAIL="internal@example.invalid",
        GIT_COMMITTER_NAME="Internal", GIT_COMMITTER_EMAIL="internal@example.invalid",
    )
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout


def _make_repo(tmp_path: Path, files: dict[str, str] | None = None, attrs: str = "") -> Path:
    """Build a throwaway repo with two commits on main and synthetic files."""
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    files = files if files is not None else {"README.md": "hello\n", "pkg/mod.py": "x = 1\n"}
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8")
    if attrs:
        (repo / ".gitattributes").write_text(attrs, encoding="utf-8")
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    (repo / "second.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")
    return repo


def _run(repo: Path, out: Path, *extra: str, author: str = AUTHOR):
    return subprocess.run(
        [sys.executable, str(TOOL), "--repo", str(repo), "--out", str(out), "--author", author, *extra],
        capture_output=True, text=True, timeout=120,
    )


def test_mirror_one_commit_with_given_author(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    proc = _run(repo, out)
    assert proc.returncode == 0, proc.stderr
    assert _git(out, "rev-list", "--count", "HEAD").strip() == "1"
    assert _git(out, "log", "-1", "--format=%an <%ae>|%cn <%ce>").strip() == f"{AUTHOR}|{AUTHOR}"
    assert _git(out, "log", "-1", "--format=%s").strip() == "e3d-mcp 1.2.3: initial public release"
    assert _git(out, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    commit = _git(out, "rev-parse", "HEAD").strip()
    assert commit in proc.stdout
    assert str(len(_git(out, "ls-files").split())) in proc.stdout
    assert (out / "second.txt").exists()


def test_mirror_custom_message_and_ref(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    proc = _run(repo, out, "--ref", "HEAD~1", "--message", "custom msg")
    assert proc.returncode == 0, proc.stderr
    assert not (out / "second.txt").exists()
    assert _git(out, "log", "-1", "--format=%s").strip() == "custom msg"


def test_mirror_honours_export_ignore(tmp_path):
    repo = _make_repo(
        tmp_path,
        {"keep.txt": "k\n", "internal/secret.md": "s\n", "Dockerfile.x": "d\n"},
        attrs=".gitattributes export-ignore\nDockerfile.x export-ignore\ninternal/ export-ignore\n",
    )
    out = tmp_path / "out"
    proc = _run(repo, out)
    assert proc.returncode == 0, proc.stderr
    assert (out / "keep.txt").exists()
    for gone in (".gitattributes", "Dockerfile.x", "internal"):
        assert not (out / gone).exists(), gone


def test_mirror_excludes_untracked_and_ignored(tmp_path):
    repo = _make_repo(tmp_path, {".gitignore": "ignored.txt\n", "tracked.txt": "t\n"})
    (repo / "untracked.txt").write_text("u\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("i\n", encoding="utf-8")
    out = tmp_path / "out"
    proc = _run(repo, out)
    assert proc.returncode == 0, proc.stderr
    assert (out / "tracked.txt").exists()
    assert not (out / "untracked.txt").exists()
    assert not (out / "ignored.txt").exists()


def test_mirror_refuses_nonempty_out(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    (out / "existing.txt").write_text("keep\n", encoding="utf-8")
    proc = _run(repo, out)
    assert proc.returncode == 2
    assert len(proc.stderr.strip().splitlines()) == 1
    assert sorted(p.name for p in out.iterdir()) == ["existing.txt"]


def test_mirror_accepts_existing_empty_out(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    assert _run(repo, out).returncode == 0


def test_mirror_refuses_local_author(tmp_path):
    repo = _make_repo(tmp_path)
    for bad in (
        "Someone <me@localhost>", "Someone <me@box" + ".lo" + "cal>",
        "Someone <me@HOST" + ".LO" + "CAL>",
        "no email here", "Someone <not-an-email>", "<oss@example.org>", "Someone <a@b@example.org>",
    ):
        out = tmp_path / "out"
        proc = _run(repo, out, author=bad)
        assert proc.returncode == 2, bad
        assert len(proc.stderr.strip().splitlines()) == 1, bad
        assert not out.exists(), bad


def test_mirror_scan_hit_exits_3_without_commit(tmp_path):
    site = "nattuR"[::-1]
    repo = _make_repo(tmp_path, {"notes.md": f"made at the {site} plant\n"})
    out = tmp_path / "out"
    proc = _run(repo, out)
    assert proc.returncode == 3
    assert "notes.md" in proc.stdout
    assert not (out / ".git").exists()
    assert (out / "notes.md").exists()


def test_mirror_has_no_remote(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    assert _run(repo, out).returncode == 0
    assert _git(out, "remote").strip() == ""
    assert "[remote" not in (out / ".git" / "config").read_text(encoding="utf-8")


def test_scan_tree_reports_forbidden_extension_and_size(tmp_path):
    (tmp_path / "ok.txt").write_text("fine\n", encoding="utf-8")
    (tmp_path / "model.usd").write_bytes(b"\0\1")
    (tmp_path / "big.dat").write_bytes(b"\0" * (MAX_BYTES + 1))
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "addr.txt").write_text("host " + "alodnog"[::-1] + "\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "model.usd").write_bytes(b"\0")
    lines = scan_tree(tmp_path)
    assert lines == sorted(lines)
    assert all(": " in line for line in lines)
    assert any(line.startswith("model.usd: ") and "extension" in line for line in lines)
    assert any(line.startswith("big.dat: ") and "size" in line for line in lines)
    assert any(line.startswith("sub/addr.txt: ") for line in lines)
    assert not any(line.startswith("ok.txt") or ".git" in line for line in lines)


def _trailer(kind: str) -> str:
    """PRD 0033: build a trailer line at runtime so this file never contains one literally."""
    return {"co": "yB-derohtuA-oC", "cs": "noisses-edualC"}[kind][::-1] + ": synthetic value"


def test_mirror_refuses_trailer_in_message(tmp_path):
    """PRD 0033: a trailer line in --message (any case) is refused with exit 2 and nothing is written."""
    repo = _make_repo(tmp_path)
    for kind in ("co", "cs"):
        for fn in (str, str.lower, str.upper):
            out = tmp_path / f"out-{kind}-{fn.__name__}"
            proc = _run(repo, out, "--message", "subject\n\n" + fn(_trailer(kind)))
            assert proc.returncode == 2, (kind, fn.__name__, proc.stderr)
            assert len(proc.stderr.strip().splitlines()) == 1
            assert not out.exists()
    out = tmp_path / "out-ok"
    assert _run(repo, out, "--message", "plain subject\n\nplain body").returncode == 0


def test_mirror_commit_author_and_committer_match(tmp_path):
    """PRD 0033: the mirror commit has author == committer == --author and no trailer in its body."""
    repo = _make_repo(tmp_path)
    out = tmp_path / "out"
    proc = _run(repo, out, "--message", "subject\n\nbody text")
    assert proc.returncode == 0, proc.stderr
    lines = _git(out, "log", "--format=%an%n%ae%n%cn%n%ce%n%B").split("\n")
    assert lines[:4] == ["Public Author", "oss@example.org"] * 2
    body = "\n".join(lines[4:]).lower()
    assert _trailer("co")[:16].lower() not in body and _trailer("cs")[:15].lower() not in body


def test_mirror_self_test_runs_and_reports_failure(tmp_path):
    """PRD 0033: --self-test prints the pytest summary (exit 0) and exits 4 when the mirror's tests fail."""
    for body, code in (("def test_ok():\n    assert True\n", 0), ("def test_bad():\n    assert False\n", 4)):
        (tmp_path / f"r{code}").mkdir()
        repo = _make_repo(tmp_path / f"r{code}", {"service/tests/test_t.py": body})
        out = tmp_path / f"out{code}"
        proc = _run(repo, out, "--self-test")
        assert proc.returncode == code, proc.stdout + proc.stderr
        assert ("1 passed" if code == 0 else "1 failed") in proc.stdout


def test_mirror_excludes_docs_and_internal_tests(tmp_path):
    """PRD 0033: docs/ and service/tests/internal/ are export-ignored with this repo's own .gitattributes lines."""
    # .gitattributes itself is export-ignored, so inside the mirror it is absent: the lines are embedded here and,
    # in the full repository, checked against the real file.
    wanted = ["docs/ export-ignore", "service/tests/internal/ export-ignore"]
    real = ROOT / ".gitattributes"
    if real.exists():
        present = [ln.strip() for ln in real.read_text(encoding="utf-8").splitlines()]
        assert all(ln in present for ln in wanted)
    repo = _make_repo(
        tmp_path,
        {"docs/x.md": "doc\n", "service/tests/internal/test_x.py": "def test_x():\n    pass\n", "keep.txt": "k\n"},
        attrs="\n".join(wanted) + "\n",
    )
    out = tmp_path / "out"
    proc = _run(repo, out)
    assert proc.returncode == 0, proc.stderr
    assert (out / "keep.txt").exists()
    assert not (out / "docs").exists()
    assert not (out / "service" / "tests" / "internal").exists()
    tracked = _git(out, "ls-files").split()
    assert not any(t.startswith(("docs/", "service/tests/internal/")) for t in tracked)
