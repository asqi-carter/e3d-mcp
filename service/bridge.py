"""Bridge (E3dBridge in-app tools) version parity check.

``bridge/E3dBridge.cs`` declares ``BridgeVersion`` and the ``e3db_*`` tools. The service
requires a bridge at least :data:`BRIDGE_MIN_VERSION` that offers every name in
:data:`REQUIRED_FEATURES`. ``service/tests/test_bridge_parity.py`` guards the source
against drift from these constants.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from service import guard
from service.errors import E3DError
from service.upstream import EMPTY_RESULT_MESSAGE, Upstream

if TYPE_CHECKING:  # service.document imports this module
    from service.document import DocumentState

#: Minimum bridge version (must equal ``E3dBridgeTools.BridgeVersion`` in the C# source).
BRIDGE_MIN_VERSION = "0.14.0"

#: The ``e3db_*`` tools the service calls. Add a name here in the same change that makes
#: the service call it (and that adds it to the bridge source).
REQUIRED_FEATURES: Tuple[str, ...] = (
    "e3db_health",
    "e3db_status",
    "e3db_get_props",
    "e3db_set_props",
    "e3db_set_many",
    "e3db_run_for",
    "e3db_run_until",
    "e3db_reset_safe",
    "e3db_stop",
    "e3db_configure_server",
    "e3db_read_tags",
    "e3db_force_tag",
    "e3db_load_tags",
    "e3db_unload_tags",
    "e3db_view_shot",
    "e3db_view_restore",
    "e3db_view",
    "e3db_log_tail",
    "e3db_save_copy",
    "e3db_open_document",
    "e3db_new_document",
    "e3db_open_copy",
    "e3db_group_census",
    "e3db_set_load_factory",
    "e3db_loads",
    "e3db_scene",
    "e3db_apply_texture",
    "e3db_record_start",
    "e3db_record_stop",
    "e3db_record_status",
    "e3db_connector",
    "e3db_connector_install",
    "e3db_export_usd",
    "e3db_binding_access",
    "e3db_lamp_wire",
    "e3db_get_many",
    "e3db_tp",
    "e3db_save",
)

HEALTH_TOOL = "e3db_health"
RESTART_TOOL = "e3db_restart_mcp"
COMPILE_TOOL = "modify_source_within_project"
SCRIPTS_TOOL = "get_scripts"
TESTS_TOOL = "run_scripted_tests"
CREATE_PROJECT_TOOL = "create_c_sharp_project"
ENUMERATE_TOOL = "enumerate_document"
#: Upstream reply when a visual already hosts a script (one script per visual): try the next visual.
VISUAL_HAS_SCRIPT = "Visual already has a script"
#: Most visuals tried as host for one project.
MAX_HOST_TRIES = 30

#: Bridge files injected into the open document (shipped as package data, see pyproject.toml).
BRIDGE_SOURCE_FILES: Tuple[str, ...] = ("E3dBridge.cs", "E3dBridge.csproj")
#: The second script project: one NUnit test that restarts the web server when armed.
RESTART_PROJECT = "E3dBridgeRestart"
RESTART_SOURCE_FILES: Tuple[str, ...] = ("E3dBridgeRestart.cs", "E3dBridgeRestart.csproj")
#: ``Project`` entries of ``get_scripts`` that ``ensure`` may run tests for without ``run_document_tests``.
BRIDGE_PROJECTS: Tuple[str, ...] = ("E3dBridge", RESTART_PROJECT, "PidProcess")
#: Directory of the arm file read by ``E3dBridgeRestart`` (``%LOCALAPPDATA%/e3d-mcp``). Tests pass their own.
ARM_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "e3d-mcp"
ARM_FILE_NAME = "bridge-restart.arm"
#: Line the restart test writes to its output; the service looks for it with the fresh nonce.
RESTART_MARKER = "e3d-bridge-restart nonce="
BRIDGE_ACTIONS: Tuple[str, ...] = ("status", "ensure")
#: How long ``ensure`` polls ``tools/list`` for the bridge to come back, and how often.
ENSURE_TIMEOUT_S = 30.0
ENSURE_POLL_INTERVAL_S = 1.0
#: Most compile errors reported back.
MAX_COMPILE_ERRORS = 10
#: Compile and restart calls can be slow: a compile rebuilds every script in the document.
COMPILE_TIMEOUT_S = 120.0

_CS_ERROR = re.compile(r"error CS\d+")


def parse_version(version: str) -> Tuple[int, ...]:
    """Parse a dotted numeric version (``"0.1.0"``) into a comparable tuple.

    Non-numeric suffixes on a component (``"1rc1"``) are ignored. Raises ``ValueError``
    when no component starts with a digit.
    """
    parts: List[int] = []
    for piece in str(version).strip().split("."):
        m = re.match(r"\d+", piece)
        if not m:
            raise ValueError(f"unparseable version: {version!r}")
        parts.append(int(m.group()))
    return tuple(parts)


def _version_lt(a: str, b: str) -> bool:
    """Return True if version ``a`` is lower than ``b`` (missing components count as 0)."""
    ta, tb = parse_version(a), parse_version(b)
    n = max(len(ta), len(tb))
    return ta + (0,) * (n - len(ta)) < tb + (0,) * (n - len(tb))


def _outdated(message: str) -> E3DError:
    return E3DError(
        "bridge_outdated",
        message,
        hint="Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.",
        docs_anchor="bridge_outdated",
    )


def bridge_status(upstream: Upstream) -> Dict[str, Any]:
    """Check the in-app bridge via ``e3db_health`` and return ``{bridge_version, features}``.

    Raises :class:`E3DError` ``bridge_missing`` when ``e3db_health`` is absent from the
    upstream ``tools/list``, and ``bridge_outdated`` when the reported version is lower than
    :data:`BRIDGE_MIN_VERSION`, a name in :data:`REQUIRED_FEATURES` is missing, or the health
    reply is unusable. Transport errors from the upstream propagate unchanged.
    """
    names = {t.get("name") for t in upstream.list_tools()}
    if HEALTH_TOOL not in names:
        raise E3DError(
            "bridge_missing",
            f"Upstream has no {HEALTH_TOOL} tool; the E3dBridge is not loaded.",
            hint="Install bridge/E3dBridge.cs into Emulate3D (see bridge/README.md) and restart its MCP server.",
            docs_anchor="bridge_missing",
        )
    result = upstream.call(HEALTH_TOOL)
    if not result.ok:
        raise _outdated(f"{HEALTH_TOOL} failed: {result.error_message}")
    try:
        payload = json.loads(result.value) if isinstance(result.value, str) else result.value
        version = str(payload["bridge_version"])
        features = [str(f) for f in payload["features"]]
        too_old = _version_lt(version, BRIDGE_MIN_VERSION)
    except (ValueError, KeyError, TypeError) as exc:
        raise _outdated(f"{HEALTH_TOOL} returned an unexpected reply: {result.raw_text[:200]}") from exc
    if too_old:
        raise _outdated(f"Bridge version {version} is older than required {BRIDGE_MIN_VERSION}.")
    missing = [f for f in REQUIRED_FEATURES if f not in features]
    if missing:
        raise _outdated(f"Bridge {version} lacks required features: {', '.join(missing)}.")
    return {"bridge_version": version, "features": features}


def load_bridge_sources(names: Tuple[str, ...] = BRIDGE_SOURCE_FILES) -> List[Dict[str, str]]:
    """Return bundled bridge files as ``[{"Name", "Source"}]`` for ``modify_source_within_project``.

    ``names`` defaults to the E3dBridge project's files; see :func:`load_restart_sources` for the restart project.
    Reads ``bridge/`` next to the repository checkout when present, otherwise the ``bridge`` package data
    installed with the wheel.
    """
    repo_dir = Path(__file__).resolve().parents[1] / "bridge"
    out: List[Dict[str, str]] = []
    for name in names:
        local = repo_dir / name
        if local.is_file():
            text = local.read_text(encoding="utf-8")
        else:
            text = resources.files("bridge").joinpath(name).read_text(encoding="utf-8")
        out.append({"Name": name, "Source": text})
    return out


def load_restart_sources() -> List[Dict[str, str]]:
    """Return the E3dBridgeRestart project's files (``.cs`` and ``.csproj``) as ``[{"Name", "Source"}]``."""
    return load_bridge_sources(RESTART_SOURCE_FILES)


