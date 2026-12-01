"""Signal properties, one-cycle batch bind and loop check for ``e3d_pid`` (PRD 0019 task B).

* :func:`ensure_signal_properties` creates the custom properties a bind plan needs, all in ONE upstream
  ``create_custom_properties`` call, and decides ``created`` by reading each one back (upstream batches are not atomic).
* :func:`bind_all` binds every planned pair in ONE disconnect / load / ``bind_properties`` / connect cycle, sets each
  pair's access, reads the bindings back and reports skipped pairs with a code.
* :func:`loopcheck` writes test values to ``to_plc`` pairs (and restores them), reads ``from_plc`` pairs passively, and
  compares the tag values with the model.

The tag-server helpers are imported from :mod:`service.tags` (not edited there). Standard library only; the upstream is
duck-typed (only ``call`` is used).
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from service import core, pid_apply, tags
from service.config import Config
from service.errors import E3DError
from service.guard import NOTHING_WRITTEN
from service.pid_tags import ACCESS, REAL_SIGNALS, SIGNAL_DIRECTION
from service.upstream import Upstream

CREATE_TOOL = "create_custom_properties"
GET_PROPS_TOOL = core.GET_PROPS_TOOL
GET_MANY_TOOL = "e3db_get_many"
RUN_FOR_TOOL = core.RUN_TOOLS["for"]
#: Relative tolerance for REAL values in :func:`loopcheck` (PRD 0019).
REAL_REL_TOL = 1e-3
#: Absolute floor so float32 noise around zero still compares equal.
REAL_ABS_TOL = 1e-9
DEFAULT_STEP_S = 0.5
MIN_STEP_S = 1.0 / 32.0
MAX_STEP_S = 64.0
_PROPERTY_TYPES = {"REAL": ("double", "0"), "BOOL": ("bool", "false")}


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", message, hint=hint, docs_anchor="invalid_value")


def _kind(entry: Mapping[str, Any]) -> str:
    """``REAL`` or ``BOOL`` for a plan entry (its data type, else by signal)."""
    dtype = str(entry.get("data_type") or "").strip().upper()
    if dtype in _PROPERTY_TYPES:
        return dtype
    return "REAL" if entry.get("signal") in REAL_SIGNALS else "BOOL"


def _direction(entry: Mapping[str, Any]) -> Optional[str]:
    d = entry.get("direction")
    if d in ACCESS:
        return str(d)
    return SIGNAL_DIRECTION.get(str(entry.get("signal")))


def _access_name(entry: Mapping[str, Any]) -> str:
    """The AccessRights name (``WriteToPLC`` / ``ReadFromPLC``) a plan entry asks for."""
    access = entry.get("access") or ACCESS.get(_direction(entry) or "")
    name = tags._check_access(access)
    if name is None:
        raise _invalid("entry has neither an access nor a known direction.")
    return name


def _payload(res: Any, what: str, up: Upstream) -> Any:
    return tags._payload(res, what, up)


def _ident(entry: Mapping[str, Any]) -> Dict[str, Any]:
    return {"pid_tag": entry.get("pid_tag"), "signal": entry.get("signal"), "plc_tag": entry.get("plc_tag")}


def _skip(entry: Mapping[str, Any], code: str, message: str) -> Dict[str, Any]:
    return {**_ident(entry), "code": code, "message": message}


def _check_plan(plan: Any) -> List[Dict[str, Any]]:
    if not isinstance(plan, (list, tuple)) or not all(isinstance(e, Mapping) for e in plan):
        raise _invalid("plan must be a list of bind-plan entries (the 'plan' list of e3d_pid plan/tagmap).")
    return [dict(e) for e in plan]


# ---- signal properties ----

def _probe(up: Upstream, visual: str, names: List[str]) -> Dict[str, Dict[str, Any]]:
    """Return ``{name: {exists, custom, code, message}}`` for ``names`` on ``visual``.

    One ``e3db_get_props`` for all names; when it is refused for an unknown property (which lists the available names
    and returns nothing), each name is read alone. Any other refusal (an unknown visual) applies to every name.
    """
    def one(batch: List[str]) -> Tuple[Optional[Mapping[str, Any]], Optional[E3DError]]:
        res = up.call(GET_PROPS_TOOL, {"visual": visual, "properties": batch})
        if not res.ok:
            return None, core.bridge_error(res.error_message or "empty get_props result", visual, upstream=up)
        data = _payload(res, GET_PROPS_TOOL, up)
        return (data if isinstance(data, Mapping) else {}), None

    data, err = one(names)
    out: Dict[str, Dict[str, Any]] = {}
    if err is None:
        for n in names:
            e = (data or {}).get(n)
            out[n] = {"exists": isinstance(e, Mapping), "custom": bool(isinstance(e, Mapping) and e.get("custom"))}
        return out
    if err.code != "unknown_property" or len(names) == 1:
        for n in names:
            missing = err.code == "unknown_property"
            out[n] = {"exists": False, "custom": False, **({} if missing else {"code": err.code, "message": err.message})}
        return out
    for n in names:
        out.update(_probe(up, visual, [n]))
    return out


def ensure_signal_properties(up: Upstream, plan: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Create the signal custom properties of ``plan`` that do not exist yet, in ONE ``create_custom_properties`` call.

    For every plan entry (``visual``, ``property``, ``data_type`` REAL or BOOL) each visual is read with one
    ``e3db_get_props``; a property that exists is left alone. The missing ones are created together
    (``double`` with ``"0"`` for REAL, ``bool`` with ``"false"`` for BOOL) and then read back: upstream batches are not
    atomic, so the read-back, not the reply, decides ``created``. Returns ``{status, created: [{visual, property}],
    existing, failed: [{visual, property, code, message}], create_error}``; ``status`` is ``ok`` only when nothing failed.
    """
    entries = _check_plan(plan)
    wanted: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    failed: List[Dict[str, Any]] = []
    for e in entries:
        visual, prop = e.get("visual"), e.get("property")
        if not isinstance(visual, str) or not visual or not isinstance(prop, str) or not prop:
            failed.append({"visual": visual, "property": prop, "code": "invalid_value",
                           "message": "plan entry has no visual or property name."})
        elif (visual, prop) not in wanted:
            wanted[(visual, prop)] = e
    by_visual: Dict[str, List[str]] = {}
    for visual, prop in wanted:
        by_visual.setdefault(visual, []).append(prop)
    existing: List[Dict[str, Any]] = []
    missing: List[Tuple[str, str]] = []
    for visual, props in by_visual.items():
        for prop, info in _probe(up, visual, props).items():
            if info.get("code"):
                failed.append({"visual": visual, "property": prop, "code": info["code"], "message": info["message"]})
            elif info["exists"]:
                existing.append({"visual": visual, "property": prop})
            else:
                missing.append((visual, prop))
    creations = []
    for visual, prop in missing:
        e = wanted[(visual, prop)]
        ptype, value = _PROPERTY_TYPES[_kind(e)]
        creations.append({"VisualName": visual, "PropertyName": prop, "Value": value, "PropertyType": ptype,
                          "Description": f"PRD 0019 signal {e.get('pid_tag') or ''} {e.get('signal') or ''}".strip()})
    create_error: Optional[str] = None
    created: List[Dict[str, Any]] = []
    if creations:
        res = up.call(CREATE_TOOL, {"propertyCreations": creations})
        if not res.ok:
            create_error = res.error_message or f"empty result from {CREATE_TOOL}"
        wrote: Dict[str, List[str]] = {}
        for visual, prop in missing:
            wrote.setdefault(visual, []).append(prop)
        for visual, props in wrote.items():
            for prop, info in _probe(up, visual, props).items():
                if info["exists"] and info["custom"]:
                    created.append({"visual": visual, "property": prop})
                else:
                    failed.append({"visual": visual, "property": prop, "code": info.get("code") or "unknown_property",
                                   "message": info.get("message") or create_error or "not found after create_custom_properties"})
    return {"status": "ok" if not failed else "unverified", "created": created, "existing": existing,
            "failed": failed, "create_error": create_error}


