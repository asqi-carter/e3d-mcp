"""Parsing and shaping helpers plus the scene tools (find, get, set).

The parse/shape helpers are pure. ``find_visuals``, ``get_props`` and ``set_props`` are the only
functions here that do I/O: they take an :class:`Upstream` (and an :class:`AuditLog`) explicitly.
"""
from __future__ import annotations

import difflib
import json
import re
import time
from typing import Any, Dict, List, Mapping, Optional

from service import guard
from service.audit import AuditLog
from service.errors import ERROR_CODES, E3DError
from service.upstream import Upstream, UpstreamResult

MAX_VISUAL_NAMES = 50
MAX_SNAPSHOT_CHARS = 4000

_SERVER_LINE = re.compile(r"^\s*Server:\s*(?P<name>.*?)\s*,\s*Connected:\s*(?P<connected>\w+)\s*$", re.I)
_PERMISSION_LINE = re.compile(r"^(?P<name>Allow\w+):\s*(?P<state>\w+)\s*$")
_SKILL_LINE = re.compile(r"^  (?P<name>[A-Za-z0-9_.-]+):\s")


def parse_servers(text: str) -> List[Dict[str, Any]]:
    """Parse the ``list_servers`` CRLF table into ``[{name, connected}]``.

    Lines that do not look like ``Server: <name>, Connected: <bool>`` are skipped.
    """
    servers: List[Dict[str, Any]] = []
    for line in text.splitlines():
        m = _SERVER_LINE.match(line)
        if m:
            servers.append({"name": m["name"], "connected": m["connected"].lower() == "true"})
    return servers


def cap_text(text: str, limit: int = MAX_SNAPSHOT_CHARS) -> Dict[str, Any]:
    """Return ``{text, truncated}`` with ``text`` cut to at most ``limit`` characters."""
    if len(text) <= limit:
        return {"text": text, "truncated": False}
    return {"text": text[:limit], "truncated": True}


def summarise_visuals(items: Any, limit: int = MAX_VISUAL_NAMES) -> Dict[str, Any]:
    """Summarise an ``enumerate_document`` result as ``{visual_count, names, truncated}``.

    Raises ``ValueError`` if ``items`` is not a list.
    """
    if not isinstance(items, list):
        raise ValueError("enumerate_document did not return a list")
    names = [str(i.get("Name", "")) if isinstance(i, dict) else str(i) for i in items]
    return {"visual_count": len(names), "names": names[:limit], "truncated": len(names) > limit}


def parse_capabilities(text: str) -> Dict[str, Any]:
    """Parse ``get_capabilities`` text into ``{permissions: {name: allowed}, skills: [names]}``."""
    permissions: Dict[str, bool] = {}
    skills: List[str] = []
    in_skills = False
    for line in text.splitlines():
        if line.strip().lower().startswith("available skills"):
            in_skills = True
            continue
        if in_skills:
            m = _SKILL_LINE.match(line)
            if m:
                skills.append(m["name"])
            continue
        m = _PERMISSION_LINE.match(line.strip())
        if m:
            permissions[m["name"]] = m["state"].lower() == "allowed"
    return {"permissions": permissions, "skills": skills}


def build_health(
    service_version: str,
    upstream_url: str,
    server_info: Optional[Dict[str, Any]],
    tool_count: Optional[int],
) -> Dict[str, Any]:
    """Shape the ``e3d_health`` payload. ``server_info`` is None when upstream is unreachable."""
    reachable = server_info is not None
    version = (server_info or {}).get("version")
    return {
        "ok": reachable,
        "service_version": service_version,
        "upstream_url": upstream_url,
        "upstream_reachable": reachable,
        "upstream_server_version": version,
        "tool_count": tool_count,
    }


# ---- scene tools: find / get / set ----

DEFAULT_FIND_LIMIT = 50
MAX_FIND_LIMIT = 200
GET_PROPS_TOOL = "e3db_get_props"
SET_PROPS_TOOL = "e3db_set_props"

