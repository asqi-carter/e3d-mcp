"""PRD 0033: an audit line written in the same millisecond as the save counts as unsaved work (ts >= saved ts)."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from service.audit import AuditLog  # noqa: E402

TS = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc)


def _write(log: AuditLog, tool: str, outcome: str, ts: datetime) -> None:
    line = {"ts": ts.isoformat(timespec="milliseconds"), "tool": tool, "target": "X", "outcome": outcome, "ms": 1.0}
    log.path.parent.mkdir(parents=True, exist_ok=True)
    with open(log.path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def test_mutation_in_same_millisecond_as_save_counts(tmp_path):
    """PRD 0033: a counted line whose ts equals the save ts counts."""
    log = AuditLog(tmp_path)
    _write(log, "e3d_set", "ok", TS)
    assert log.mutations_after(TS) == 1


def test_writes_after_counts_ties(tmp_path):
    """PRD 0033: writes_after also counts a line whose ts equals the given ts."""
    log = AuditLog(tmp_path)
    _write(log, "e3d_set", "ok", TS)
    assert log.writes_after(TS) == 1


def test_document_lines_never_count_even_on_a_tie(tmp_path):
    """PRD 0033: e3d_document lines never count, even at the same ts."""
    log = AuditLog(tmp_path)
    _write(log, "e3d_document", "ok", TS)
    assert log.mutations_after(TS) == 0
    assert log.writes_after(TS) == 0