# ---- bind_all ----

def _row_tag(row: Any) -> Optional[str]:
    if isinstance(row, Mapping):
        for k in ("TagName", "Tag", "tag", "tagName", "ItemID", "ItemId"):
            if row.get(k) not in (None, ""):
                return str(row[k])
    return None


def _same_tag_row(row: Any, server: str, plc_tag: str) -> bool:
    """True if a ``list_bindings`` row that matches a pair is bound to ``plc_tag`` on ``server``."""
    if isinstance(row, Mapping):
        row_server = next((str(row[k]) for k in ("ServerName", "Server", "server", "serverName") if row.get(k)), None)
        if row_server is not None and row_server != server:
            return False
        tag = _row_tag(row)
        if tag is not None:
            return tag == plc_tag or tag.endswith("." + plc_tag)
    text = row if isinstance(row, str) else json.dumps(row)
    return plc_tag.lower() in text.lower()


def _binding_rows(up: Upstream, server: Optional[str]) -> List[Any]:
    args = {"serverName": server} if server else {}
    return tags._rows(tags._bridge(up, "list_bindings", args))


def _state_of(up: Upstream, server: str) -> Optional[str]:
    return tags._server_states(up).get(server)


def bind_all(up: Upstream, config: Config, server: str, plan: Sequence[Mapping[str, Any]],
             address: Optional[str] = None, timeout_s: float = tags.DEFAULT_TIMEOUT_S,
             connect: bool = True) -> Dict[str, Any]:
    """Bind every pair of the 0018 bind ``plan`` on ``server`` in ONE disconnect / load / bind / connect cycle.

    1. ``address`` (emulator targets only, ``target_not_emulator`` before anything is created) adds the server when it
       does not exist; an unknown server without ``address`` is ``unknown_argument``.
    2. One ``list_tags``: a planned tag the server does not have is skipped as ``tag_not_found`` (TIMER/COUNTER/UDT
       as ``tag_type_unsupported``); the rest go on.
    3. One ``list_bindings``: a pair already bound to the same tag is skipped as ``already_bound`` (counted bound), a
       pair bound to another tag as ``duplicate_binding``.
    4. :func:`ensure_signal_properties` for the rest; a pair whose property could not be created is skipped as
       ``unknown_property``.
    5. One disconnect (only when the server is not Disconnected), one ``e3db_load_tags``, one ``bind_properties``, one
       ``e3db_binding_access`` per pair (its planned access), one ``list_bindings`` read-back, then one connect when
       the server was not Disconnected before or ``connect`` is true, accepting only the observed Connected state.

    A failure inside the cycle still reconnects a server that was connected before, and the result reports what was
    done (``error``). Returns ``{status, server, requested: 'bind_all', added, bound, already_bound, skipped: [{pid_tag,
    signal, plc_tag, code, message}], not_bound, created_properties, access: [{visual, property, access}],
    previous_state, observed_state, verified, cycles, error}``. ``bound`` counts pairs found bound (read-back plus
    ``already_bound``); ``status`` is ``ok`` only when every non-skipped pair reads back bound with its access and
    the final state is as requested.
    """
    server = tags._req_str("server", server, "Echo1")
    timeout_s = tags._check_timeout(timeout_s)
    entries = _check_plan(plan)
    if address is not None:
        address = tags.check_target(address, config.allow_real_targets)
    states = tags._server_states(up)
    added = False
    if server not in states:
        if address is None:
            raise tags._unknown_server(server, list(states))
        tags.add(up, config, server, address, timeout_s)
        added = True
    previous = _state_of(up, server)

    skipped: List[Dict[str, Any]] = []
    pairs: List[Dict[str, Any]] = []
    for e in entries:
        try:
            e["_access"] = _access_name(e)
        except E3DError as exc:
            skipped.append(_skip(e, "invalid_value", exc.message))
            continue
        if not isinstance(e.get("visual"), str) or not e["visual"] or not isinstance(e.get("property"), str) \
                or not e["property"] or not isinstance(e.get("plc_tag"), str) or not e["plc_tag"]:
            skipped.append(_skip(e, "invalid_value", "plan entry has no visual, property or plc_tag."))
            continue
        pairs.append(e)

    listing = tags._list_tags(up, server)
    types = {t["name"]: t["type"] for t in listing}
    kept: List[Dict[str, Any]] = []
    for e in pairs:
        if not tags.listed(e["plc_tag"], listing):
            skipped.append(_skip(e, "tag_not_found", f"Tag {e['plc_tag']!r} does not exist on server {server!r}."))
        elif tags.is_unsupported_type(types.get(e["plc_tag"])):
            skipped.append(_skip(e, "tag_type_unsupported", f"Tag {e['plc_tag']!r} is type {types[e['plc_tag']]}."))
        else:
            kept.append(e)

    rows = _binding_rows(up, None)  # every server: a property bound twice poisons connect
    already: List[Dict[str, Any]] = []
    todo: List[Dict[str, Any]] = []
    seen = set()
    for e in kept:
        key = (e["visual"], e["property"])
        hit = [r for r in rows if tags._binding_matches(r, e["visual"], e["property"])]
        if key in seen:
            skipped.append(_skip(e, "duplicate_binding", f"{e['visual']}.{e['property']} appears twice in the plan."))
        elif hit and any(_same_tag_row(r, server, e["plc_tag"]) for r in hit):
            already.append(e)
            skipped.append(_skip(e, "already_bound", f"{e['visual']}.{e['property']} is already bound to {e['plc_tag']}."))
        elif hit:
            skipped.append(_skip(e, "duplicate_binding",
                                 f"{e['visual']}.{e['property']} is already bound to another tag; unbind it first."))
        else:
            todo.append(e)
        seen.add(key)

    props = ensure_signal_properties(up, todo) if todo else {"created": [], "failed": []}
    lost = {(f["visual"], f["property"]): f for f in props["failed"]}
    ready: List[Dict[str, Any]] = []
    for e in todo:
        f = lost.get((e["visual"], e["property"]))
        if f is not None:
            skipped.append(_skip(e, f.get("code") if f.get("code") in ("unknown_property", "unknown_argument", "invalid_value")
                                 else "unknown_property", f"{e['visual']}.{e['property']} could not be created: {f['message']}"))
        else:
            ready.append(e)

    out: Dict[str, Any] = {
        "status": "ok", "server": server, "requested": "bind_all", "added": added, "bound": len(already),
        "already_bound": len(already), "skipped": skipped, "not_bound": [], "created_properties": props["created"],
        "access": [], "previous_state": previous, "observed_state": previous, "verified": True, "cycles": 0, "error": None}
    if not ready:
        return out

    wants_connected = previous != "Disconnected" or bool(connect)
    if previous != "Disconnected":
        state, _ = tags._transition(up, server, "disconnect", timeout_s)
        if state != "Disconnected":
            raise E3DError("app_not_responding", f"Server {server!r} stayed {state} after disconnect; nothing was changed.",
                           hint="Check the application window; bind needs the server Disconnected.", docs_anchor="app_not_responding",
                           state={"server": server, "observed_state": state})
    out["cycles"] = 1
    error: Optional[E3DError] = None
    bound_now: List[Dict[str, Any]] = []
    access_ok: Dict[Tuple[str, str], bool] = {}
    try:
        names: List[str] = []
        for e in ready:
            if e["plc_tag"] not in names:
                names.append(e["plc_tag"])
        loaded = tags._load_or_unload(up, server, names, "load")
        not_loaded = {t["tag"] for t in loaded["tags"] if not t["verified"]}
        for e in list(ready):
            if e["plc_tag"] in not_loaded:
                ready.remove(e)
                skipped.append(_skip(e, "tag_not_found", f"Tag {e['plc_tag']!r} did not load on server {server!r}."))
        if len(loaded["tags"]) < len(names):
            for e in list(ready):
                if e["plc_tag"] not in {t["tag"] for t in loaded["tags"]}:
                    ready.remove(e)
                    skipped.append(_skip(e, "tag_not_found", f"Tag {e['plc_tag']!r} was not reported loaded."))
        if ready:
            tags._bridge(up, "bind_properties", {"bindings": [
                {"VisualName": e["visual"], "PropertyName": e["property"], "ServerName": server, "TagName": e["plc_tag"]}
                for e in ready]})
            for e in ready:
                want = e["_access"]
                data = tags._bridge(up, "e3db_binding_access", {
                    "serverName": server, "tagName": e["plc_tag"], "visual": e["visual"], "property": e["property"],
                    "access": want})
                got = data.get("access") if isinstance(data, Mapping) else None
                out["access"].append({"visual": e["visual"], "property": e["property"], "access": got})
                access_ok[(e["visual"], e["property"])] = got == want
            back = _binding_rows(up, server)
            for e in ready:
                if any(tags._binding_matches(r, e["visual"], e["property"]) for r in back):
                    bound_now.append(e)
    except E3DError as exc:
        error = exc
    final = previous
    if previous != "Disconnected" or (connect and error is None):
        try:
            final, _ = tags._transition(up, server, "connect", timeout_s)
        except E3DError as exc:
            final = f"unknown ({exc.code})"
            if error is None:
                error = exc
    else:
        final = "Disconnected"
    done = {(e["visual"], e["property"]) for e in bound_now}
    out["not_bound"] = [{**_ident(e), "visual": e["visual"], "property": e["property"]} for e in ready
                        if (e["visual"], e["property"]) not in done]
    out["bound"] = len(bound_now) + len(already)
    out["observed_state"] = final
    out["error"] = error.to_dict() if error is not None else None
    want_state = "Connected" if (wants_connected and (previous != "Disconnected" or error is None)) else "Disconnected"
    verified = (error is None and not out["not_bound"] and all(access_ok.get((e["visual"], e["property"]), False) for e in bound_now)
                and final == want_state)
    out["verified"] = verified
    out["status"] = "ok" if verified else "unverified"
    return out