_CODE_PREFIX = re.compile(r"^(?P<code>[a-z_]+):\s*(?P<msg>.*)$", re.S)
_AVAILABLE = re.compile(r"\s*Available:\s*\[(?P<names>.*?)\]\.?", re.S)
_ALLOWED = re.compile(r"Allowed:\s*\[(?P<names>.*?)\]", re.S)
_HINTS = {
    "unknown_property": "Call e3d_get with a name from did_you_mean, or read the visual's properties first.",
    "readonly_property": "Choose a writable property; read_only is reported by e3d_get.",
    "invalid_value": "Use an invariant-culture value; enum properties take one of the allowed names.",
    "unknown_argument": "Use the exact visual name from e3d_find.",
    "bridge_outdated": "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.",
    "app_not_responding": "Emulate3D may be busy; check the application window.",
    "capability_missing": "The app lacks a capability the call needs (the Omniverse connector, or the store sign-in to install it); "
                          "see e3d_record action=connector and connector_install. Nothing is installed or typed for you.",
}
HEALTH_TOOL = "e3db_health"
_BRIDGE_ENSURE_HINTS = {
    "bridge_missing": 'The in-app bridge is not loaded; run e3d_bridge(action="ensure") to install it.',
    "bridge_outdated": 'The in-app bridge lacks this tool; run e3d_bridge(action="ensure") to update it.',
}


def _suggest_names(name: str, candidates: List[str], n: int = 5) -> List[str]:
    """Return up to ``n`` candidates close to ``name`` (fuzzy or substring), else the first few."""
    low = name.lower()
    close = difflib.get_close_matches(name, candidates, n=n, cutoff=0.5)
    subs = [c for c in candidates if low and (low in c.lower() or c.lower() in low) and c not in close]
    return (close + subs)[:n] or candidates[:n]


def _unknown_tool_error(message: str, upstream: Optional[Upstream]) -> E3DError:
    """Classify an unknown ``e3db_*`` tool reply from the upstream ``tools/list``.

    ``bridge_missing`` when ``tools/list`` has no ``e3db_health`` (no bridge loaded), else ``bridge_outdated``
    (a bridge is loaded but is too old to know the tool). Without an ``upstream``, or if ``tools/list`` itself
    fails, the bridge is assumed present, so ``bridge_outdated``. Both hints say to run ``e3d_bridge(action="ensure")``.
    """
    code = "bridge_outdated"
    if upstream is not None:
        try:
            if HEALTH_TOOL not in {t.get("name") for t in upstream.list_tools()}:
                code = "bridge_missing"
        except E3DError:
            pass
    return E3DError(code, message, hint=_BRIDGE_ENSURE_HINTS[code], docs_anchor=code)


def bridge_error(message: str, visual: Optional[str] = None, prop: Optional[str] = None,
                 upstream: Optional[Upstream] = None) -> E3DError:
    """Translate a bridge ``"<code>: <message>"`` failure into a typed :class:`E3DError`.

    An ``Available: [..]`` list becomes ``did_you_mean`` (fuzzy-matched on ``prop``) and an
    ``Allowed: [..]`` list (enum names) becomes ``did_you_mean`` as is. Text without a known
    code prefix becomes ``bridge_missing`` / ``bridge_outdated`` for an unknown ``e3db_*`` tool reply (see
    :func:`_unknown_tool_error`; pass ``upstream`` to tell them apart), ``bridge_outdated`` for any other unknown
    tool, else ``app_not_responding``.
    """
    m = _CODE_PREFIX.match(message.strip())
    if not m or m["code"] not in ERROR_CODES:
        low = message.lower()
        if "unknown tool" in low and "e3db_" in low:
            return _unknown_tool_error(message, upstream)
        code = "bridge_outdated" if "unknown tool" in message.lower() else "app_not_responding"
        return E3DError(code, message, hint=_HINTS[code], docs_anchor=code)
    code, text = m["code"], m["msg"]
    did_you_mean: Optional[List[str]] = None
    avail = _AVAILABLE.search(text)
    if avail:
        names = [n.strip() for n in avail["names"].split(",") if n.strip()]
        did_you_mean = _suggest_names(prop or "", names)
        text = _AVAILABLE.sub("", text).strip()
    allowed = _ALLOWED.search(text)
    if allowed:
        did_you_mean = [n.strip() for n in allowed["names"].split(",") if n.strip()]
    return E3DError(code, text, hint=_HINTS.get(code, ""), docs_anchor=code, did_you_mean=did_you_mean)