def parse_compile_errors(*texts: Optional[str]) -> List[str]:
    """Return the lines containing ``error CS<digits>`` from the first of ``texts`` that has any."""
    for text in texts:
        if not text:
            continue
        found = [ln.strip()[:400] for ln in text.splitlines() if _CS_ERROR.search(ln)]
        if found:
            return found
    return []


def _compile_bridge(
    upstream: Upstream, project: str = "E3dBridge", sources: Optional[List[Dict[str, str]]] = None
) -> Optional[E3DError]:
    """Inject and compile one bridge script project. Returns None on a clean compile, else the error to raise.

    ``project`` defaults to ``E3dBridge`` (``sources`` default to its files); the restart project passes its own.
    A compile error gives ``bridge_compile_failed`` (first :data:`MAX_COMPILE_ERRORS` lines); any other
    failure of the call is returned as a plain message for the caller to wrap.
    """
    if sources is None:
        sources = load_bridge_sources()
    args = {"script": {"Name": project, "Type": 0, "Sources": sources}}
    res = upstream.call(COMPILE_TOOL, args, timeout_s=COMPILE_TIMEOUT_S)
    value_text = res.value if isinstance(res.value, str) else ""
    decoded_raw = res.raw_text.replace("\\r", "").replace("\\n", "\n")
    errors = parse_compile_errors(res.error_message, value_text, res.raw_text, decoded_raw)
    if errors:
        shown = errors[:MAX_COMPILE_ERRORS]
        more = f" (first {len(shown)} of {len(errors)})" if len(errors) > len(shown) else ""
        return E3DError(
            "bridge_compile_failed",
            f"{project} failed to compile{more}; the MCP server was NOT restarted. " + " | ".join(shown),
            hint="Fix the bridge source and run e3d_bridge ensure again. Do not restart the web server: "
            "a restart after a failed compile drops all custom tools.",
            docs_anchor="bridge_compile_failed",
            state={"errors": shown, "total_errors": len(errors)},
        )
    if not res.ok:
        return E3DError(
            "app_not_responding",
            f"{COMPILE_TOOL} failed: {res.error_message}",
            hint="Check that Emulate3D has a document open and its MCP server is running.",
            docs_anchor="app_not_responding",
        )
    return None


