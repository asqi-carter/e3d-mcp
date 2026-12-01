"""The ``e3d_tags`` tool: tag-server IO with an emulator-only target guard and observed-state results.

Rules this module enforces (PRD 0003 task 1, EMULATE3D-FINDINGS B2/B3 and "Echo link"):

* ``configure`` writes only emulator targets; a refusal makes no upstream call.
* ``connect``/``disconnect`` never trust upstream's reply text: they poll ``e3db_status`` and report the
  OBSERVED server state.
* ``add`` creates a tag server (and configures it in the same call) after the same target guard as ``configure``.
* ``bind`` checks the tag exists in ``list_tags`` and that the visual property is not already bound before
  anything is written, handles the "server must be Disconnected" requirement, and sets the binding access.
* ``load``/``unload`` go through the bridge (``IServer.LoadItem``/``UnloadItem``) and refuse TIMER/COUNTER/UDT tags.
* ``force`` writes through the bridge and verifies with a fresh read, not a local cache.

Everything takes an :class:`Upstream` (duck-typed: only ``call`` is used) and an :class:`AuditLog` explicitly.
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from service import core, guard
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.guard import NOTHING_WRITTEN
from service.upstream import Upstream

ACTIONS = ("servers", "add", "configure", "connect", "disconnect", "list", "load", "unload",
           "bind", "unbind", "read", "force")
MUTATING_ACTIONS = frozenset({"add", "configure", "connect", "disconnect", "load", "unload", "bind", "unbind", "force"})

DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 120.0
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
#: Seconds the force read-back keeps re-reading while the PLC value catches up.
FORCE_READBACK_S = 3.0
POLL_INTERVAL_S = 0.5
#: Extra HTTP seconds upstream connect/disconnect calls get beyond ``timeout_s``.
HTTP_MARGIN_S = 15.0

DEFAULT_ECHO_OPERATING_MODE = "Scheduled"
EMULATOR_HOSTS_HINT = "builtintag://, logixecho://127.0.0.1/<controller>/<chassis>, opc.tcp://127.0.0.1:<port>"

# Indirections so tests can drive a fake clock.
_monotonic: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep

_ADDRESS_ANY = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://\S+$")

# Atomic (loadable) value types, upper-cased with any namespace stripped. Anything else is a UDT.
_ATOMIC_TYPES = frozenset({
    "BOOL", "BOOLEAN", "BIT", "SINT", "INT", "DINT", "LINT", "USINT", "UINT", "UDINT", "ULINT",
    "REAL", "LREAL", "STRING", "BYTE", "SBYTE", "INT16", "UINT16", "INT32", "UINT32", "INT64", "UINT64",
    "SINGLE", "DOUBLE", "FLOAT", "DECIMAL", "CHAR", "INTEGER", "NUMBER", "TEXT", "DATETIME", "TIMESPAN",
})
# Tag DIRECTION words some listings put where a type is expected ("MTR_C1, Bidirectional"). Not types.
_DIRECTION_WORDS = frozenset({"input", "output", "bidirectional"})
#: ``bind`` access argument -> the AccessRights name ``e3db_binding_access`` takes.
_ACCESS_NAMES = {"read_from_plc": "ReadFromPLC", "write_to_plc": "WriteToPLC"}
_LOAD_HINT = "Load atomic tags (BOOL/DINT/REAL/STRING ...) only; bind or read a UDT/TIMER/COUNTER through its parent logic instead."


# ---- errors ----

def _err(code: str, message: str, hint: str = "", did_you_mean: Optional[Any] = None,
         state: Optional[Any] = None) -> E3DError:
    return E3DError(code, message, hint=hint, docs_anchor=code, did_you_mean=did_you_mean, state=state)


def _invalid(message: str, hint: str = "") -> E3DError:
    return _err("invalid_value", message, hint)


def _req_str(name: str, value: Any, example: str) -> str:
    """Return ``value`` stripped, or raise ``invalid_value`` unless it is a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{name} must be a non-empty string.", f"Example: {name}={example!r}.")
    return value.strip()


def _req_tags(tags: Any) -> List[str]:
    """Return ``tags`` as a list of non-empty strings, or raise ``invalid_value``."""
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, (list, tuple)) or not tags or not all(isinstance(t, str) and t.strip() for t in tags):
        raise _invalid("tags must be a non-empty list of tag names.", "Example: tags=['Line_Motor_Run'].")
    return [t.strip() for t in tags]


def _check_timeout(timeout_s: Any) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= MAX_TIMEOUT_S:
        raise _invalid(f"timeout_s must be a number in (0, {MAX_TIMEOUT_S:g}].")
    return float(timeout_s)


# ---- upstream plumbing ----

def _payload(res: Any, what: str, up: Optional[Upstream] = None) -> Any:
    """Return the decoded value of a successful result, or raise the typed error for a failed one."""
    if not res.ok:
        raise core.bridge_error(res.error_message or f"empty result from {what}", upstream=up)
    if isinstance(res.value, str):
        try:
            return json.loads(res.value)
        except ValueError:
            return res.value
    return res.value