def _bridge_json(res: UpstreamResult, visual: str, prop: Optional[str] = None,
                 upstream: Optional[Upstream] = None) -> Any:
    """Return the decoded JSON payload of a bridge call, or raise the typed error."""
    if not res.ok:
        raise bridge_error(res.error_message or "empty bridge result", visual, prop, upstream)
    try:
        return json.loads(res.value) if isinstance(res.value, str) else res.value
    except ValueError as exc:
        raise E3DError(
            "bridge_outdated", f"Bridge returned unparseable JSON: {res.raw_text[:200]}",
            hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated",
        ) from exc


def _visual_names(upstream: Upstream) -> List[str]:
    """Distinct visual names from ``enumerate_document``; empty if that call fails."""
    try:
        res = upstream.call("enumerate_document", {})
    except E3DError:
        return []
    if not res.ok or not isinstance(res.value, list):
        return []
    return list(dict.fromkeys(str(i.get("Name", "")) for i in res.value if isinstance(i, dict)))


def _call_bridge(upstream: Upstream, tool: str, args: Dict[str, Any], visual: str) -> Any:
    """Call a bridge tool once; map failures to typed errors (unknown visual gets suggestions)."""
    res = upstream.call(tool, args)
    if res.ok:
        return _bridge_json(res, visual)
    # The bridge names the offending property in quotes; use it for did_you_mean ranking.
    quoted = re.search(r"property '([^']*)'", res.error_message or "")
    err = bridge_error(res.error_message or "empty bridge result", visual, quoted[1] if quoted else None, upstream)
    if err.code == "unknown_argument" and "Visual '" in err.message:
        err.did_you_mean = _suggest_names(visual, _visual_names(upstream)) or None
    raise err


def find_visuals(
    upstream: Upstream,
    name_contains: str,
    limit: int = DEFAULT_FIND_LIMIT,
    cursor: Optional[str] = None,
) -> Dict[str, Any]:
    """Page over ``enumerate_document``: visuals whose name contains ``name_contains`` (case-insensitive).

    ``cursor`` is the opaque ``next_cursor`` of the previous page. Returns
    ``{matches: [{name, id, location}], total, truncated, next_cursor}``; ``next_cursor`` is None
    on the last page. Raises ``invalid_value`` for a bad limit or cursor.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_FIND_LIMIT:
        raise E3DError("invalid_value", f"limit must be an integer in 1..{MAX_FIND_LIMIT}.",
                       hint="Page with next_cursor instead of a larger limit.", docs_anchor="invalid_value")
    try:
        offset = int(cursor) if cursor not in (None, "") else 0
        if offset < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise E3DError("invalid_value", f"cursor {cursor!r} is not a cursor returned by e3d_find.",
                       hint="Pass next_cursor from the previous page unchanged.", docs_anchor="invalid_value") from None
    res = upstream.call("enumerate_document", {})
    if not res.ok:
        raise bridge_error(res.error_message or "empty upstream result", upstream=upstream)
    if not isinstance(res.value, list):
        raise E3DError("app_not_responding", "enumerate_document did not return a list.",
                       hint=_HINTS["app_not_responding"], docs_anchor="app_not_responding")
    needle = (name_contains or "").lower()
    hits = [i for i in res.value if isinstance(i, dict) and needle in str(i.get("Name", "")).lower()]
    page = hits[offset:offset + limit]
    end = offset + len(page)
    truncated = end < len(hits)
    return {
        "matches": [
            {"name": str(i.get("Name", "")), "id": i.get("Id"), "location": i.get("WorldLocation")}
            for i in page
        ],
        "total": len(hits),
        "truncated": truncated,
        "next_cursor": str(end) if truncated else None,
    }


def _check_visual_props(visual: Any, properties: Any, as_map: bool) -> None:
    """Raise ``invalid_value`` unless ``visual`` is a non-empty string and ``properties`` is well formed."""
    what = "a non-empty object of property name -> value" if as_map else "a non-empty list of property names"
    ok_type = isinstance(properties, Mapping) if as_map else isinstance(properties, (list, tuple))
    if not isinstance(visual, str) or not visual.strip() or not ok_type or not properties \
            or not all(isinstance(k, str) and k for k in properties):
        raise E3DError("invalid_value", f"visual must be a non-empty string and properties {what}.",
                       hint="Example: visual='Line3', properties=" + ("{'Speed': '0.5'}" if as_map else "['Speed']"),
                       docs_anchor="invalid_value")


UPSTREAM_GET_TOOL = "get_property"


def _entries(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Normalise the ``e3db_get_props`` reply into ``{prop: {value, type, read_only[, custom][, aspect]}}``."""
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in payload.items():
        if isinstance(v, dict):
            out[str(k)] = {"value": v.get("value"), "type": v.get("type"), "read_only": bool(v.get("read_only"))}
            if v.get("custom"):
                out[str(k)]["custom"] = True
            if v.get("aspect"):
                out[str(k)]["aspect"] = v["aspect"]
    return out