# ---- loopcheck ----

def _step_ok(step_s: Any) -> float:
    if isinstance(step_s, bool) or not isinstance(step_s, (int, float)) or not math.isfinite(step_s) \
            or not MIN_STEP_S <= step_s <= MAX_STEP_S or math.frexp(float(step_s))[0] != 0.5:
        raise _invalid(f"step_s {step_s!r} must be a power of two between 1/32 and 64 seconds (0.5, 1, 2 ...). "
                       f"{NOTHING_WRITTEN}", "A model step that is not a binary fraction of a second stalls the application.")
    return float(step_s)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        x = float(str(value).strip())
    except ValueError:
        return None
    return x if math.isfinite(x) else None


def _bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower() if value is not None else ""
    if text in ("true", "1"):
        return True
    if text in ("false", "0"):
        return False
    return None


def _same(kind: str, a: Any, b: Any) -> bool:
    """REAL values match within a relative tolerance of 1e-3; BOOL values match exactly (``True``/``true``/``1``)."""
    if kind == "BOOL":
        x, y = _bool(a), _bool(b)
        return x is not None and x == y
    x, y = _number(a), _number(b)
    return x is not None and y is not None and math.isclose(x, y, rel_tol=REAL_REL_TOL, abs_tol=REAL_ABS_TOL)


