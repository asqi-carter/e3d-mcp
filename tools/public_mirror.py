#!/usr/bin/env python3
"""Build a one-commit public mirror of this repository (PRD 0022).

Extracts `git archive <ref>` into --out (so .gitattributes export-ignore applies and the working tree, ignored
files and history never reach it), scans the result with service/cleanroom.py and, when clean, makes exactly one
commit with the given author. It never adds a remote and never pushes. Standard library only.

PRD 0033: a --message carrying a Co-Authored-By/Claude-Session trailer is refused, the finished commit is verified
(author and committer equal --author, no trailer in the body) and --self-test runs the mirror's own tests.

Exit codes: 0 done, 2 refused (one line on stderr, nothing written), 3 clean-room hits (files left, no .git) or a
commit that fails verification, 4 --self-test pytest failure.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

SCRIPT_REPO = Path(__file__).resolve().parents[1]
_AUTHOR_RE = re.compile(r"^\s*(?P<name>[^<>]+?)\s*<(?P<email>[^<>@\s]+@(?P<domain>[^<>@\s]+))>\s*$")


class Refusal(Exception):
    """Raised for input the tool refuses before writing anything."""


def parse_author(text: str) -> tuple[str, str]:
    """Parse 'Name <local@domain>' into (name, email); refuse localhost and .local domains."""
    m = _AUTHOR_RE.match(text)
    if not m:
        raise Refusal("--author must look like 'Name <local@domain>'")
    domain = m.group("domain").lower().rstrip(".")
    if domain == "localhost" or domain.endswith(".local"):
        raise Refusal("--author email domain must not be localhost or end in .local")
    return m.group("name"), m.group("email")


def _load_cleanroom():
    """Load service/cleanroom.py from the script's own repository without importing the service package."""
    spec = importlib.util.spec_from_file_location("e3d_cleanroom", SCRIPT_REPO / "service" / "cleanroom.py")
    if spec is None or spec.loader is None:
        raise Refusal("cannot load service/cleanroom.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _version(tree: Path) -> str:
    """Return the project version from pyproject.toml in tree."""
    import tomllib
    with open(tree / "pyproject.toml", "rb") as fh:
        return str(tomllib.load(fh)["project"]["version"])


def _git_archive(repo: Path, ref: str) -> bytes:
    """Return `git archive <ref>` of repo as tar bytes."""
    proc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", ref], capture_output=True)
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise Refusal("git archive failed: " + (msg[-1] if msg else "unknown error"))
    return proc.stdout


def verify_commit(tree: Path, name: str, email: str, trailer_re: re.Pattern[str]) -> str | None:
    """PRD 0033: return a problem description, or None when author/committer equal name/email and the body has no trailer."""
    proc = subprocess.run(
        ["git", "-C", str(tree), "log", "-1", "--format=%an%n%ae%n%cn%n%ce%n%B"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        return "git log failed"
    lines = proc.stdout.split("\n")
    if lines[:4] != [name, email, name, email]:
        return "author or committer differs from --author"
    if trailer_re.search("\n".join(lines[4:])):
        return "commit body carries a trailer"
    return None


def run_self_test(tree: Path) -> int:
    """PRD 0033: run the mirror's own tests inside tree with PYTHONPATH=tree; print the summary, return 0 or 4."""
    env = dict(os.environ, PYTHONPATH=str(tree), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "service/tests", "-q", "-p", "no:cacheprovider"],
        cwd=tree, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    summary = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    print(summary[-1] if summary else f"pytest exited {proc.returncode} with no output")
    if proc.returncode != 0:
        print(proc.stdout[-4000:], file=sys.stderr)
        return 4
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the mirror tool; return the process exit code."""
    ap = argparse.ArgumentParser(description="Build a one-commit public mirror from git archive.")
    ap.add_argument("--out", required=True, help="output directory (absent or empty)")
    ap.add_argument("--author", required=True, help="commit author and committer, 'Name <email>'")
    ap.add_argument("--ref", default="main", help="git ref to archive (default main)")
    ap.add_argument("--message", default=None, help="commit message (default: e3d-mcp <version>: initial public release)")
    ap.add_argument("--repo", default=str(SCRIPT_REPO), help="repository to mirror (default: this one)")
    ap.add_argument("--self-test", action="store_true",
                    help="after a clean commit run service/tests inside --out; exit 4 on failure")
    args = ap.parse_args(argv)

    out = Path(args.out)
    repo = Path(args.repo)
    try:
        cleanroom = _load_cleanroom()
        name, email = parse_author(args.author)
        if args.message is not None and cleanroom.TRAILER_LINE_RE.search(args.message):
            raise Refusal("--message must not contain a Co-Authored-By or Claude-Session trailer")
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise Refusal(f"--out {out} exists and is not an empty directory")
        data = _git_archive(repo, args.ref)
    except Refusal as exc:
        print(f"public_mirror: {exc}", file=sys.stderr)
        return 2

    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(out, filter="data")

    hits = cleanroom.scan_tree(out)
    if hits:
        for line in hits:
            print(line)
        return 3

    message = args.message or f"e3d-mcp {_version(out)}: initial public release"
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
        GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email,
    )
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", message]):
        subprocess.run(["git", "-C", str(out), *cmd], env=env, check=True, capture_output=True)
    commit = subprocess.run(["git", "-C", str(out), "rev-parse", "HEAD"], check=True,
                            capture_output=True, text=True).stdout.strip()
    files = subprocess.run(["git", "-C", str(out), "ls-files"], check=True,
                           capture_output=True, text=True).stdout.split("\n")
    print(f"commit {commit}")
    print(f"files {len([f for f in files if f])}")
    problem = verify_commit(out, name, email, cleanroom.TRAILER_LINE_RE)
    if problem:
        print(f"public_mirror: commit verification failed: {problem}", file=sys.stderr)
        return 3
    if args.self_test:
        return run_self_test(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