def _bridge_props(upstream: Upstream, visual: str, properties: List[str]) -> Dict[str, Dict[str, Any]]:
    payload = _call_bridge(upstream, GET_PROPS_TOOL, {"visual": visual, "properties": list(properties)}, visual)
    if not isinstance(payload, dict):
        raise E3DError("bridge_outdated", f"{GET_PROPS_TOOL} returned an unexpected reply.",
                       hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
    return _entries(payload)


def _upstream_read(upstream: Upstream, visual: str, name: str) -> Optional[Dict[str, Any]]:
    """Read one property through the built-in ``get_property``; ``None`` when it cannot read it (read only, never writes)."""
    try:
        res = upstream.call(UPSTREAM_GET_TOOL, {"visual": {"Name": visual}, "propertyName": name})
    except E3DError:
        return None
    if not res.ok or res.value is None:
        return None
    return {"value": res.value if isinstance(res.value, str) else json.dumps(res.value), "type": None,
            "read_only": None, "source": "upstream"}


def get_props(upstream: Upstream, visual: str, properties: List[str],
              upstream_fallback: bool = True) -> Dict[str, Dict[str, Any]]:
    """Read ``properties`` of ``visual`` with ONE ``e3db_get_props`` call.

    Returns ``{prop: {value, type, read_only}}``; a custom property or dynamic member the bridge's property
    descriptors do not list also carries ``custom: True`` (``type`` is the type of its value) and an aspect property
    carries ``aspect: <aspect type>``. When the bridge answers ``unknown_property`` each name is retried alone, and a
    name the bridge still does not know is read through the built-in upstream ``get_property`` and returned as
    ``{value, type: None, read_only: None, source: "upstream"}``; if the upstream cannot read it either, the original
    ``unknown_property`` (with ``did_you_mean``) is raised. ``upstream_fallback=False`` turns the fallback off (a caller that
    resolves names for a write, such as replay's check, must not accept a read-only upstream value). Writes never fall back. Raises ``unknown_argument`` for an
    unknown visual.
    """
    if isinstance(properties, str):
        properties = [properties]
    _check_visual_props(visual, properties, as_map=False)
    try:
        return _bridge_props(upstream, visual, properties)
    except E3DError as first:
        if first.code != "unknown_property" or not upstream_fallback:
            raise
        out: Dict[str, Dict[str, Any]] = {}
        for name in dict.fromkeys(properties):
            try:
                out.update(_bridge_props(upstream, visual, [name]))
            except E3DError as exc:
                if exc.code != "unknown_property":
                    raise
                entry = _upstream_read(upstream, visual, name)
                if entry is None:
                    raise first from None
                out[name] = entry
        return out


def _as_text(value: Any) -> str:
    """Render a property value as the invariant-culture text the bridge expects.

    A 3-number list/tuple (a Vector3 such as ``WorldLocation``) becomes ``(x,y,z)``.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(
            isinstance(c, (int, float)) and not isinstance(c, bool) for c in value):
        return "(" + ",".join(repr(float(c)) if isinstance(c, float) else str(c) for c in value) + ")"
    return str(value)


def _set_result(visual: str, row: Mapping[str, Any], dry_run: bool) -> Dict[str, Any]:
    """Shape one bridge row into the verified-write result for ``visual.property``."""
    verified = bool(row.get("verified")) and not dry_run
    error = row.get("error")
    if not dry_run and not verified and not error:
        error = "read-back did not match the requested value"
    return {
        "status": "dry_run" if dry_run else ("ok" if verified else "unverified"),
        "target": f"{visual}.{row.get('property')}",
        "written": bool(row.get("written")) and not dry_run,
        "before": row.get("before"),
        "observed": None if dry_run else row.get("after"),
        "verified": verified,
        "verificationError": None if verified or dry_run else error,
        "evidence": {"method": "none" if dry_run else "readback"},
    }


def _audit_target(visual: str, names: List[str]) -> str:
    """Audit target: ``Visual.Prop`` or ``Visual.{A,B}`` (names only, never values)."""
    return f"{visual}.{names[0]}" if len(names) == 1 else f"{visual}.{{{','.join(names)}}}"


ACTUATOR_WARNING = (
    "{visual}.IsActivated was written while the model is not running. A lift only moves while model time advances "
    "(about 0.2 s), so a reset before it moves can leave the blade looking raised while loads pass under it. "
    "Run the model briefly before any reset, or write the blade only while running or after a reset."
)


def _actuator_check(upstream: Upstream, visual: str) -> Optional[Dict[str, Any]]:
    """Lift-actuator guard for an ``IsActivated`` write: ``{warnings, blade_state}`` or ``None`` (nothing to say).

    Reads ``e3db_status``; when the model is not running, reads ``BladeState`` once with ``e3db_get_props``. A visual
    without ``BladeState``, a running model or any read failure gives ``None``: the guard never refuses or fails the write.
    """
    try:
        state = _call_bridge(upstream, "e3db_status", {}, visual)
        if not isinstance(state, dict) or state.get("running") is not False:
            return None
        blade = _bridge_props(upstream, visual, ["BladeState"]).get("BladeState")
    except E3DError:
        return None
    if blade is None:
        return None
    return {"warnings": [ACTUATOR_WARNING.format(visual=visual)], "blade_state": blade.get("value")}


def _reset_warnings(actuators: Any) -> List[str]:
    """One sentence per inconsistent lift actuator in the bridge's reset reply ``actuators`` list."""
    out: List[str] = []
    for row in actuators if isinstance(actuators, list) else []:
        if not isinstance(row, dict):
            continue

        def show(state: Any) -> str:
            if not isinstance(state, dict) or "error" in state:
                return "unreadable" if isinstance(state, dict) else "unknown"
            return (f"IsActivated {state.get('is_activated')}, BladeState {state.get('blade_state')}"
                    f" (target {state.get('target_blade_state')})")

        out.append(
            f"{row.get('visual')} lift actuator is inconsistent: before the reset {show(row.get('before'))}, "
            f"after the reset {show(row.get('after'))}; write IsActivated only while running or after a reset."
        )
    return out


def set_props(
    upstream: Upstream,
    audit: AuditLog,
    visual: str,
    properties: Mapping[str, Any],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Set ``properties`` on ``visual`` through the guard and ``e3db_set_props``, verified by read-back.

    Returns ``{status, visual, dry_run, results}`` with one result per property in the
    ``{status, target, written, before, observed, verified, verificationError, evidence}`` shape;
    top-level ``status`` is ``ok`` only when every property verified (``dry_run`` for a dry run,
    otherwise ``unverified``). Unknown, read-only or invalid properties refuse the whole call before
    anything is written (typed :class:`E3DError`). Exactly one audit line is written per call.

    Lift-actuator guard: a real write of ``IsActivated`` to a visual that also has ``BladeState`` while the model is
    not running adds ``warnings`` (a lift only moves while model time advances) and the read-back ``blade_state``.
    Status and verification are unchanged and the guard never refuses the call.
    """
    started = time.monotonic()
    names = [str(k) for k in properties] if isinstance(properties, Mapping) else []
    target = _audit_target(str(visual), names) if names else str(visual)
    outcome, code = "error", None
    try:
        guard.check_mutation("e3d_set", {"visual": visual, "properties": properties, "dry_run": dry_run})
        _check_visual_props(visual, properties, as_map=True)
        payload = _call_bridge(
            upstream, SET_PROPS_TOOL,
            {"visual": visual, "properties": {k: _as_text(v) for k, v in properties.items()}, "dryRun": bool(dry_run)},
            visual,
        )
        if not isinstance(payload, list):
            raise E3DError("bridge_outdated", f"{SET_PROPS_TOOL} returned an unexpected reply.",
                           hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
        results = [_set_result(visual, row, bool(dry_run)) for row in payload if isinstance(row, dict)]
        if len(results) != len(names):
            raise E3DError("bridge_outdated", f"{SET_PROPS_TOOL} returned {len(results)} results for {len(names)} properties.",
                           hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
        if dry_run:
            status = "dry_run"
        else:
            status = "ok" if all(r["verified"] for r in results) else "unverified"
        outcome = status
        out: Dict[str, Any] = {"status": status, "visual": visual, "dry_run": bool(dry_run), "results": results}
        if not dry_run and "IsActivated" in names:
            extra = _actuator_check(upstream, visual)
            if extra:
                out.update(extra)
        return out
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_set", target, outcome, code=code, ms=(time.monotonic() - started) * 1000)


# ---- run control: e3d_run ----

RUN_ACTIONS = ("until", "for", "stop", "reset")
RUN_TOOLS = {
    "until": "e3db_run_until",
    "for": "e3db_run_for",
    "stop": "e3db_stop",
    "reset": "e3db_reset_safe",
}
MAX_RUN_SECONDS = 600.0
MAX_TIMEOUT_S = 600
RUN_MODES = ("Fast", "Normal")
FOR_TOLERANCE_S = 0.05
#: Extra wall seconds the HTTP call gets beyond the bridge's own timeout, so the bridge reports first.
RUN_HTTP_MARGIN_S = 30.0

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_COND_COUNTER = re.compile(rf"^\s*(?P<lhs>time|visuals)\s*>=\s*(?P<n>{_NUMBER})\s*$", re.I)
_COND_PROPERTY = re.compile(
    r"^\s*(?P<visual>[\w.\[\]]*?[\w\]])\.(?P<prop>\w+)\s*(?P<op>==|!=|>=|<=|>|<)\s*(?P<value>[^=<>!\s](?:.*\S)?)\s*$"
)
_RUN_CONDITION_HINT = (
    "Use 'time>=30', 'visuals>=5' or 'Visual.Property<op>value' with op one of ==, !=, >=, <=, >, <, "
    "e.g. 'Line3.PE1.IsBlocked==true'."
)


def _run_invalid(message: str, hint: str = "") -> E3DError:
    """Build the ``invalid_value`` refusal for e3d_run (nothing ran)."""
    return E3DError("invalid_value", f"{message} Nothing was run.", hint=hint, docs_anchor="invalid_value")


def validate_run_condition(condition: Any) -> str:
    """Return ``condition`` stripped if it matches the e3d_run grammar, else raise ``invalid_value``.

    Grammar: ``time>=N``, ``visuals>=N`` (N a number) or ``Visual.Property<op>value`` with ``op`` in
    ``== != >= <= > <`` and a non-empty value.
    """
    if not isinstance(condition, str) or not condition.strip():
        raise _run_invalid("until must be a non-empty condition string.", _RUN_CONDITION_HINT)
    text = condition.strip()
    if _COND_COUNTER.match(text) or _COND_PROPERTY.match(text):
        return text
    raise _run_invalid(f"condition {condition!r} is not valid.", _RUN_CONDITION_HINT)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


def validate_run_args(action: Any, until: Any, seconds: Any, mode: Any, timeout_s: Any) -> Dict[str, Any]:
    """Validate e3d_run arguments before any upstream call; return the normalised bridge arguments.

    Raises ``invalid_value`` for an unknown action, a missing/extra argument for the action, a bad
    condition, seconds outside (0, 600], a mode other than Fast/Normal or timeout_s outside 1..600.
    Returns ``{"tool", "args", "condition"}``.
    """
    if action not in RUN_ACTIONS:
        raise _run_invalid(f"action {action!r} is not one of {', '.join(RUN_ACTIONS)}.",
                           "Use until, for, stop or reset.")
    if until is not None and action != "until":
        raise _run_invalid(f"until is only used with action='until' (got action={action!r}).")
    if seconds is not None and action != "for":
        raise _run_invalid(f"seconds is only used with action='for' (got action={action!r}).")
    if not isinstance(mode, str) or mode.strip().lower() not in {m.lower() for m in RUN_MODES}:
        raise _run_invalid(f"mode {mode!r} must be Fast or Normal.")
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or not 1 <= timeout_s <= MAX_TIMEOUT_S:
        raise _run_invalid(f"timeout_s must be an integer in 1..{MAX_TIMEOUT_S}.")
    mode_name = mode.strip().capitalize()
    condition: Optional[str] = None
    args: Dict[str, Any] = {}
    if action == "until":
        condition = validate_run_condition(until)
        args = {"condition": condition, "mode": mode_name, "timeoutSec": timeout_s}
    elif action == "for":
        if not _is_number(seconds) or not 0 < seconds <= MAX_RUN_SECONDS:
            raise _run_invalid(f"seconds must be a number in (0, {MAX_RUN_SECONDS:g}] for action='for'.")
        args = {"seconds": float(seconds), "mode": mode_name, "timeoutSec": timeout_s}
    return {"tool": RUN_TOOLS[action], "args": args, "condition": condition}


def _num(value: Any) -> Optional[float]:
    """``value`` as a float, or None when it is not numeric."""
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _run_result(action: str, condition: Optional[str], payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Shape a bridge run reply into ``{status, action, met, condition, observed, t0, t1, wall_ms, verified}``."""
    t0, t1 = _num(payload.get("t0")), _num(payload.get("t1", payload.get("time")))
    close = False
    observed: Any = payload.get("observed")
    if action == "until":
        met = payload.get("met") is True
    elif action == "for":
        target = _num(payload.get("target"))
        met = payload.get("status") == "reached"
        condition = f"time>={target:g}" if target is not None else None
        observed = t1
        close = target is not None and t1 is not None and abs(t1 - target) <= FOR_TOLERANCE_S
    elif action == "stop":
        met = payload.get("running") is False
        observed = f"running={'true' if payload.get('running') else 'false'}"
    else:  # reset
        met = t1 is not None and t1 == 0
        observed = t1
    verified = met or (action == "for" and close)
    return {
        "status": "ok" if verified else "unverified",
        "action": action,
        "met": met,
        "condition": condition,
        "observed": observed,
        "t0": t0,
        "t1": t1,
        "wall_ms": payload.get("wall_ms"),
        "verified": verified,
    }


def run_sim(
    upstream: Upstream,
    audit: AuditLog,
    action: str,
    until: Optional[str] = None,
    seconds: Optional[float] = None,
    mode: str = "Fast",
    timeout_s: int = 180,
) -> Dict[str, Any]:
    """Run, stop or reset the simulation through the bridge and return verified evidence.

    ``action`` maps to ``e3db_run_until`` / ``e3db_run_for`` / ``e3db_stop`` / ``e3db_reset_safe``;
    upstream ``document_run`` and ``document_reset`` are never called. Arguments are validated first
    (``invalid_value``, nothing runs). Returns ``{status, action, met, condition, observed, t0, t1,
    wall_ms, verified}``; ``verified`` is true when ``met``, or for ``for`` when ``t1`` is within
    0.05 s of the target, or for ``reset`` when the time read back is 0. A reset reply that lists lift actuators
    (bridge ``actuators``, non-empty) adds ``actuators`` as is and ``warnings``, one sentence per inconsistent visual; an older
    bridge reply without ``actuators`` adds nothing. One audit line per call.
    """
    started = time.monotonic()
    outcome, code = "error", None
    try:
        guard.check_mutation("e3d_run", {"action": action, "until": until, "seconds": seconds,
                                         "mode": mode, "timeout_s": timeout_s})
        plan = validate_run_args(action, until, seconds, mode, timeout_s)
        res = upstream.call(plan["tool"], plan["args"], timeout_s=timeout_s + RUN_HTTP_MARGIN_S)
        payload = _bridge_json(res, plan["tool"], upstream=upstream)
        if not isinstance(payload, dict):
            raise E3DError("bridge_outdated", f"{plan['tool']} returned an unexpected reply.",
                           hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
        result = _run_result(action, plan["condition"], payload)
        if result["t1"] is None:
            raise E3DError("bridge_outdated", f"{plan['tool']} returned no model time.",
                           hint=_HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
        if action == "reset" and isinstance(payload.get("actuators"), list) and payload["actuators"]:
            result["warnings"] = _reset_warnings(payload["actuators"])
            result["actuators"] = payload["actuators"]
        outcome = result["status"]
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_run", str(action), outcome, code=code, ms=(time.monotonic() - started) * 1000)
