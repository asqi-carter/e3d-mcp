"""``e3d_document``: save a copy, open a document, or start a new one, without losing AI work.

* ``save_copy(name)`` writes ``<Desktop>\\e3ddemos\\<name>.demo3d`` through ``e3db_save_copy``. The name must be a bare
  file name (no path separator, drive colon or ``..``); ``mcp-base`` is never written, whatever ``overwrite`` says;
  an existing file is never replaced unless ``overwrite=True`` (the bridge checks the file, it lives on the app host).
* ``save`` writes the open document to its own file through ``e3db_save`` (PRD 0020) and marks it saved for the gate
  exactly as ``save_copy`` does. The bridge refuses the base documents and a document that was never saved.
* ``AIModified`` is stored in the file (``<AiModified>1</AiModified>`` in ``Model.xml``), so a document saved after AI
  work opens with it set. The gate still uses ``ai_modified`` alone (must be a bool, fail closed): ``needs_save`` is
  reported but not trusted, because live an ``e3d_set`` write left ``NeedsSave`` false (rerun 6, 2026-11-24). Such a
  document needs a ``save_copy`` before open/open_copy.
* ``open(path)`` and ``open_copy(template?, name)`` refuse with ``unsaved_ai_changes`` while there is unsaved AI work
  (see above), unless a ``save_copy`` succeeded after the last mutation: in this
  service process, or (after a restart) recorded in ``<state_dir>/document-state.json`` for the same open document
  path with no counted mutation line in ``audit.jsonl`` after its ``saved_ts``. If the status, the state file or the
  audit log cannot be read the call is refused too (fail closed).
* A third way to pass the gate covers a document that only carries ``AIModified`` from its file (a saved copy or a
  fresh ``open_copy``): the service wrote nothing since it was opened. ``e3db_status.process_started_utc`` (bridge
  0.11.0, the app process start) is the earliest time the service could have written to this app run;
  ``<state_dir>/document-session.json`` = ``{process_started_utc, opened_ts}`` is written by every ``open`` /
  ``open_copy`` (``opened_ts`` taken just before the bridge call, ``process_started_utc`` read before it; no record
  when it is unreadable) and loaded at start (an unreadable file is ignored). ``since`` is ``process_started_utc``,
  raised to the record's ``opened_ts`` when the record's ``process_started_utc`` equals the current one. The gate then
  allows when ``audit.writes_after(since) == 0`` (counted mutations except ``e3d_bridge``). A missing process start
  (old bridge, null, unparsable) or an unreadable audit log fails closed. Order: ``ai_modified`` false, then a save
  covers the last mutation, then no write since ``since``; otherwise ``unsaved_ai_changes``.
* ``open_copy`` copies a template (default ``<Desktop>\\e3ddemos\\e3d-ci-base.demo3d``) to ``<name>.demo3d`` through
  ``e3db_open_copy`` and opens the copy. Web Configuration (MCP on, HTTP, server running) is stored per document, so
  a copy of a good template keeps the web server.
* ``new()`` is always refused with ``invalid_value`` and never reaches the bridge: a new document has MCP off, HTTPS
  and the server stopped, which kills the bridge connection. Use ``open_copy``.
* After a successful ``open`` or ``open_copy`` the service runs ``e3d_bridge ensure``: the in-app tools live in the
  document and are lost when it is replaced. The bridge restarts the web server 1.5 s after the open
  (``server_restart_scheduled``), so the service first polls the upstream for up to :data:`SERVER_WAIT_S` seconds. When
  ensure still reports ``upstream_down`` the result warns that the web server stopped after the open and names the
  ``start-e3d -Document <name>.demo3d -RestartServer`` command.
* Installing the bridge is not unsaved AI work: when the document held no unsaved AI work before ensure (``ai_modified`` false,
  or covered by a save) and ensure succeeds, the record is moved forward with ``reason="bridge_install"``
  (:meth:`DocumentState.mark_clean`). A document that already held AI changes stays blocked.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from service import bridge as bridge_mod, core, guard
from service.audit import AuditLog, parse_ts, utc_now_iso
from service.errors import E3DError
from service.upstream import Upstream

DOCUMENT_ACTIONS = ("save_copy", "open", "new", "open_copy", "save")
PROTECTED_NAMES = frozenset({"mcp-base"})
DEMO_EXT = ".demo3d"
SAVE_TOOL = "e3db_save_copy"
PLAIN_SAVE_TOOL = "e3db_save"
OPEN_TOOL = "e3db_open_document"
OPEN_COPY_TOOL = "e3db_open_copy"
STATUS_TOOL = "e3db_status"
#: Persisted saved-since record, in the service state dir.
STATE_FILENAME = "document-state.json"
#: Persisted open record ``{process_started_utc, opened_ts}`` of the last open/open_copy, in the service state dir.
SESSION_FILENAME = "document-session.json"
#: ``reason`` stored by :meth:`DocumentState.mark_clean` after a bridge install on a clean document.
BRIDGE_INSTALL_REASON = "bridge_install"
#: Wall seconds for open/new: loading a large model is slow.
LIFECYCLE_TIMEOUT_S = 180.0
#: Wall seconds to wait for the web server to come back after open/open_copy (the bridge restarts it after 1.5 s).
SERVER_WAIT_S = 30.0
#: Seconds between upstream polls while waiting.
SERVER_POLL_S = 1.0
#: Seconds to let the scheduled restart (1.5 s after the open) begin before polling, so a poll does not answer
#: from the old server about to be restarted.
SERVER_SETTLE_S = 2.5


class DocumentState:
    """Record of the last good ``save_copy``: in memory as an audit mutation count, on disk as ``{document_path, saved_ts}``.

    :meth:`mark_clean` writes the same record plus a ``reason`` (``bridge_install``).

    With a ``state_dir`` the record is also written to ``<state_dir>/document-state.json`` and loaded at start, so
    a service restart does not forget a save. An unreadable state file means not clean (fail closed).
    """

    def __init__(self, state_dir: Union[str, Path, None] = None) -> None:
        self.saved_at: Optional[int] = None
        self.path: Optional[Path] = Path(state_dir) / STATE_FILENAME if state_dir is not None else None
        self.file_path: Optional[str] = None
        self.file_saved_ts: Optional[datetime] = None
        self.file_reason: Optional[str] = None
        self.file_unreadable = False
        self.session_path: Optional[Path] = Path(state_dir) / SESSION_FILENAME if state_dir is not None else None
        self.session_process_started: Optional[datetime] = None
        self.session_opened_ts: Optional[datetime] = None
        self._load()
        self._load_session()

    def _load(self) -> None:
        """Read the state file; a missing file is no record, any other problem marks the file unreadable."""
        if self.path is None:
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.file_unreadable = True
            return
        try:
            data = json.loads(raw)
            doc_path = data["document_path"]
            if not isinstance(doc_path, str) or not doc_path:
                raise ValueError("document_path")
            self.file_saved_ts = parse_ts(data["saved_ts"])
            reason = data.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise ValueError("reason")
            self.file_reason = reason
            self.file_path = doc_path
        except (ValueError, KeyError, TypeError, AttributeError):
            self.file_unreadable = True
            self.file_path, self.file_saved_ts, self.file_reason = None, None, None

    def _load_session(self) -> None:
        """Read the session record; a missing or unreadable file is no record (the gate then uses the process start alone)."""
        if self.session_path is None:
            return
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            started = parse_ts(data["process_started_utc"])
            opened = parse_ts(data["opened_ts"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        self.session_process_started, self.session_opened_ts = started, opened

    def record_session(self, process_started: datetime, opened_ts: str) -> None:
        """Record that the document was opened at ``opened_ts`` (UTC ISO) in the app run that started at ``process_started``.

        Writes ``document-session.json`` by atomic replace. A write failure is not raised: the in-memory record holds.
        """
        try:
            opened = parse_ts(opened_ts)
        except ValueError:
            return
        self.session_process_started, self.session_opened_ts = process_started, opened
        if self.session_path is None:
            return
        try:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.session_path.with_name(self.session_path.name + ".tmp")
            record = {"process_started_utc": process_started.isoformat(), "opened_ts": opened_ts}
            tmp.write_text(json.dumps(record), encoding="utf-8")
            os.replace(tmp, self.session_path)
        except OSError:
            return

    def no_writes_since_open(self, audit: AuditLog, process_started: Optional[datetime]) -> bool:
        """True when the audit log shows no document write since the document was opened (fail closed).

        ``since`` is ``process_started`` (the app process start), raised to the session record's ``opened_ts`` when
        the record is for the same process start. An unknown process start or an unreadable audit log gives False.
        """
        if process_started is None:
            return False
        since = process_started
        if (self.session_process_started == process_started and self.session_opened_ts is not None
                and self.session_opened_ts > since):
            since = self.session_opened_ts
        try:
            return audit.writes_after(since) == 0
        except (OSError, ValueError):
            return False

    def mark_saved(self, mutations_before_save: int, document_path: Optional[str] = None,
                   saved_ts: Optional[str] = None) -> None:
        """Record a good save made when the mutation count was ``mutations_before_save`` (read before the save).

        With ``document_path`` and ``saved_ts`` (UTC ISO, taken before the save) and a state dir the record is also
        written to the state file (atomic replace). A write failure is not raised: the in-memory record still holds.
        """
        self._record(mutations_before_save, document_path, saved_ts, None)

    def mark_clean(self, mutations: int, document_path: Optional[str], saved_ts: Optional[str], reason: str) -> None:
        """Record that the document holds no unsaved AI work as of ``mutations`` counted mutations.

        Persists the same record as :meth:`mark_saved` plus ``reason`` (e.g. ``"bridge_install"``). ``saved_ts``
        (UTC ISO) must be taken after the audit line of the call that changed the document, so that line is not
        counted as a later mutation. A write failure is not raised: the in-memory record still holds.
        """
        self._record(mutations, document_path, saved_ts, reason)

    def _record(self, mutations: int, document_path: Optional[str], saved_ts: Optional[str],
                reason: Optional[str]) -> None:
        self.saved_at = mutations
        if self.path is None or not document_path or not saved_ts:
            return
        try:
            parsed = parse_ts(saved_ts)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            record: Dict[str, str] = {"document_path": document_path, "saved_ts": saved_ts}
            if reason is not None:
                record["reason"] = reason
            tmp.write_text(json.dumps(record), encoding="utf-8")
            os.replace(tmp, self.path)
        except (OSError, ValueError):
            return
        self.file_path, self.file_saved_ts, self.file_reason = document_path, parsed, reason
        self.file_unreadable = False

    def clean(self, audit: AuditLog, document_path: Optional[str] = None) -> bool:
        """True when a save_copy covers the last mutation.

        Holds when the in-memory record matches the mutation count, or when the persisted record is for
        ``document_path`` (the open document) and ``audit.jsonl`` has no counted mutation line after its
        ``saved_ts``. An unreadable state file or audit log is not clean.
        """
        if self.saved_at is not None and self.saved_at == audit.mutations:
            return True
        if self.file_unreadable or self.file_path is None or self.file_saved_ts is None:
            return False
        if not document_path or document_path != self.file_path:
            return False
        try:
            return audit.mutations_after(self.file_saved_ts) == 0
        except (OSError, ValueError):
            return False


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def validate_save_name(name: Any, overwrite: Any, action: str = "save_copy") -> str:
    """Return the bare file name (no ``.demo3d``) for ``save_copy``, or raise ``invalid_value``.

    Refuses a non-string or empty name, any path separator (``/``, ``\\``), a drive colon, ``..``, control
    characters, a trailing space or dot (Windows would fold it into another name), and ``mcp-base``
    (case-insensitive). ``overwrite`` must be a bool. Nothing touches the filesystem here.
    """
    if not isinstance(overwrite, bool):
        raise _invalid("overwrite must be true or false.")
    if not isinstance(name, str) or not name.strip():
        raise _invalid(f"name is required for {action}.", "Pass a bare file name such as name='loop-v2'.")
    if ".." in name or any(c in name for c in "/\\:") or any(ord(c) < 32 for c in name):
        raise _invalid(
            "name must be a bare file name: no path separator, drive colon or '..'.",
            "The file is always written to <Desktop>\\e3ddemos; pass only the name, e.g. 'loop-v2'.",
        )
    bare = name[: -len(DEMO_EXT)] if name.lower().endswith(DEMO_EXT) else name
    if not bare or bare != bare.rstrip(" .") or bare != bare.lstrip():
        raise _invalid("name must not be empty or start/end with a space or a dot.")
    if bare.lower() in PROTECTED_NAMES:
        raise _invalid(
            f"{bare!r} is protected and is never written, even with overwrite=True.",
            "Save under a different name, e.g. 'mcp-work'.",
        )
    return bare


def validate_open_path(path: Any) -> str:
    """Return ``path`` for ``open`` or raise ``invalid_value`` (must be a non-empty ``*.demo3d`` string)."""
    if not isinstance(path, str) or not path.strip():
        raise _invalid("path is required for open.", "Pass the absolute path of a .demo3d file.")
    if not path.lower().endswith(DEMO_EXT):
        raise _invalid("path must end in .demo3d.")
    return path


def validate_template(template: Any) -> Optional[str]:
    """Return ``template`` for ``open_copy`` (``None`` means the bridge default) or raise ``invalid_value``.

    A given template is an absolute Windows path (drive letter or UNC), or a relative name/path that the bridge
    resolves against ``<Desktop>\\e3ddemos``. A relative one must not contain ``..``, a drive colon or start with a
    separator. ``.demo3d`` is appended when missing. A template that does not exist is refused by the bridge.
    """
    if template is None:
        return None
    if not isinstance(template, str) or not template.strip():
        raise _invalid("template must be an absolute path, a name relative to <Desktop>\\e3ddemos, or omitted.")
    template = template.strip()
    absolute = template.startswith("\\\\") or (len(template) > 2 and template[0].isalpha() and template[1] == ":" and template[2] in "\\/")
    if not absolute:
        if ".." in template or ":" in template or template[0] in "\\/":
            raise _invalid("a relative template must stay inside <Desktop>\\e3ddemos (no '..', drive or leading separator).",
                           "Pass a name such as 'e3d-ci-base' or an absolute path, or omit template.")
    return template if template.lower().endswith(DEMO_EXT) else template + DEMO_EXT


def _unexpected(tool: str, res_text: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {res_text}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


def read_document_status(upstream: Upstream) -> Tuple[bool, Optional[str], Optional[datetime]]:
    """Return ``(unsaved, path, process_started)`` from ``e3db_status``.

    ``unsaved`` is ``ai_modified``. ``needs_save`` is reported by the bridge but NOT used: live on the Emulate3D host (rerun 6,
    2026-11-24) an ``e3d_set`` write left ``Document.NeedsSave`` false while ``AIModified`` was true, so trusting
    ``NeedsSave`` would let open/open_copy discard AI work. ``AIModified`` is also stored in the file
    (``<AiModified>1</AiModified>`` in ``Model.xml``), so a document saved after AI work opens with it set and needs a
    ``save_copy`` (or a clean bridge-install mark) before open/open_copy. ``ai_modified`` must be a bool (fail closed:
    ``bridge_outdated``). ``path`` is ``None`` when the status carries no usable path. ``process_started`` is the
    top-level ``process_started_utc`` (bridge 0.11.0) parsed to an aware datetime, ``None`` when it is missing,
    null or unparsable.
    """
    payload = core._call_bridge(upstream, STATUS_TOOL, {}, "document")
    doc = payload.get("document") if isinstance(payload, dict) else None
    flag = doc.get("ai_modified") if isinstance(doc, dict) else None
    if not isinstance(flag, bool):
        raise _unexpected(STATUS_TOOL, "document.ai_modified is missing.")
    path = doc.get("path")
    try:
        started: Optional[datetime] = parse_ts(payload.get("process_started_utc"))
    except ValueError:
        started = None
    return flag, path if isinstance(path, str) and path else None, started


def read_ai_modified(upstream: Upstream) -> bool:
    """Return ``e3db_status.document.ai_modified`` (``needs_save`` is not trusted); a failure raises (fail closed)."""
    return read_document_status(upstream)[0]


def _gate_allows(audit: AuditLog, state: DocumentState, unsaved: bool, doc_path: Optional[str],
                 process_started: Optional[datetime]) -> bool:
    """The gate, in order: ai_modified is false; a save_copy covers the last mutation; no document write since open."""
    return (not unsaved) or state.clean(audit, doc_path) or state.no_writes_since_open(audit, process_started)


def check_no_unsaved_changes(upstream: Upstream, audit: AuditLog, state: DocumentState,
                             action: str) -> Optional[datetime]:
    """Raise ``unsaved_ai_changes`` unless the gate allows (see :func:`_gate_allows`).

    Allowed when ai_modified is false, a save_copy covers the last mutation, or ``audit.writes_after(since) == 0``
    with ``since`` the app process start raised to the session record's ``opened_ts`` (same process start). A missing
    process start or an unreadable audit log fails closed. Returns the app process start (``None`` when unknown).
    """
    unsaved, doc_path, process_started = read_document_status(upstream)
    if _gate_allows(audit, state, unsaved, doc_path, process_started):
        return process_started
    raise E3DError(
        "unsaved_ai_changes",
        f"The open document has unsaved AI changes; {action} would discard them. Nothing was changed.",
        hint="Call e3d_document(action='save_copy', name=...) first, then retry.",
        docs_anchor="unsaved_ai_changes",
    )


def _save_copy(upstream: Upstream, audit: AuditLog, state: DocumentState, name: Any, overwrite: Any) -> Dict[str, Any]:
    bare = validate_save_name(name, overwrite)
    payload = core._call_bridge(upstream, SAVE_TOOL, {"name": bare, "overwrite": overwrite}, bare)
    if not isinstance(payload, dict):
        raise _unexpected(SAVE_TOOL)
    if payload.get("exported") is not True or payload.get("exists") is not True:
        raise E3DError("app_not_responding", f"Emulate3D did not write the copy {bare!r}: {payload}",
                       hint=core._HINTS["app_not_responding"], docs_anchor="app_not_responding")
    return {"status": "ok", "action": "save_copy", "name": bare, "path": payload.get("path"),
            "bytes": payload.get("bytes"), "overwrite": overwrite}


def _save(upstream: Upstream) -> Dict[str, Any]:
    """Save the open document to its own file through ``e3db_save`` (contract C2); the bridge refusals come back as ``invalid_value``."""
    payload = core._call_bridge(upstream, PLAIN_SAVE_TOOL, {}, "save")
    if not isinstance(payload, dict):
        raise _unexpected(PLAIN_SAVE_TOOL)
    if payload.get("saved") is not True:
        raise E3DError("app_not_responding", f"Emulate3D did not save the open document: {payload}",
                       hint=core._HINTS["app_not_responding"], docs_anchor="app_not_responding")
    return {"status": "ok", "action": "save", "path": payload.get("path"), "bytes": payload.get("bytes")}


def _open_document_path(upstream: Upstream) -> Optional[str]:
    """Path of the open document from ``e3db_status``, or ``None`` when it cannot be read (nothing is persisted then)."""
    try:
        return read_document_status(upstream)[1]
    except E3DError:
        return None


def clean_before_install(upstream: Upstream, audit: AuditLog, state: DocumentState) -> Tuple[bool, Optional[str]]:
    """Return ``(clean, document_path)`` read from ``e3db_status.document`` before a bridge install.

    Clean means the gate allows: ``ai_modified`` is false, ``state.clean(...)`` holds, or there was no document write
    since the open (:meth:`DocumentState.no_writes_since_open`). An unreadable status is not clean (fail closed),
    with no path.
    """
    try:
        unsaved, doc_path, process_started = read_document_status(upstream)
    except E3DError:
        return False, None
    return _gate_allows(audit, state, unsaved, doc_path, process_started), doc_path


def mark_bridge_installed(audit: AuditLog, state: DocumentState, clean_before: bool, doc_path: Optional[str]) -> None:
    """After a successful ensure: when the document was clean before it, it is clean now (``bridge_install``).

    Not clean before: nothing is marked, so earlier AI work still blocks ``open``/``open_copy``.
    """
    if clean_before:
        # PRD 0033: ties count as unsaved work, so the clean ts must be strictly later than the install's own audit
        # line (audit timestamps truncate to ms): spin at most one millisecond until the clock ticks over.
        first = utc_now_iso()
        clean_ts = first
        while clean_ts == first:
            clean_ts = utc_now_iso()
        state.mark_clean(audit.mutations, doc_path, clean_ts, reason=BRIDGE_INSTALL_REASON)


def _ensure(upstream: Upstream) -> Dict[str, Any]:
    """Run ``e3d_bridge ensure``; a failure is reported in the result, the open itself already happened."""
    try:
        return bridge_mod.ensure_bridge(upstream)
    except E3DError as exc:
        return {"status": "error", **exc.to_dict()}


def _wait_for_upstream(upstream: Upstream, timeout_s: Optional[float] = None, interval_s: Optional[float] = None) -> bool:
    """Poll the upstream (fresh session each time, the restarted server forgot ours) for up to ``timeout_s``.

    Returns True as soon as ``tools/list`` answers, False when the time is up. Never raises: ensure reports
    what is still wrong.
    """
    timeout_s = SERVER_WAIT_S if timeout_s is None else timeout_s
    interval_s = SERVER_POLL_S if interval_s is None else interval_s
    deadline = time.monotonic() + timeout_s
    while True:
        upstream.reset_session()
        try:
            upstream.list_tools(timeout_s=5.0)
            return True
        except E3DError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


def _refuse_new() -> E3DError:
    """The refusal for ``new``: nothing is changed and the bridge is never called."""
    return E3DError(
        "invalid_value",
        "new is refused: a new document has MCP off, HTTPS and the web server stopped, so the bridge connection "
        "would be lost (Web Configuration is stored per document). Nothing was changed.",
        hint="Use e3d_document(action='open_copy', name=...) to start from a copy of the template, which keeps the web server.",
        docs_anchor="invalid_value",
    )


def _replace_document(upstream: Upstream, audit: AuditLog, state: DocumentState, action: str, path: Any,
                      name: Any = None, template: Any = None, overwrite: Any = False) -> Dict[str, Any]:
    if action == "open":
        tool, args = OPEN_TOOL, {"path": validate_open_path(path)}
    else:
        bare = validate_save_name(name, overwrite, "open_copy")
        tmpl = validate_template(template)
        tool, args = OPEN_COPY_TOOL, {"name": bare, "overwrite": overwrite}
        if tmpl is not None:
            args["template"] = tmpl
    process_started = check_no_unsaved_changes(upstream, audit, state, action)
    opened_ts = utc_now_iso()  # just before the bridge call; no record without a known process start
    res = upstream.call(tool, args, timeout_s=LIFECYCLE_TIMEOUT_S)
    payload = core._bridge_json(res, tool, upstream=upstream)
    if not isinstance(payload, dict):
        raise _unexpected(tool)
    state.saved_at = None  # a different document is open now
    if process_started is not None:
        state.record_session(process_started, opened_ts)
    if payload.get("server_restart_scheduled"):
        time.sleep(SERVER_SETTLE_S)
    _wait_for_upstream(upstream)
    clean_before, doc_path = clean_before_install(upstream, audit, state)
    bridge = _ensure(upstream)
    if bridge.get("status") == "ok":
        mark_bridge_installed(audit, state, clean_before, doc_path)
    out: Dict[str, Any] = {"status": "ok" if bridge.get("status") == "ok" else "partial", "action": action,
                           "document": payload, "bridge": bridge}
    warnings = []
    if out["status"] == "partial":
        warnings.append("The document was replaced but the bridge could not be ensured; run e3d_bridge(action='ensure').")
    if bridge.get("code") == "upstream_down":
        doc_name = str(payload.get("name") or name or "<name>").replace("\\", "/").rsplit("/", 1)[-1]
        if doc_name.lower().endswith(DEMO_EXT):
            doc_name = doc_name[: -len(DEMO_EXT)]
        warnings.append(f"the web server stopped after the open; run start-e3d -Document {doc_name}.demo3d -RestartServer")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out


def run_document(
    upstream: Upstream,
    audit: AuditLog,
    state: DocumentState,
    action: str,
    name: Optional[str] = None,
    path: Optional[str] = None,
    overwrite: bool = False,
    template: Optional[str] = None,
) -> Dict[str, Any]:
    """Run an ``e3d_document`` action through the guard, the bridge tools and one audit line.

    ``save_copy`` returns ``{status, action, name, path, bytes, overwrite}`` and marks the document as saved
    for the ``open``/``open_copy`` gate. ``save`` (no other argument) writes the open document to its own file through
    ``e3db_save``, returns ``{status, action, path, bytes}`` and marks the document saved the same way; the bridge
    refuses base documents and a document never saved with ``invalid_value``. ``open`` and ``open_copy`` return ``{status, action, document, bridge}``
    where ``bridge`` is the ``e3d_bridge ensure`` result (``status`` ``partial`` when ensure failed, with a
    ``warning``; an ``upstream_down`` ensure warns that the web server stopped after the open and names the start-e3d command).
    ``open_copy`` takes ``name``, optional ``template`` and ``overwrite``. ``new`` is always refused with
    ``invalid_value`` and never calls the bridge. Refusals are
    typed :class:`E3DError`: ``invalid_value`` (bad name/path/action, protected or existing file, ``new``),
    ``unsaved_ai_changes``, ``unknown_argument``, bridge errors.
    """
    started = time.monotonic()
    mutations_before = audit.mutations  # read before saving: a mutation racing the save stays unsaved
    saved_ts = utc_now_iso()  # also before the save, for the persisted record
    outcome, code = "error", None
    target = str(name if action in ("save_copy", "open_copy") else path if action == "open" else action)
    try:
        guard.check_mutation("e3d_document", {"action": action, "name": name, "path": path, "overwrite": overwrite,
                                                    "template": template})
        if action not in DOCUMENT_ACTIONS:
            raise E3DError("invalid_value", f"Unknown action {action!r}. {guard.NOTHING_WRITTEN}",
                           hint=f"action is one of: {', '.join(DOCUMENT_ACTIONS)}.", docs_anchor="invalid_value",
                           did_you_mean=list(DOCUMENT_ACTIONS))
        if action == "new":
            raise _refuse_new()
        if action == "save_copy":
            result = _save_copy(upstream, audit, state, name, overwrite)
        elif action == "save":
            result = _save(upstream)
        else:
            result = _replace_document(upstream, audit, state, action, path, name, template, overwrite)
        outcome = result["status"]
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_document", target, outcome, code=code, ms=(time.monotonic() - started) * 1000)
    if action in ("save_copy", "save"):
        state.mark_saved(mutations_before, _open_document_path(upstream), saved_ts)
    return result
