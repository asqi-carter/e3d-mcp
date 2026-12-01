"""Append-only audit log of mutations: ``<state_dir>/audit.jsonl``.

One JSON line per mutation: ``{ts, tool, target, outcome, code?, ms}``. Only
names, outcomes and timings are recorded, never property or tag values.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Union

AUDIT_FILENAME = "audit.jsonl"


def utc_now_iso() -> str:
    """Current UTC time as the audit log writes it (ISO 8601, millisecond precision, ``+00:00``)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_ts(value: object) -> datetime:
    """Parse an ISO 8601 timestamp that carries a UTC offset; raise ``ValueError`` otherwise."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return parsed


def counts_as_mutation(tool: str, outcome: str) -> bool:
    """True for a call that may have changed the model: not a refusal, not a read, not ``e3d_document``.

    An ``e3d_bridge`` ``noop`` (ensure found the bridge current and changed nothing) is not a mutation either.
    """
    if tool == "e3d_bridge" and outcome == "noop":
        return False
    return outcome not in ("refused", "read") and tool != "e3d_document"


def counts_as_document_write(tool: str, outcome: str) -> bool:
    """True for a counted mutation that is not the bridge installer: ``counts_as_mutation`` and ``tool != "e3d_bridge"``.

    ``e3d_bridge`` (ensure) changes the document by installing the in-app tools, which is not AI work on the model.
    """
    return counts_as_mutation(tool, outcome) and tool != "e3d_bridge"


class AuditLog:
    """Writer for the audit log. Write failures are counted in ``failures``, never raised."""

    def __init__(self, state_dir: Union[str, Path]) -> None:
        self.path = Path(state_dir) / AUDIT_FILENAME
        self.failures = 0
        #: Count of recorded calls that may have changed the model (everything except refusals, reads
        #: (``outcome="read"``) and ``e3d_document``). ``e3d_document`` compares it with the value at its last good save_copy.
        self.mutations = 0
        self._lock = threading.Lock()

    def record(
        self,
        tool: str,
        target: str,
        outcome: str,
        code: Optional[str] = None,
        ms: float = 0.0,
    ) -> bool:
        """Append one line; return True if written, False if the write failed.

        ``target`` is a name (e.g. ``Line3.Speed``), never a value.
        """
        if counts_as_mutation(tool, outcome):
            with self._lock:
                self.mutations += 1
        entry = {
            "ts": utc_now_iso(),
            "tool": tool,
            "target": target,
            "outcome": outcome,
        }
        if code is not None:
            entry["code"] = code
        entry["ms"] = round(float(ms), 1)
        try:
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:  # noqa: BLE001 - auditing must never break a mutation
            with self._lock:
                self.failures += 1
            return False
        return True

    def mutations_after(self, saved_ts: datetime) -> int:
        """Count the counted-mutation lines of ``audit.jsonl`` whose ``ts`` is at or after ``saved_ts``.

        Reads the file from disk, so it also sees lines written by an earlier service process. Raises
        ``OSError`` / ``ValueError`` when the file is missing, unreadable or holds a line that cannot be
        read (callers treat that as "not clean", fail closed).
        """
        return self._count_after(saved_ts, counts_as_mutation)

    def writes_after(self, ts: datetime) -> int:
        """Count the document-write lines of ``audit.jsonl`` whose ``ts`` is at or after ``ts``.

        Like :meth:`mutations_after` but with :func:`counts_as_document_write`, so ``e3d_bridge`` lines (the
        bridge install) are not counted. Same fail-closed reading: raises ``OSError`` / ``ValueError`` when the
        file is missing, unreadable or holds a line that cannot be read.
        """
        return self._count_after(ts, counts_as_document_write)

    def _count_after(self, ts: datetime, counts: Callable[[str, str], bool]) -> int:
        """Count the lines accepted by ``counts(tool, outcome)`` whose ``ts`` is at or after ``ts`` (raises as above).

        PRD 0033: ties count (``>=``). A write in the same millisecond as the save timestamp must not be
        treated as saved, so the unsaved-work gate fails closed.
        """
        with self._lock:
            text = self.path.read_text(encoding="utf-8")
        count = 0
        for raw in text.splitlines():
            if not raw.strip():
                continue
            entry = json.loads(raw)
            if not isinstance(entry, dict):
                raise ValueError("audit line is not an object")
            if not counts(str(entry.get("tool")), str(entry.get("outcome"))):
                continue
            # PRD 0033: >= so a same-millisecond write counts as unsaved work.
            if parse_ts(entry.get("ts")) >= ts:
                count += 1
        return count