def _read_properties(up: Upstream, pairs: Sequence[Mapping[str, Any]]) -> Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]]:
    """One ``e3db_get_many`` for every pair: ``{(visual, property): (value text or None, error or None)}``."""
    groups: Dict[str, List[str]] = {}
    for e in pairs:
        groups.setdefault(e["visual"], [])
        if e["property"] not in groups[e["visual"]]:
            groups[e["visual"]].append(e["property"])
    reply = tags._bridge(up, GET_MANY_TOOL, {"reads": [{"visual": v, "properties": p} for v, p in groups.items()]})
    if not isinstance(reply, list):
        raise E3DError("bridge_outdated", f"{GET_MANY_TOOL} returned an unexpected reply.", docs_anchor="bridge_outdated",
                       hint="Rebuild and reload bridge/E3dBridge.cs (0.13.0) in Emulate3D, then restart its MCP server.")
    out: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]] = {}
    for item in reply:
        if not isinstance(item, Mapping):
            continue
        visual, err = str(item.get("visual")), item.get("error")
        values = item.get("values") if isinstance(item.get("values"), Mapping) else {}
        for prop in groups.get(visual, []):
            if err or prop not in values:
                out[(visual, prop)] = (None, str(err) if err else f"no value for {prop}")
            else:
                out[(visual, prop)] = (None if values[prop] is None else str(values[prop]), None)
    for e in pairs:
        out.setdefault((e["visual"], e["property"]), (None, "no result from the bridge"))
    return out