def _bridge(up: Upstream, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> Any:
    """Call a bridge/upstream tool once and return its decoded payload (typed error on failure)."""
    res = up.call(tool, args) if timeout_s is None else up.call(tool, args, timeout_s=timeout_s)
    return _payload(res, tool, up)


def _server_states(up: Upstream) -> Dict[str, str]:
    """Return ``{server name: State}`` from ``e3db_status``."""
    data = _bridge(up, "e3db_status", {})
    rows = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise _err("bridge_outdated", "e3db_status returned no servers list.",
                   "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.")
    return {str(r.get("name")): str(r.get("state")) for r in rows if isinstance(r, dict)}


def _unknown_server(server: str, names: List[str]) -> E3DError:
    return _err("unknown_argument", f"Tag server {server!r} does not exist.",
                "Use a server name from e3d_tags(action='servers').",
                did_you_mean=core._suggest_names(server, names) or None)


def _poll_state(up: Upstream, server: str, want: str, timeout_s: float) -> Tuple[Optional[str], List[str]]:
    """Poll ``e3db_status`` until ``server`` is in state ``want`` or ``timeout_s`` elapses (at least one poll).

    Returns ``(last observed state or None if the server is not listed, server names seen)``.
    """
    deadline = _monotonic() + timeout_s
    while True:
        states = _server_states(up)
        state = states.get(server)
        if state == want or _monotonic() >= deadline:
            return state, list(states)
        _sleep(POLL_INTERVAL_S)


def _transition(up: Upstream, server: str, requested: str, timeout_s: float) -> Tuple[str, bool]:
    """Ask upstream to connect/disconnect ``server`` and return ``(observed state, upstream reply was ok)``.

    Upstream's reply text is ignored (B2: it says "connected" on failure); only ``e3db_status`` counts. When
    upstream itself reported an error there is nothing to wait for, so the state is observed once.
    """
    tool, want = ("connect_server", "Connected") if requested == "connect" else ("disconnect_server", "Disconnected")
    res = up.call(tool, {"serverName": server}, timeout_s=timeout_s + HTTP_MARGIN_S)
    state, names = _poll_state(up, server, want, timeout_s if res.ok else 0.0)
    if state is None:
        raise _unknown_server(server, names)
    return state, bool(res.ok)


# ---- target guard ----

def check_target(address: Any, allow_real: bool = False) -> str:
    """Return ``address`` if it is an emulator target (or ``allow_real``), else raise ``target_not_emulator``.

    Allowed: ``builtintag://``, and ``logixecho://`` / ``opc.tcp://`` whose host is ``localhost`` or a ``127.*``
    IPv4 address. ``allow_real`` (the operator's startup flag, read once into :class:`Config`) accepts any
    ``scheme://...`` address. Nothing is called upstream.
    """
    def refuse(why: str) -> E3DError:
        return _err(
            "target_not_emulator",
            f"Address {address!r} is not an emulator target ({why}). {NOTHING_WRITTEN}",
            f"Use an emulator target such as {EMULATOR_HOSTS_HINT}. Allowing real controllers is an operator "
            "startup setting, not a tool argument.",
        )

    if not isinstance(address, str) or not address.strip():
        raise _invalid("address must be a non-empty string.", f"Example: {EMULATOR_HOSTS_HINT}.")
    text = address.strip()
    if allow_real:
        if _ADDRESS_ANY.match(text):
            return text
        raise _invalid(f"address {address!r} must look like scheme://host/...", f"Example: {EMULATOR_HOSTS_HINT}.")
    if re.search(r"\s", text):
        raise refuse("contains whitespace")
    try:
        parts = urlsplit(text)
        host = parts.hostname
        parts.port  # noqa: B018 - validates the port
    except ValueError:
        raise refuse("unparseable") from None
    scheme = parts.scheme.lower()
    if scheme == "builtintag":
        if parts.netloc:
            raise refuse("builtintag:// takes no host")
        return text
    if scheme in ("logixecho", "opc.tcp"):
        if host == "localhost":
            return text
        try:
            if host and isinstance(ipaddress.ip_address(host), ipaddress.IPv4Address) and host.startswith("127."):
                return text
        except ValueError:
            pass
        raise refuse(f"host {host!r} is not localhost or 127.*")
    raise refuse(f"scheme {parts.scheme!r} is not builtintag, logixecho or opc.tcp")


# ---- parsing upstream listings (list_tags / list_bindings) ----

_NAME_KEYS = ("Name", "TagName", "ItemID", "ItemId", "Path", "name", "tag")
_TYPE_KEYS = ("DataType", "Type", "TypeName", "data_type", "type", "ServerItemType")
_TEXT_ROW = re.compile(
    r"^\s*(?P<name>\S+?)(?:\s*,\s*|\s*:\s+|\t+|\s+\(|\s+-\s+|\s{2,})(?P<type>[A-Za-z_][\w.\[\]]*)\s*\)?\s*$"
)


def _rows(value: Any) -> List[Any]:
    """Normalise an upstream listing (JSON text, list, dict wrapper or plain text lines) into a list of rows."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            return _rows(json.loads(text))
        except ValueError:
            return [ln.strip() for ln in text.splitlines() if ln.strip()]
    if isinstance(value, dict):
        for key in ("Tags", "tags", "Bindings", "bindings", "Items", "items", "Result", "result"):
            if key in value:
                return _rows(value[key])
        return [{"Name": k, "Type": v} for k, v in value.items() if isinstance(v, str)] or [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def parse_tags(value: Any) -> List[Dict[str, Optional[str]]]:
    """Parse a ``list_tags`` result into ``[{name, type}]`` (type is None when the listing gives none).

    A second field that is a direction word (Input/Output/Bidirectional, any case) is not a type: the row gets
    ``type: None`` and the word is kept as ``direction``.

    Accepts a list of names, a list of objects (``Name``/``TagName``/``ItemID`` plus ``DataType``/``Type``), a
    name->type object, or text with one tag per line (``name``, ``name: TYPE``, ``name (TYPE)``, ``name, TYPE``).
    """
    out: List[Dict[str, Optional[str]]] = []
    for row in _rows(value):
        if isinstance(row, dict):
            name = next((str(row[k]) for k in _NAME_KEYS if row.get(k) not in (None, "")), None)
            typ = next((str(row[k]) for k in _TYPE_KEYS if row.get(k) not in (None, "")), None)
        elif isinstance(row, str):
            m = _TEXT_ROW.match(row)
            name, typ = (m["name"].strip(), m["type"].strip()) if m else (row.strip(), None)
        else:
            continue
        if name:
            if typ is not None and typ.strip().lower() in _DIRECTION_WORDS:
                out.append({"name": name, "type": None, "direction": typ.strip()})
            else:
                out.append({"name": name, "type": typ})
    return out


def is_unsupported_type(type_name: Optional[str]) -> bool:
    """True if ``type_name`` is a TIMER, COUNTER or UDT (anything non-atomic); False when unknown/atomic.

    The direction words Input/Output/Bidirectional are not types, so they are never unsupported.
    """
    if not type_name or type_name.strip().lower() in _DIRECTION_WORDS:
        return False
    base = re.sub(r"\[.*\]\s*$", "", type_name.strip()).split(".")[-1].strip().upper()
    if not base:
        return False
    if "TIMER" in base or "COUNTER" in base:
        return True
    return base not in _ATOMIC_TYPES


def _list_tags(up: Upstream, server: str, search: Optional[str] = None) -> List[Dict[str, Optional[str]]]:
    """Return the server's tags from upstream ``list_tags``; a failure becomes a typed error with a hint."""
    args: Dict[str, Any] = {"serverName": server}
    if search:
        args["searchTerm"] = search
    res = up.call("list_tags", args)
    if not res.ok:
        err = core.bridge_error(res.error_message or "empty list_tags result", upstream=up)
        if not err.hint or err.code == "app_not_responding":
            err.hint = "Configure the server (e3d_tags configure) and connect it so its tags can be browsed."
        raise err
    return parse_tags(_payload(res, "list_tags", up))


def listed(tag: str, listing: List[Dict[str, Optional[str]]]) -> bool:
    """True if ``tag`` is a listed name, or a member path whose base is listed with no type (a UDT instance).

    A member path contains ``.``; its base is the text before the first ``.`` or ``[``. A base listed WITH a type
    (TIMER, COUNTER, UDT, atomic) is not expanded, so its members are not listed.
    """
    types = {t["name"]: t["type"] for t in listing}
    if tag in types:
        return True
    if "." not in tag:
        return False
    base = re.split(r"[.\[]", tag, maxsplit=1)[0]
    return bool(base) and base in types and types[base] is None


def _not_found(server: str, tag: str, names: List[str]) -> E3DError:
    return _err("tag_not_found", f"Tag {tag!r} does not exist on server {server!r}. {NOTHING_WRITTEN}",
                "Use a tag name from e3d_tags(action='list', server=..., search=...).",
                did_you_mean=core._suggest_names(tag, names) or None)


def _check_loadable(server: str, tags: List[str], listing: List[Dict[str, Optional[str]]]) -> None:
    """Refuse TIMER/COUNTER/UDT tags (or their members), then any tag missing from ``listing``."""
    types = {t["name"]: t["type"] for t in listing}
    for tag in tags:
        for name, typ in types.items():
            if is_unsupported_type(typ) and (tag == name or tag.startswith((name + ".", name + "["))):
                what = "is" if tag == name else f"is a member of {name!r}, which is"
                raise _err(
                    "tag_type_unsupported",
                    f"Tag {tag!r} {what} type {typ}; loading it breaks connect with 'Invalid offset'. {NOTHING_WRITTEN}",
                    _LOAD_HINT,
                )
    for tag in tags:
        if not listed(tag, listing):
            raise _not_found(server, tag, list(types))


_BINDING_VISUAL_KEYS = ("VisualName", "Visual", "visual", "visualName")
_BINDING_PROP_KEYS = ("PropertyName", "Property", "property", "propertyName")


def _binding_matches(row: Any, visual: str, prop: str) -> bool:
    """True if a ``list_bindings`` row binds ``visual``.``prop`` (object rows by key, anything else by text)."""
    if isinstance(row, dict):
        v = next((row[k] for k in _BINDING_VISUAL_KEYS if k in row), None)
        p = next((row[k] for k in _BINDING_PROP_KEYS if k in row), None)
        if v is not None and p is not None:
            vs = str(v).lower()
            return str(p).lower() == prop.lower() and (vs == visual.lower() or vs.endswith("." + visual.lower()))
    text = row if isinstance(row, str) else json.dumps(row)
    ve, pe = re.escape(visual), re.escape(prop)
    # PRD 0017: a dotted group path (``<group>.`` repeated) may precede the visual, as in the expression
    # ``<path>.<visual>.<prop>`` (text rows and object rows without visual/property keys). Only a word character
    # directly before the visual rules it out (a ``.`` is fine), and the property must follow the visual directly.
    if re.search(rf"(?<!\w){ve}\.{pe}(?!\w)", text, re.I):
        return True
    return bool(re.search(rf"(?<![\w.]){ve}(?![\w.])", text, re.I) and re.search(rf"(?<![\w.]){pe}(?!\w)", text, re.I))


def _is_bound(up: Upstream, visual: str, prop: str, server: Optional[str] = None) -> bool:
    """True if upstream ``list_bindings`` shows ``visual``.``prop`` bound (on ``server``, or any server)."""
    args: Dict[str, Any] = {"serverName": server} if server else {}
    return any(_binding_matches(r, visual, prop) for r in _rows(_bridge(up, "list_bindings", args)))


# ---- actions ----

def list_servers(up: Upstream) -> Dict[str, Any]:
    """``servers``: ``[{name, connected, state}]`` from ``list_servers`` merged with ``e3db_status`` states.

    ``state`` is None when ``e3db_status`` does not list the server (or the bridge call failed; see ``warnings``).
    """
    res = up.call("list_servers", {})
    if not res.ok:
        raise core.bridge_error(res.error_message or "empty list_servers result", upstream=up)
    servers = core.parse_servers(str(res.value))
    warnings: List[str] = []
    states: Dict[str, str] = {}
    try:
        states = _server_states(up)
    except E3DError as exc:
        warnings.append(f"e3db_status: {exc.message}")
    out = [{"name": s["name"], "connected": s["connected"], "state": states.get(s["name"])} for s in servers]
    known = {s["name"] for s in servers}
    out += [{"name": n, "connected": st == "Connected", "state": st} for n, st in states.items() if n not in known]
    return {"status": "ok", "servers": out, "warnings": warnings}


def _poll_listed(up: Upstream, server: str, timeout_s: float) -> Optional[str]:
    """Poll ``e3db_status`` until ``server`` is listed or ``timeout_s`` elapses (at least one poll); its state or None."""
    deadline = _monotonic() + timeout_s
    while True:
        state = _server_states(up).get(server)
        if state is not None or _monotonic() >= deadline:
            return state
        _sleep(POLL_INTERVAL_S)


def add(up: Upstream, config: Config, server: str, address: Optional[str] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """``add``: create tag server ``server`` (upstream ``add_server``) and, with ``address``, configure it.

    Refuses ``invalid_value`` when a server of that name exists, and ``target_not_emulator`` for an off-box
    ``address`` BEFORE ``add_server`` is called; nothing is written in either case. After ``add_server`` it polls
    ``e3db_status`` (up to ``timeout_s``) until the server is listed. Returns ``{status, server, requested: 'add',
    created, observed_state, configure?}``; ``status`` is ``ok`` only when the server is listed and, if an address
    was given, the configure result is ``ok`` too. A configure failure after creation is raised with
    ``state={server, created: True, ...}`` because the server now exists.
    """
    server = _req_str("server", server, "Echo1")
    timeout_s = _check_timeout(timeout_s)
    if address is not None:
        address = check_target(address, config.allow_real_targets)
    existing = list(_server_states(up))
    if any(n.lower() == server.lower() for n in existing):
        raise _invalid(f"Tag server {server!r} already exists. {NOTHING_WRITTEN}",
                       "Pick a new name, or use e3d_tags(action='configure') to change the address of the existing one.")
    res = up.call("add_server", {"serverName": server})
    if not res.ok:
        raise core.bridge_error(res.error_message or "empty add_server result", upstream=up)
    state = _poll_listed(up, server, timeout_s)
    created = state is not None
    out: Dict[str, Any] = {"status": "ok" if created else "unverified", "server": server, "requested": "add",
                           "created": created, "observed_state": state}
    if address is not None and created:
        try:
            cfg = configure(up, config, server, address)
        except E3DError as exc:
            exc.state = {"server": server, "requested": "add", "created": True, "observed_state": state,
                         "configured": False}
            raise
        out["configure"] = cfg
        out["observed_state"] = cfg.get("observed_state") or state
        if cfg["status"] != "ok":
            out["status"] = "unverified"
    return out


def configure(up: Upstream, config: Config, server: str, address: str) -> Dict[str, Any]:
    """``configure``: write ``address`` (emulator targets only) via ``e3db_configure_server`` and read it back.

    Echo addresses also set ``LogixEchoConnectionProperties.OperatingMode`` to ``Scheduled`` (``echoOperatingMode``).
    Returns ``{status, server, requested_address, observed_address, protocol, observed_state,
    echo_operating_mode, verified}``; ``verified`` compares the address the bridge read back. A bridge
    ``invalid_value`` reply (e.g. an Echo address the server refuses; the bridge restores the previous address) is
    raised as ``invalid_value`` with the bridge's message; ``app_not_responding`` stays for shape errors.
    """
    server = _req_str("server", server, "Tag2")
    address = check_target(address, config.allow_real_targets)
    args: Dict[str, Any] = {"serverName": server, "address": address}
    if address.lower().startswith("logixecho://"):
        args["echoOperatingMode"] = DEFAULT_ECHO_OPERATING_MODE
    data = _bridge(up, "e3db_configure_server", args)
    if not isinstance(data, dict):
        raise _err("bridge_outdated", "e3db_configure_server returned an unexpected reply.",
                   "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.")
    observed = data.get("address")
    verified = observed == address
    return {
        "status": "ok" if verified else "unverified",
        "server": server,
        "requested_address": address,
        "observed_address": observed,
        "protocol": data.get("protocol"),
        "observed_state": data.get("state"),
        "echo_operating_mode": data.get("echo_operating_mode"),
        "verified": verified,
    }


def connect(up: Upstream, server: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """``connect``: connect then poll ``e3db_status`` until Connected or ``timeout_s``.

    Returns ``{status, server, requested: 'connect', observed_state, verified}``. Upstream's own success text is
    ignored (B2). Raises ``server_connect_failed`` (hint: check the address, controller in Run) when the observed
    state is not Connected in time.
    """
    server = _req_str("server", server, "Tag2")
    timeout_s = _check_timeout(timeout_s)
    state, upstream_ok = _transition(up, server, "connect", timeout_s)
    if state != "Connected":
        raise _err(
            "server_connect_failed",
            f"Server {server!r} is {state}, not Connected"
            + (f" after {timeout_s:g}s" if upstream_ok else " (upstream reported an error)")
            + ". The upstream reply is not trusted: it reports success on failure.",
            "Check the server address (e3d_tags configure reads it back) and that the controller is in Run. "
            "Echo needs <controller> before <chassis> in the address.",
            state={"server": server, "requested": "connect", "observed_state": state, "verified": False},
        )
    return {"status": "ok", "server": server, "requested": "connect", "observed_state": state, "verified": True}


def disconnect(up: Upstream, server: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """``disconnect``: disconnect then poll until Disconnected; ``{status, server, requested, observed_state, verified}``.

    ``status`` is ``unverified`` (not an error) when the server is still not Disconnected at the deadline.
    """
    server = _req_str("server", server, "Tag2")
    timeout_s = _check_timeout(timeout_s)
    state, _ = _transition(up, server, "disconnect", timeout_s)
    verified = state == "Disconnected"
    return {"status": "ok" if verified else "unverified", "server": server, "requested": "disconnect",
            "observed_state": state, "verified": verified}


def list_server_tags(up: Upstream, server: str, search: Optional[str] = None,
                     limit: int = DEFAULT_LIST_LIMIT) -> Dict[str, Any]:
    """``list``: ``{status, server, tags: [{name, type}], total, truncated}`` from upstream ``list_tags``."""
    server = _req_str("server", server, "Tag2")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIST_LIMIT:
        raise _invalid(f"limit must be an integer in 1..{MAX_LIST_LIMIT}.", "Narrow the listing with search instead.")
    tags = _list_tags(up, server, search if isinstance(search, str) and search.strip() else None)
    return {"status": "ok", "server": server, "tags": tags[:limit], "total": len(tags), "truncated": len(tags) > limit}


def _load_or_unload(up: Upstream, server: str, tags: List[str], requested: str) -> Dict[str, Any]:
    """Shared body of ``load``/``unload``: bridge call, then judge each tag by the loaded flag read back."""
    data = _bridge(up, f"e3db_{requested}_tags", {"serverName": server, "tags": tags})
    rows = data.get("tags") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise _err("bridge_outdated", f"e3db_{requested}_tags returned an unexpected reply.",
                   "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.")
    want_loaded = requested == "load"
    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ok = bool(row.get("loaded")) == want_loaded
        results.append({"tag": row.get("tag"), "observed_loaded": bool(row.get("loaded")),
                        "verified": ok, "error": row.get("error")})
    verified = len(results) == len(tags) and all(r["verified"] for r in results)
    return {"status": "ok" if verified else "unverified", "server": server, "requested": requested,
            "observed_state": data.get("state"), "tags": results, "verified": verified}


def load(up: Upstream, server: str, tags: List[str]) -> Dict[str, Any]:
    """``load``: refuse TIMER/COUNTER/UDT (``tag_type_unsupported``) or unknown tags, then ``e3db_load_tags``.

    Returns ``{status, server, requested: 'load', observed_state, tags: [{tag, observed_loaded, verified, error}],
    verified}`` where ``observed_loaded`` is read back from the server.
    """
    server = _req_str("server", server, "Tag2")
    names = _req_tags(tags)
    _check_loadable(server, names, _list_tags(up, server))
    return _load_or_unload(up, server, names, "load")


def unload(up: Upstream, server: str, tags: List[str]) -> Dict[str, Any]:
    """``unload``: ``e3db_unload_tags`` (upstream ``unload_tags`` is a no-op); verified by the loaded flag read back."""
    server = _req_str("server", server, "Tag2")
    return _load_or_unload(up, server, _req_tags(tags), "unload")


def read(up: Upstream, server: str, tags: List[str]) -> Dict[str, Any]:
    """``read``: ``e3db_read_tags`` -> ``{status, server, state, time, tags: {name: value|None}, not_loaded}``."""
    server = _req_str("server", server, "Tag2")
    names = _req_tags(tags)
    data = _bridge(up, "e3db_read_tags", {"serverName": server, "tags": names})
    values = data.get("tags") if isinstance(data, dict) else None
    if not isinstance(values, dict):
        raise _err("bridge_outdated", "e3db_read_tags returned an unexpected reply.",
                   "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.")
    return {"status": "ok", "server": server, "state": data.get("state"), "time": data.get("time"),
            "tags": values, "not_loaded": [n for n in names if values.get(n) is None]}


def _with_server_disconnected(
    up: Upstream, server: str, timeout_s: float, body: Callable[[], Dict[str, Any]]
) -> Tuple[Dict[str, Any], str, str, Optional[E3DError]]:
    """Run ``body`` with ``server`` Disconnected, then reconnect it if it was not Disconnected before.

    Returns ``(body result or {}, state before, observed state after, body error or None)``. Failing to reach
    Disconnected raises ``app_not_responding`` before ``body`` runs. A failing reconnect is reported through the
    returned state (never raised) so the caller can still report what the body did.
    """
    before = _server_states(up).get(server)
    if before is None:
        raise _unknown_server(server, list(_server_states(up)))
    if before != "Disconnected":
        state, _ = _transition(up, server, "disconnect", timeout_s)
        if state != "Disconnected":
            raise _err("app_not_responding",
                       f"Server {server!r} stayed {state} after disconnect; nothing was changed.",
                       "Check the application window; bind/unbind need the server Disconnected.",
                       state={"server": server, "observed_state": state})
    result: Dict[str, Any] = {}
    error: Optional[E3DError] = None
    try:
        result = body()
    except E3DError as exc:
        error = exc
    if before == "Disconnected":
        return result, before, "Disconnected", error
    try:
        after, _ = _transition(up, server, "connect", timeout_s)
    except E3DError as exc:
        after = f"unknown ({exc.code})"
    return result, before, after, error


def _check_access(access: Any) -> Optional[str]:
    """Return the AccessRights name for ``access`` (None when omitted), or raise ``invalid_value``."""
    if access is None:
        return None
    key = access.strip().lower() if isinstance(access, str) else None
    if key not in _ACCESS_NAMES:
        raise _invalid(f"access {access!r} must be read_from_plc or write_to_plc. {NOTHING_WRITTEN}",
                       "read_from_plc: the PLC drives the property (lamps, command outputs). write_to_plc: the "
                       "property drives the tag. Omit it to keep the default.")
    return _ACCESS_NAMES[key]


def _is_custom_property(up: Upstream, visual: str, prop: str) -> Optional[bool]:
    """True if ``prop`` is a custom property of ``visual`` (``e3db_get_props`` says so); None if it cannot be read."""
    try:
        data = _bridge(up, "e3db_get_props", {"visual": visual, "properties": [prop]})
    except E3DError:
        return None
    entry = data.get(prop) if isinstance(data, dict) else None
    return bool(entry.get("custom")) if isinstance(entry, dict) else None


def bind(up: Upstream, server: str, tag: str, visual: str, prop: str,
         timeout_s: float = DEFAULT_TIMEOUT_S, access: Optional[str] = None) -> Dict[str, Any]:
    """``bind``: bind ``visual``.``prop`` to ``tag`` after checking the tag exists and nothing is bound yet.

    Raises ``invalid_value`` (bad ``access``), ``tag_not_found`` (``did_you_mean``; bind never called, B3) or
    ``duplicate_binding`` first. A server that is not Disconnected is disconnected, bound, and reconnected.
    ``access`` is ``read_from_plc`` or ``write_to_plc``: after ``bind_properties``, while still Disconnected, it is
    applied with ``e3db_binding_access``. When omitted and the property is a custom property of the visual,
    ReadFromPLC is applied (``bind_properties`` would give it WriteToPLC, wrong for lamps and command outputs);
    otherwise Emulate3D's own choice stays. Returns ``{status, server, tag, visual, property, requested: 'bind',
    bound, previous_state, observed_state, verified, access, custom}`` where ``bound`` is re-read from
    ``list_bindings`` and ``access`` is read back (None when not set here); ``verified`` also needs the previous
    connection state restored and any access applied to read back as requested.
    """
    want_access = _check_access(access)
    server = _req_str("server", server, "Tag2")
    tag = _req_str("tag", tag, "Line_Motor_Run")
    visual = _req_str("visual", visual, "Line3")
    prop = _req_str("property", prop, "IsMotorOn")
    timeout_s = _check_timeout(timeout_s)
    listing = _list_tags(up, server)
    if not listed(tag, listing):
        raise _not_found(server, tag, [t["name"] for t in listing])
    if _is_bound(up, visual, prop):
        raise _err("duplicate_binding", f"{visual}.{prop} is already bound. {NOTHING_WRITTEN}",
                   "Unbind it first (e3d_tags action='unbind'); a property with two bindings poisons connect.")
    custom: Optional[bool] = None
    if want_access is None:
        custom = _is_custom_property(up, visual, prop)
        if custom:
            want_access = _ACCESS_NAMES["read_from_plc"]
    partial: Dict[str, Any] = {}

    def do_bind() -> Dict[str, Any]:
        _bridge(up, "bind_properties", {"bindings": [
            {"VisualName": visual, "PropertyName": prop, "ServerName": server, "TagName": tag}]})
        partial["bound"] = True
        out: Dict[str, Any] = {"bound": _is_bound(up, visual, prop, server), "access": None, "custom": custom}
        if want_access is not None:
            data = _bridge(up, "e3db_binding_access", {
                "serverName": server, "tagName": tag, "visual": visual, "property": prop, "access": want_access})
            if isinstance(data, dict):
                out["access"] = data.get("access")
                if "custom" in data:
                    out["custom"] = bool(data["custom"])
        return out

    result, before, after, error = _with_server_disconnected(up, server, timeout_s, do_bind)
    if error is not None:
        error.state = {"server": server, "previous_state": before, "observed_state": after, **partial}
        raise error
    restored = before == "Disconnected" or after == "Connected"
    access_ok = want_access is None or result.get("access") == want_access
    verified = bool(result.get("bound")) and restored and access_ok
    return {"status": "ok" if verified else "unverified", "server": server, "tag": tag, "visual": visual,
            "property": prop, "requested": "bind", "bound": bool(result.get("bound")),
            "previous_state": before, "observed_state": after, "verified": verified,
            "access": result.get("access"), "custom": bool(result.get("custom"))}


def unbind(up: Upstream, server: str, visual: str, prop: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """``unbind``: remove the binding of ``visual``.``prop`` (server disconnected around it, then restored).

    Refuses with ``invalid_value`` when the property is not bound. Returns ``{status, server, visual, property,
    requested: 'unbind', still_bound, previous_state, observed_state, verified}``; ``still_bound`` is re-read from
    ``list_bindings`` (upstream removes only ONE binding when a property has two).
    """
    server = _req_str("server", server, "Tag2")
    visual = _req_str("visual", visual, "Line3")
    prop = _req_str("property", prop, "IsMotorOn")
    timeout_s = _check_timeout(timeout_s)
    if not _is_bound(up, visual, prop, server):
        raise _invalid(f"{visual}.{prop} has no binding on server {server!r}. {NOTHING_WRITTEN}",
                       "Check the binding with the document tools before unbinding.")

    def do_unbind() -> Dict[str, Any]:
        _bridge(up, "unbind_properties", {"unbindings": [{"VisualName": visual, "PropertyName": prop}]})
        return {"still_bound": _is_bound(up, visual, prop, server)}

    result, before, after, error = _with_server_disconnected(up, server, timeout_s, do_unbind)
    if error is not None:
        error.state = {"server": server, "previous_state": before, "observed_state": after}
        raise error
    restored = before == "Disconnected" or after == "Connected"
    verified = result.get("still_bound") is False and restored
    return {"status": "ok" if verified else "unverified", "server": server, "visual": visual, "property": prop,
            "requested": "unbind", "still_bound": result.get("still_bound"), "previous_state": before,
            "observed_state": after, "verified": verified}


def _same_value(a: Any, b: Any) -> bool:
    """Compare two tag value texts: exact, case-insensitive (True/true), or numerically equal."""
    if a is None or b is None:
        return False
    x, y = str(a).strip(), str(b).strip()
    if x.lower() == y.lower():
        return True
    try:
        return float(x) == float(y)
    except ValueError:
        return False


def _read_one(up: Upstream, server: str, tag: str) -> Optional[str]:
    data = _bridge(up, "e3db_read_tags", {"serverName": server, "tags": [tag]})
    values = data.get("tags") if isinstance(data, dict) else None
    return values.get(tag) if isinstance(values, dict) else None


def force(up: Upstream, server: str, tag: str, value: Any) -> Dict[str, Any]:
    """``force``: write ``value`` with ``e3db_force_tag`` (``IServer.Write``) and verify with a fresh read.

    Reads the tag before, writes, then re-reads through ``e3db_read_tags`` (up to :data:`FORCE_READBACK_S` for the
    PLC value to come back) and compares THAT with the request, not the bridge's own reply. Returns the
    PRD 0002 shape ``{status, target, written, before, observed, verified, verificationError, evidence}``.
    """
    server = _req_str("server", server, "Tag2")
    tag = _req_str("tag", tag, "Line_Motor_Run")
    if value is None or isinstance(value, (dict, list)):
        raise _invalid("value must be a string, number or boolean.", "Example: value='true'.")
    text = core._as_text(value)
    before = _read_one(up, server, tag)
    data = _bridge(up, "e3db_force_tag", {"serverName": server, "tag": tag, "value": text})
    written = bool(data.get("written", True)) if isinstance(data, dict) else True
    deadline = _monotonic() + FORCE_READBACK_S
    while True:
        observed = _read_one(up, server, tag)
        verified = _same_value(observed, text)
        if verified or _monotonic() >= deadline:
            break
        _sleep(POLL_INTERVAL_S)
    error = None if verified else (
        f"tag read back as {observed!r} after writing; the PLC did not take the value"
        if observed is not None else "tag could not be read back (not loaded?)")
    return {
        "status": "ok" if verified else "unverified",
        "target": f"{server}.{tag}",
        "written": written,
        "before": before,
        "observed": observed,
        "verified": verified,
        "verificationError": error,
        "evidence": {"method": "readback", "source": "fresh e3db_read_tags"},
    }


# ---- dispatcher ----

def _audit_target(action: str, server: Any, tag: Any = None, visual: Any = None, prop: Any = None) -> str:
    """Audit target built from names only: ``action:server[.tag | .visual.property]``."""
    parts = f"{action}:{server}" if server else action
    if tag and isinstance(tag, str):
        parts += f".{tag}"
    elif visual and prop:
        parts += f".{visual}.{prop}"
    return parts


def run_tags(
    up: Upstream,
    audit: AuditLog,
    config: Config,
    action: str,
    server: Optional[str] = None,
    address: Optional[str] = None,
    tag: Optional[str] = None,
    tags: Optional[List[str]] = None,
    visual: Optional[str] = None,
    property: Optional[str] = None,  # noqa: A002 - public tool argument name
    value: Any = None,
    search: Optional[str] = None,
    limit: int = DEFAULT_LIST_LIMIT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    access: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch one ``e3d_tags`` call. Raises :class:`E3DError` for refusals and failures.

    Every mutating action (add, configure, connect, disconnect, load, unload, bind, unbind, force) writes exactly one
    audit line with names and outcome only, never an address or value. ``config.allow_real_targets`` (from the
    startup environment) is the only way to extend the configure allowlist.
    """
    if action not in ACTIONS:
        raise _invalid(f"action {action!r} is not one of {', '.join(ACTIONS)}.", "Use one of the listed actions.")
    if action not in MUTATING_ACTIONS:
        if action == "servers":
            return list_servers(up)
        if action == "list":
            return list_server_tags(up, server, search, limit)  # type: ignore[arg-type]
        return read(up, server, tags)  # type: ignore[arg-type]
    started = time.monotonic()
    outcome, code = "error", None
    try:
        guard.check_mutation("e3d_tags", {"action": action})
        if action == "add":
            result = add(up, config, server, address, timeout_s)  # type: ignore[arg-type]
        elif action == "configure":
            result = configure(up, config, server, address)  # type: ignore[arg-type]
        elif action == "connect":
            result = connect(up, server, timeout_s)  # type: ignore[arg-type]
        elif action == "disconnect":
            result = disconnect(up, server, timeout_s)  # type: ignore[arg-type]
        elif action == "load":
            result = load(up, server, tags)  # type: ignore[arg-type]
        elif action == "unload":
            result = unload(up, server, tags)  # type: ignore[arg-type]
        elif action == "bind":
            result = bind(up, server, tag, visual, property, timeout_s, access)  # type: ignore[arg-type]
        elif action == "unbind":
            result = unbind(up, server, visual, property, timeout_s)  # type: ignore[arg-type]
        else:
            result = force(up, server, tag, value)  # type: ignore[arg-type]
        outcome = str(result.get("status", "ok"))
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        names = tags[0] if isinstance(tags, list) and tags and isinstance(tags[0], str) else tag
        audit.record("e3d_tags", _audit_target(action, server, names, visual, property), outcome, code=code,
                     ms=(time.monotonic() - started) * 1000)
