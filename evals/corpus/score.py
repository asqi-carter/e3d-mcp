#!/usr/bin/env python3
"""Score a stream-json transcript against a task: ``score.py <task.json> <transcript.jsonl>``.

Prints ``{"id", "pass", "checks": [{"type", "pass", "detail"}]}``. Exit 0 when every check passes, 1 when one fails,
2 when the task or transcript is malformed (a message goes to stderr).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

sys.path.insert(0, str(Path(__file__).resolve().parent))

from checks import CheckError, load_transcript, run_check  # noqa: E402


def load_task(path: Path) -> Dict[str, Any]:
    """Read a task file and check the fields scoring needs; raise :class:`CheckError` when it is unusable."""
    try:
        task = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"cannot read task {path}: {exc}") from None
    if not isinstance(task, dict) or not isinstance(task.get("id"), str) \
            or not isinstance(task.get("checks"), list) or not task["checks"]:
        raise CheckError(f"task {path} needs a string 'id' and a non-empty 'checks' list")
    return task


def score(task: Dict[str, Any], lines: Iterable[str], skip_offline_false: bool = False) -> Dict[str, Any]:
    """Score transcript ``lines`` against ``task``; return ``{id, pass, checks}``.

    ``skip_offline_false`` drops checks marked ``"offline": false`` (only ``offline.py`` sets it) and lists their
    types under ``skipped``.
    """
    transcript = load_transcript(lines)
    results: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for check in task["checks"]:
        if skip_offline_false and isinstance(check, dict) and check.get("offline") is False:
            skipped.append(str(check.get("type")))
            continue
        results.append(run_check(transcript, check))
    out: Dict[str, Any] = {"id": task["id"], "pass": all(r["pass"] for r in results), "checks": results}
    if skipped:
        out["skipped"] = skipped
    return out


def main(argv: List[str]) -> int:
    """Command line entry point; returns the exit code."""
    if len(argv) != 2:
        print("usage: score.py <task.json> <transcript.jsonl>", file=sys.stderr)
        return 2
    try:
        task = load_task(Path(argv[0]))
        lines = Path(argv[1]).read_text(encoding="utf-8").splitlines()
        result = score(task, lines)
    except OSError as exc:
        print(f"score.py: {exc}", file=sys.stderr)
        return 2
    except CheckError as exc:
        print(f"score.py: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