def _test_value(e: Mapping[str, Any], current: str) -> str:
    """The value :func:`loopcheck` writes to a ``to_plc`` pair: REAL the midpoint of its range (else 1.0), BOOL the opposite."""
    if _kind(e) == "BOOL":
        cur = _bool(current)
        return "false" if cur is True else "true"
    lo, hi = _number(e.get("eng_lo")), _number(e.get("eng_hi"))
    value = (lo + hi) / 2.0 if lo is not None and hi is not None else 1.0
    cur = _number(current)
    if cur is not None and math.isclose(cur, value, rel_tol=REAL_REL_TOL, abs_tol=REAL_ABS_TOL):
        value = hi if hi is not None and hi != value else value + 1.0
    return repr(float(value))


def loopcheck(up: Upstream, server: str, plan: Sequence[Mapping[str, Any]], step_s: float = DEFAULT_STEP_S,
              timeout_s: float = tags.DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """Check every bound pair of ``plan`` end to end: the model property against the tag value on the server.

    The server must be Connected (``invalid_value`` otherwise, nothing run). ``to_plc`` pairs get a test value (REAL: the
    midpoint of ``eng_lo``/``eng_hi`` when given, else 1.0; BOOL: the opposite of the current value) in one
    ``e3db_set_many``; the model runs ``step_s`` (a binary fraction of a second); every tag is read once with
    ``e3db_read_tags``; the original values are written back in one ``e3db_set_many`` (also when a step fails).
    ``from_plc`` pairs are never forced (a PLC rewrites its outputs every scan): the tag and the property are read after
    the same step and compared. REAL values match within a relative tolerance of 1e-3, BOOL exactly.

    Returns ``{status, server, step_s, pairs: [{pid_tag, signal, plc_tag, visual, property, direction, wrote,
    model_value, plc_value, match, error}], passed, failed, skipped, restored}``; ``status`` is ``ok`` only when every pair
    matched.
    """
    server = tags._req_str("server", server, "Echo1")
    timeout_s = tags._check_timeout(timeout_s)
    step = _step_ok(step_s)
    entries = _check_plan(plan)
    state = tags._server_states(up).get(server)
    if state is None:
        raise tags._unknown_server(server, list(tags._server_states(up)))
    if state != "Connected":
        raise _invalid(f"Server {server!r} is {state}, not Connected. {NOTHING_WRITTEN}",
                       "Connect the server (e3d_tags connect) or run bind_all first; the loop check needs the live link.")
    pairs: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for e in entries:
        d = _direction(e)
        if not (isinstance(e.get("visual"), str) and e["visual"] and isinstance(e.get("property"), str) and e["property"]
                and isinstance(e.get("plc_tag"), str) and e["plc_tag"]) or d is None:
            skipped.append(_skip(e, "invalid_value", "plan entry has no visual, property, plc_tag or direction."))
            continue
        pairs.append({**e, "_dir": d})
    if not pairs:
        return {"status": "ok", "server": server, "step_s": step, "pairs": [], "passed": 0, "failed": 0, "skipped": skipped,
                "restored": True}

    before = _read_properties(up, pairs)
    drive: List[Dict[str, Any]] = []
    wrote: Dict[Tuple[str, str], str] = {}
    for e in pairs:
        key = (e["visual"], e["property"])
        value, err = before[key]
        if e["_dir"] == "to_plc" and err is None and value is not None:
            drive.append(e)
            wrote[key] = _test_value(e, value)
    restored = True
    restore_error: Optional[str] = None
    try:
        if drive:
            pid_apply.apply(up, _group(drive, wrote))
        advance = up.call(RUN_FOR_TOOL, {"seconds": step, "mode": "Fast", "timeoutSec": max(5, int(timeout_s))},
                          timeout_s=timeout_s + core.RUN_HTTP_MARGIN_S)
        evidence = _payload(advance, RUN_FOR_TOOL, up)
        t1 = core._num(evidence.get("t1", evidence.get("time"))) if isinstance(evidence, Mapping) else None
        target = core._num(evidence.get("target")) if isinstance(evidence, Mapping) else None
        advanced = t1 is not None and (target is None or abs(t1 - target) <= core.FOR_TOLERANCE_S)
        names = sorted({e["plc_tag"] for e in pairs})
        data = tags._bridge(up, "e3db_read_tags", {"serverName": server, "tags": names})
        values = data.get("tags") if isinstance(data, Mapping) else None
        if not isinstance(values, Mapping):
            raise E3DError("bridge_outdated", "e3db_read_tags returned an unexpected reply.", docs_anchor="bridge_outdated",
                           hint="Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server.")
        after = _read_properties(up, pairs)
    finally:
        if drive:
            try:
                pid_apply.apply(up, _group(drive, {(e["visual"], e["property"]): before[(e["visual"], e["property"])][0]
                                                   for e in drive}))
            except E3DError as exc:
                restored, restore_error = False, f"{exc.code}: {exc.message}"
    results: List[Dict[str, Any]] = []
    for e in pairs:
        key = (e["visual"], e["property"])
        plc = values.get(e["plc_tag"])
        model, read_err = after[key]
        sent = wrote.get(key)
        error: Optional[str] = read_err or before[key][1]
        if plc is None and error is None:
            error = f"tag {e['plc_tag']!r} is not loaded or has no value"
        if e["_dir"] == "to_plc":
            expect = sent
            if expect is None and error is None:
                error = "no test value could be written"
        else:
            expect = model
        match = error is None and expect is not None and _same(_kind(e), expect, plc)
        results.append({**_ident(e), "visual": e["visual"], "property": e["property"], "direction": e["_dir"], "wrote": sent,
                        "model_value": model, "plc_value": None if plc is None else str(plc), "match": bool(match), "error": error})
    passed = sum(1 for r in results if r["match"])
    out = {"status": "ok" if passed == len(results) and restored and advanced else "failed", "server": server, "step_s": step,
           "pairs": results, "passed": passed, "failed": len(results) - passed, "skipped": skipped, "restored": restored,
           "advanced": advanced}
    if restore_error:
        out["restore_error"] = restore_error
    return out


def _group(pairs: Sequence[Mapping[str, Any]], values: Mapping[Tuple[str, str], Any]) -> Dict[str, Dict[str, Any]]:
    """``{visual: {property: value}}`` for ``pairs`` from ``values`` keyed by ``(visual, property)``."""
    out: Dict[str, Dict[str, Any]] = {}
    for e in pairs:
        out.setdefault(e["visual"], {})[e["property"]] = values[(e["visual"], e["property"])]
    return out