def _poll_for_bridge(
    upstream: Upstream,
    timeout_s: float,
    interval_s: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Tuple[Optional[Dict[str, Any]], Optional[E3DError]]:
    """Poll ``tools/list`` / ``e3db_health`` until the expected bridge answers or ``timeout_s`` passes."""
    deadline = clock() + timeout_s
    last: Optional[E3DError] = None
    while True:
        upstream.reset_session()  # a restarted server has forgotten our session
        try:
            return bridge_status(upstream), None
        except E3DError as exc:
            last = exc
        if clock() >= deadline:
            return None, last
        sleep(interval_s)


_SCRIPT_ENTRY = re.compile(r"^(?P<name>.+?)\s*\((?P<type>JScript|CSharp|Project)\)$")


def parse_scripts(value: Any) -> Optional[List[Tuple[str, str]]]:
    """Parse a ``get_scripts`` reply (``"Name (Type), Name (Type)"``) into ``[(name, type)]``.

    Returns None when the reply is not in that shape (fail closed): not text or a list of text, no entries,
    or any entry that is not ``Name (JScript|CSharp|Project)``.
    """
    if isinstance(value, str):
        entries = [e.strip() for e in value.split(",")]
    elif isinstance(value, list) and all(isinstance(e, str) for e in value):
        entries = [e.strip() for e in value]
    else:
        return None
    entries = [e for e in entries if e]
    out: List[Tuple[str, str]] = []
    for entry in entries:
        m = _SCRIPT_ENTRY.match(entry)
        if not m:
            return None
        out.append((m.group("name").strip(), m.group("type")))
    return out or None


def _scripts_listing(upstream: Upstream) -> Tuple[Optional[List[Tuple[str, str]]], str]:
    """Call ``get_scripts``: ``(scripts, "")`` on success, else ``(None, reason)``.

    ``reason`` is ``get_scripts_failed`` or ``get_scripts_unparsable``. An empty body (``empty upstream result``
    that is not ``is_error``) means the document has no scripts and gives ``([], "")``. An ``is_error`` reply,
    a transport error or an unparsable reply fails closed.
    """
    try:
        res = upstream.call(SCRIPTS_TOOL, {})
    except E3DError:
        return None, "get_scripts_failed"
    if not res.ok:
        if res.error_message == EMPTY_RESULT_MESSAGE and not res.is_error:
            return [], ""
        return None, "get_scripts_failed"
    scripts = parse_scripts(res.value)
    if scripts is None:
        return None, "get_scripts_unparsable"
    return scripts, ""


def _scripted_test_gate(upstream: Upstream, run_document_tests: bool) -> Tuple[bool, List[str], str]:
    """Decide whether ``run_scripted_tests`` may run: ``(allowed, blocking_projects, reason)``.

    ``reason`` is "" when allowed, else ``other_projects``, ``get_scripts_failed`` or ``get_scripts_unparsable``.
    Fails closed: a failed or unparsable ``get_scripts`` never allows the run, even with ``run_document_tests``.
    An empty ``get_scripts`` body means no scripts (see :func:`_scripts_listing`).
    """
    scripts, reason = _scripts_listing(upstream)
    if scripts is None:
        return False, [], reason
    blocking = [name for name, kind in scripts if kind == "Project" and name not in BRIDGE_PROJECTS]
    if blocking and not run_document_tests:
        return False, blocking, "other_projects"
    return True, blocking, ""


def _candidate_hosts(upstream: Upstream) -> List[str]:
    """Return the ``enumerate_document`` visual names in reply order. Raises ``ValueError`` on a bad reply."""
    res = upstream.call(ENUMERATE_TOOL, {})
    if not res.ok:
        raise ValueError(f"{ENUMERATE_TOOL} failed: {res.error_message}")
    if not isinstance(res.value, list):
        raise ValueError(f"{ENUMERATE_TOOL} returned an unexpected reply")
    return [v["Name"] for v in res.value if isinstance(v, dict) and isinstance(v.get("Name"), str) and v["Name"]]


def _create_project(upstream: Upstream, project: str, hosts: List[str], used: Optional[set] = None) -> str:
    """Create the empty C# script project ``project`` on the first visual that has no script; return its name.

    Candidates are tried in order; ``Visual already has a script`` moves to the next one (at most
    :data:`MAX_HOST_TRIES` calls). ``used`` collects hosts known to have a script (given one or refused in this run); they are not retried.
    Any other failure, or no free visual, raises ``bridge_missing``.
    """
    used = used if used is not None else set()
    for host in [h for h in hosts if h not in used][:MAX_HOST_TRIES]:
        args = {"options": {"Visual": {"Name": host}, "Name": project, "CSharpType": 0}}
        res = upstream.call(CREATE_PROJECT_TOOL, args, timeout_s=COMPILE_TIMEOUT_S)
        if res.ok:
            used.add(host)
            return host
        if (res.error_message or "").strip() == VISUAL_HAS_SCRIPT:
            used.add(host)
            continue
        raise E3DError(
            "bridge_missing",
            f"Creating the {project} script project on {host!r} failed: {res.error_message}",
            hint="Check that Emulate3D has a document open, then run e3d_bridge ensure again.",
            docs_anchor="bridge_missing",
        )
    raise E3DError(
        "bridge_missing",
        f"no script-free visual to host {project}",
        hint="Every visual tried already has a script (one script per visual). Add a visual without a script "
        "to the document, then run e3d_bridge ensure again.",
        docs_anchor="bridge_missing",
    )


def _run_armed_restart(upstream: Upstream, arm_dir: Path) -> bool:
    """Arm the restart test, run every scripted test, and report whether the test acknowledged its nonce.

    The arm file is always removed afterwards (the test deletes it itself when it fires), so it is never
    left behind to restart the server on a later run. A failed call counts as not acknowledged.
    """
    nonce = uuid.uuid4().hex
    arm_path = arm_dir / ARM_FILE_NAME
    try:
        arm_dir.mkdir(parents=True, exist_ok=True)
        arm_path.write_text(
            json.dumps({"nonce": nonce, "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}),
            encoding="utf-8",
        )
        try:
            res = upstream.call(TESTS_TOOL, {}, timeout_s=COMPILE_TIMEOUT_S)
        except E3DError:
            return False
        value_text = res.value if isinstance(res.value, str) else json.dumps(res.value)
        return RESTART_MARKER + nonce in res.raw_text or RESTART_MARKER + nonce in value_text
    except OSError:
        return False
    finally:
        try:
            arm_path.unlink()
        except OSError:
            pass


def _restart_with_scripted_test(
    upstream: Upstream, run_document_tests: bool, arm_dir: Path
) -> Dict[str, Any]:
    """Try the scripted-test restart. Returns ``{"restart", "blocking_projects", "reason"}``.

    ``restart`` is "scripted_test" when the test acknowledged its nonce, else "manual".
    """
    allowed, blocking, reason = _scripted_test_gate(upstream, run_document_tests)
    if allowed:
        if _run_armed_restart(upstream, arm_dir):
            return {"restart": "scripted_test", "blocking_projects": blocking, "reason": ""}
        reason = "nonce_missing"
    return {"restart": "manual", "blocking_projects": blocking, "reason": reason}


def _manual_hint(blocking: List[str], reason: str) -> str:
    """Return the manual Web Configuration hint, with why the scripted-test restart was not used."""
    if reason == "other_projects":
        names = ", ".join(blocking)
        return (f"{_MANUAL_RESTART_HINT} The scripted-test restart was not used because the document has other "
                f"script projects with tests ({names}); pass run_document_tests=True to let ensure run every "
                "scripted test in the document.")
    if reason:
        return f"{_MANUAL_RESTART_HINT} The scripted-test restart did not work ({reason})."
    return _MANUAL_RESTART_HINT


def ensure_bridge(
    upstream: Upstream,
    timeout_s: float = ENSURE_TIMEOUT_S,
    poll_interval_s: float = ENSURE_POLL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    run_document_tests: bool = False,
    arm_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Make sure the in-app bridge is present and current.

    When :func:`bridge_status` is ok this is a no-op: ``{"status": "ok", "changed": False, ...}``.
    Otherwise the bundled source is injected with ``modify_source_within_project``. Any ``error CS`` line
    raises ``bridge_compile_failed`` (first 10 errors) and nothing is restarted.

    With an old bridge present (``bridge_outdated``) the clean compile is followed by ``e3db_restart_mcp``.
    With no bridge (``bridge_missing``) there is no tool to restart the server, so ``E3dBridgeRestart`` is
    compiled too and, when ``get_scripts`` lists no ``Project`` other than the two bridge projects (or
    ``run_document_tests`` is True), the restart test is armed in ``arm_dir`` (default :data:`ARM_DIR`) and
    ``run_scripted_tests`` runs it. Otherwise the operator must restart the web server (Web Configuration ->
    Stop/Start). The result and error state then carry ``restart`` ("scripted_test" | "manual") and
    ``blocking_projects``. Then ``tools/list`` is polled until ``e3db_health`` reports the expected version,
    or ``timeout_s`` passes (``bridge_missing`` / ``bridge_outdated``).
    ``modify_source_within_project`` only edits an existing script project, so before compiling ``ensure`` calls
    ``get_scripts`` and, for each of ``E3dBridge`` and (on the ``bridge_missing`` path) ``E3dBridgeRestart`` that is
    not listed under any script type, calls ``create_c_sharp_project`` on the first ``enumerate_document`` visual
    without a script (one script per visual; at most :data:`MAX_HOST_TRIES` tries). The template file it creates
    (``<project>.cs``) is overwritten by the bundled source. No host gives ``bridge_missing``. If ``get_scripts``
    itself fails or is unparsable nothing is created and the compile goes ahead as before.
    Returns ``{"status": "ok", "changed": True, "created": {project: host}, bridge_version, features}`` on
    success (``created`` is empty when nothing was created).
    """
    try:
        return {"status": "ok", "changed": False, "created": {}, **bridge_status(upstream)}
    except E3DError as before:
        if before.code not in ("bridge_missing", "bridge_outdated"):
            raise
        initial = before
    old_present = initial.code == "bridge_outdated"
    projects = [("E3dBridge", None)] if old_present else [("E3dBridge", None), (RESTART_PROJECT, load_restart_sources())]
    listed, _ = _scripts_listing(upstream)
    present = {name for name, _kind in listed} if listed is not None else set(BRIDGE_PROJECTS)
    created: Dict[str, str] = {}
    hosts: Optional[List[str]] = None
    occupied: set = set()
    for project, sources in projects:
        if project not in present:
            try:
                if hosts is None:
                    hosts = _candidate_hosts(upstream)
            except ValueError as exc:
                raise E3DError("bridge_missing", f"no script-free visual to host {project} ({exc})",
                               hint="Check that Emulate3D has a document open.", docs_anchor="bridge_missing") from exc
            created[project] = _create_project(upstream, project, hosts, occupied)
        failure = _compile_bridge(upstream, project, sources)
        if failure is None:
            continue
        if failure.code == "bridge_compile_failed":
            raise failure
        raise E3DError(initial.code, f"{initial.message} Installing it failed: {failure.message}",
                       hint=initial.hint, docs_anchor=initial.docs_anchor) from failure
    restart_hint = ""
    extra: Dict[str, Any] = {"created": created}
    if old_present:
        try:
            names = {t.get("name") for t in upstream.list_tools()}
            if RESTART_TOOL in names:
                upstream.call(RESTART_TOOL, {}, timeout_s=COMPILE_TIMEOUT_S)
            else:
                restart_hint = _MANUAL_RESTART_HINT
        except E3DError:
            restart_hint = _MANUAL_RESTART_HINT  # the server may already be going down; keep polling
    else:
        outcome = _restart_with_scripted_test(upstream, run_document_tests, arm_dir or ARM_DIR)
        extra.update(restart=outcome["restart"], blocking_projects=outcome["blocking_projects"])
        if outcome["restart"] == "manual":
            restart_hint = _manual_hint(outcome["blocking_projects"], outcome["reason"])
            extra["restart_reason"] = outcome["reason"]
    status, last = _poll_for_bridge(upstream, timeout_s, poll_interval_s, sleep, clock)
    if status is not None:
        return {"status": "ok", "changed": True, **status, **extra}
    code = last.code if last is not None and last.code in ("bridge_missing", "bridge_outdated") else initial.code
    raise E3DError(
        code,
        f"The bridge compiled but e3db_health did not report the expected version {BRIDGE_MIN_VERSION} "
        f"within {timeout_s:g}s ({last.message if last else 'no answer'}).",
        hint=restart_hint or _MANUAL_RESTART_HINT,
        docs_anchor=code,
        state=extra or None,
    )


_MANUAL_RESTART_HINT = (
    "The bridge compiled. Restart the Emulate3D web server so it registers: Web Configuration -> Stop, then "
    "Start. Then run e3d_bridge(action='status') to confirm."
)


def run_bridge(upstream: Upstream, audit: Any, state: "DocumentState", action: str,
               run_document_tests: bool = False) -> Dict[str, Any]:
    """Run an ``e3d_bridge`` action: ``status`` or ``ensure``; one audit line for ``ensure``.

    ``run_document_tests`` lets ``ensure`` run every scripted test in the open document (see
    :func:`ensure_bridge`). Returns ``{"status": "ok", ...}``. Typed refusals: ``unknown_argument`` / ``invalid_value`` (bad action),
    ``bridge_missing``, ``bridge_outdated``, ``bridge_compile_failed``.

    Installing the bridge is not unsaved AI work. Before ``ensure`` the document status is read (an unreadable
    status counts as not clean). When the document was clean and ensure succeeds, ``state.mark_clean(...,
    reason="bridge_install")`` follows the audit line; otherwise nothing is marked and earlier AI work still
    blocks ``open``/``open_copy``.
    """
    guard.check_mutation("e3d_bridge", {"action": action, "run_document_tests": run_document_tests})
    if not isinstance(run_document_tests, bool):
        raise E3DError("invalid_value", f"run_document_tests must be true or false. {guard.NOTHING_WRITTEN}",
                       hint="Pass run_document_tests=True or leave it out.", docs_anchor="invalid_value")
    if action not in BRIDGE_ACTIONS:
        raise E3DError("invalid_value", f"Unknown action {action!r}. {guard.NOTHING_WRITTEN}",
                       hint=f"action is one of: {', '.join(BRIDGE_ACTIONS)}.", docs_anchor="invalid_value",
                       did_you_mean=list(BRIDGE_ACTIONS))
    if action == "status":
        return {"status": "ok", **bridge_status(upstream)}
    from service import document  # late: service.document imports this module

    clean_before, doc_path = document.clean_before_install(upstream, audit, state)
    started = time.monotonic()
    outcome, code = "error", None
    succeeded = False
    try:
        result = ensure_bridge(upstream, run_document_tests=run_document_tests)
        outcome = "changed" if result.get("changed") else "noop"
        succeeded = True
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_bridge", action, outcome, code=code, ms=(time.monotonic() - started) * 1000)
        if succeeded:
            document.mark_bridge_installed(audit, state, clean_before, doc_path)
