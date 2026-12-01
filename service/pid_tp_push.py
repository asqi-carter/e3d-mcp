"""Tanks and Pipes push, start and verify for ``e3d_pid`` (PRD 0020 task D).

:func:`push` builds a P&ID graph with the ``tanks_and_pipes`` parts source in this order, and stops at the first step
that cannot go on:

1. ``e3db_tp info``: Tanks and Pipes (T&P) not loaded is ``invalid_value`` before anything is written (so is a graph
   whose sizes or sidecar have problems: the plan is computed before the first write).
2. ``e3db_reset_safe`` once (connects are only possible in the reset state).
3. The fallback nodes and ``process_host`` (a 0.4 m box the script layer hangs on) through ``build.push``, with the
   layout's parts list minus every pipe part and minus the parts of every catalog node.
4. The catalog parts: one ``add_catalog_item`` per catalog item name; the new visuals are told apart by ``Id`` from
   ``enumerate_document`` before and after (freed default names are reused, so a default name is never trusted); one
   ``modify_visual`` renames them to ``<group>__<visual>`` by ``Id``. Mounted parts (pumps, valves, meters) are added
   here too, so that one sizing call covers every part; they are only moved onto a pipe at step 7.
5. One ``modify_visual`` with every size (SI), then ``e3db_tp place`` per part at its layout base.
6. The connects, one pair per ``e3db_tp connect`` call. The allowed connectors come from fresh ``e3db_tp conns``
   replies (``pid_tp.allowed_connectors``). The visual count is read from ``e3db_status`` before and after each call;
   a reply with ``runaway`` true, or a count above the count before plus ``max_new_visuals``, stops everything
   (``status: "runaway"``: no further connect, mount or write).
7. The mounts: ``e3db_tp mount`` on the straight pipe of the connection nearest the planned fraction (measured in flow
   order along the straight pipes, so a pump stays at its suction); the reply's ``rotation`` must equal
   ``pipe_rotation``, else the mount is listed in ``mount_unaligned``.
8. The pump duty (SI) in one ``modify_visual``; 9. ``e3db_reset_safe`` once more (the model is left reset, nothing
   started); 10. one ``e3db_get_many`` read-back decides ``status``.

:func:`start` runs ``pid_tp.start_sequence`` step by step (booleans through ``e3db_set_many``, numbers through
``modify_visual``, each step read back with ``e3db_get_many``). :func:`verify` is read-only.

SI only: every T&P number is written through ``modify_visual`` (SI) and never through ``e3db_set_many`` (it converts
display units: 20000 became 137.9 MPa in the spike). ``e3db_set_many`` is used here for booleans only.

A catalog node that has no connection to mount on (an in-line part of an unconnectable chain) is drawn by the primitive
kit and listed in ``fallback`` with the reason; nothing is guessed.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from service import build, core, guard, parts as parts_mod, pid_apply, pid_layout, pid_tp
from service.errors import E3DError
from service.upstream import Upstream

TP_TOOL = "e3db_tp"
STATUS_TOOL = "e3db_status"
RESET_TOOL = "e3db_reset_safe"
GET_MANY_TOOL = "e3db_get_many"
PROCESS_HOST = "process_host"
PROCESS_HOST_SIZE_M = 0.4
#: Most new visuals one connect may add before the push stops (PRD 0020).
DEFAULT_MAX_NEW_VISUALS = 800
#: Relative tolerance of a numeric read-back.
REL_TOL = 1e-3
ABS_TOL = 1e-9
#: Degrees two rotations may differ by and still be aligned.
ROTATION_TOL_DEG = 0.01
#: Most visuals one connection walk visits.
MAX_WALK = 200

_PIPE_PART_RE = re.compile(r"^pipe_\d+_\d+$")
_SEP = parts_mod.GROUP_PREFIX_SEP


# ------------------------------------------------------------------ small helpers


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _unexpected(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")  # noqa: SLF001


def _call(up: Upstream, tool: str, args: Dict[str, Any], timeout_s: float = build.CALL_TIMEOUT_S) -> Any:
    """Call an upstream tool once; a failure raises the typed error. Returns the decoded reply."""
    res = up.call(tool, args, timeout_s=timeout_s)
    if not res.ok:
        raise core.bridge_error(res.error_message or f"{tool} failed", upstream=up)
    value = res.value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _tp(up: Upstream, action: str, **args: Any) -> Any:
    """One ``e3db_tp`` call."""
    return _call(up, TP_TOOL, {"action": action, **args})


def _tp_dict(up: Upstream, action: str, **args: Any) -> Dict[str, Any]:
    reply = _tp(up, action, **args)
    if not isinstance(reply, dict):
        raise _unexpected(TP_TOOL, f"action {action} did not return an object.")
    return reply


def _tp_rows(up: Upstream, action: str, **args: Any) -> List[Dict[str, Any]]:
    reply = _tp(up, action, **args)
    if not isinstance(reply, list):
        raise _unexpected(TP_TOOL, f"action {action} did not return a list.")
    return [r for r in reply if isinstance(r, dict)]


def _visual_count(up: Upstream) -> int:
    reply = _call(up, STATUS_TOOL, {})
    n = reply.get("visual_count") if isinstance(reply, dict) else None
    if not isinstance(n, int) or isinstance(n, bool):
        raise _unexpected(STATUS_TOOL, "visual_count is missing.")
    return n


def _vec(value: Any) -> Optional[Tuple[float, float, float]]:
    """``(x,y,z)`` text, a 3-list or an ``{x, y, z}`` object as floats, else None."""
    if isinstance(value, str):
        return build.parse_vec(value)
    if isinstance(value, (list, tuple)) and len(value) == 3 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
        return (float(value[0]), float(value[1]), float(value[2]))
    if isinstance(value, Mapping) and all(isinstance(value.get(k), (int, float)) for k in "xyz"):
        return (float(value["x"]), float(value["y"]), float(value["z"]))
    return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _close(a: Any, b: Any) -> bool:
    x, y = _number(a), _number(b)
    return x is not None and y is not None and math.isclose(x, y, rel_tol=REL_TOL, abs_tol=ABS_TOL)


def _same_rotation(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> bool:
    if a is None or b is None:
        return False
    return all(abs((x - y + 180.0) % 360.0 - 180.0) <= ROTATION_TOL_DEG for x, y in zip(a, b))


def _near(a: Optional[Sequence[float]], b: Sequence[float]) -> bool:
    return a is not None and all(abs(a[i] - b[i]) <= build.TOLERANCE_M + 1e-9 for i in range(3))


def _bool_text(value: Any) -> Optional[bool]:
    text = str(value).strip().lower()
    return True if text in ("true", "1") else False if text in ("false", "0") else None


def _read_many(up: Upstream, reads: Mapping[str, Sequence[str]]) -> Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]]:
    """One ``e3db_get_many``: ``{(visual, property): (value text or None, error or None)}``."""
    out: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str]]] = {}
    if not reads:
        return out
    reply = _call(up, GET_MANY_TOOL, {"reads": [{"visual": v, "properties": list(p)} for v, p in reads.items()]})
    if not isinstance(reply, list):
        raise _unexpected(GET_MANY_TOOL)
    for item in reply:
        if not isinstance(item, Mapping):
            continue
        visual, err = str(item.get("visual")), item.get("error")
        values = item.get("values") if isinstance(item.get("values"), Mapping) else {}
        for prop in reads.get(visual, []):
            if err or prop not in values:
                out[(visual, prop)] = (None, str(err) if err else f"no value for {prop}")
            else:
                out[(visual, prop)] = (None if values[prop] is None else str(values[prop]), None)
    for visual, props in reads.items():
        for prop in props:
            out.setdefault((visual, prop), (None, "no result from the bridge"))
    return out


# ------------------------------------------------------------------ the plan


def _source_of(prep: Mapping[str, Any]) -> Any:
    source = prep.get("source")
    if not isinstance(source, pid_tp.TanksAndPipes):
        raise _invalid("this needs parts_source='tanks_and_pipes'.", "Prepare the graph with the tanks_and_pipes source.")
    if prep.get("layout") is None or prep.get("topology") is None:
        raise _invalid("the graph has problems; run check until problems is empty.")
    return source


def _plan(prep: Mapping[str, Any], group: Optional[str], params: Any, solution: Any) -> Dict[str, Any]:
    """Everything push, start and verify need, computed with no upstream call (``invalid_value`` on a problem)."""
    source = _source_of(prep)
    lay, topo = prep["layout"], prep["topology"]
    plist = pid_layout.parts_list(lay, group)  # validates the group and the part count
    name = plist["group"]
    catalog = source.catalog(topo, params)
    cplan = source.connection_plan(topo, lay, params)
    mounted = {m["node_id"] for c in cplan["connections"] for m in c["mounts"]}
    inline_items = pid_tp.INLINE_ITEMS

    cat_parts: List[Dict[str, Any]] = []  # catalog parts in layout order
    fallback: List[Dict[str, Any]] = []
    for nid, entry in lay.nodes.items():
        item = catalog.get(nid, pid_tp.FALLBACK)
        visual = entry["visual"]
        if item == pid_tp.FALLBACK:
            fallback.append({"node_id": nid, "visual": visual, "reason": "no catalog item (primitive kit)"})
        elif item in inline_items and nid not in mounted:
            fallback.append({"node_id": nid, "visual": visual,
                             "reason": f"{item} is mounted on a pipe and no connection carries it (primitive kit)"})
        else:
            cat_parts.append({"node_id": nid, "visual": visual, "name": f"{name}{_SEP}{visual}", "item": item,
                              "at": tuple(entry["at"]), "inline": item in inline_items,
                              "mounted": nid in mounted})
    by_name = {p["name"]: p for p in cat_parts}

    sizes = source.size_writes(lay, params, name, topo)
    if sizes["problems"]:
        raise _invalid(f"the sidecar has {len(sizes['problems'])} sizing problem(s): "
                       + " ".join(f"[{i + 1}] {p}" for i, p in enumerate(sizes["problems"][:20])),
                       "Fix the listed fields.")
    size_writes = [w for w in sizes["writes"] if w["visual"] in by_name]
    duty: Dict[str, Any] = {"writes": [], "skipped": []}
    if solution is not None:
        got = source.duty_writes(solution, lay, params, name, topo)
        dropped = [w for w in got["writes"] if w["visual"] not in by_name]
        duty = {"writes": [w for w in got["writes"] if w["visual"] in by_name],
                "skipped": list(got["skipped"]) + [{"visual": w["visual"],
                                                    "reason": "not a Tanks and Pipes part in this build"}
                                                   for w in dropped]}

    # the build.push parts list: no pipe parts, no parts of catalog nodes, plus the script host
    drop = set()
    views, _ = source._node_views(lay, topo)  # noqa: SLF001
    for p in cat_parts:
        view = views.get(p["node_id"])
        if view is not None:
            drop.update(x["name"] for x in source.parts(view, p["visual"], p["at"]))
        drop.add(p["visual"])
    kept = [dict(x) for x in plist["parts"] if x["name"] not in drop and not _PIPE_PART_RE.match(x["name"])]
    if any(x["name"] == PROCESS_HOST for x in kept):
        raise _invalid(f"a node is named {PROCESS_HOST!r}, which the script host needs.", "Rename the node.")
    lo = lay.bounds.get("min", [0.0, 0.0, 0.0])
    kept.append({"kind": "box", "name": PROCESS_HOST,
                 "at": [lo[0], PROCESS_HOST_SIZE_M / 2, lo[2] - 1.0], "size": [PROCESS_HOST_SIZE_M] * 3})
    build_list = {**{k: v for k, v in plist.items() if k != "parts"}, "parts": kept}
    return {"source": source, "layout": lay, "group": name, "catalog": catalog, "connections": cplan["connections"],
            "unconnectable": cplan["unconnectable"], "parts": cat_parts, "by_name": by_name, "fallback": fallback,
            "sizes": size_writes, "unmapped_fields": sizes["unmapped_fields"], "duty": duty,
            "build_list": build_list, "process_host": f"{name}{_SEP}{PROCESS_HOST}"}


# ------------------------------------------------------------------ push


def _add_catalog_parts(up: Upstream, plan: Mapping[str, Any]) -> Dict[str, str]:
    """Add every catalog part (one call per item name), rename by ``Id``; return ``{full name: Id}``."""
    ids: Dict[str, str] = {}
    renames: List[Dict[str, Any]] = []
    items = [i for i in pid_tp.CATALOG_ITEMS if any(p["item"] == i for p in plan["parts"])]
    for item in items:
        wanted = [p for p in plan["parts"] if p["item"] == item]
        before = {v.get("Id") for v in build._enumerate(up)}  # noqa: SLF001
        reply = _call(up, "add_catalog_item", {"items": [{"CatalogName": pid_tp.CATALOG_NAME, "CatalogItemName": item,
                                                          "Count": len(wanted)}]})
        if isinstance(reply, list):
            # PRD 0021 (E1): the reply names the new parts, in order; a diff would also catch their child visuals.
            fresh = [v for v in reply if isinstance(v, dict) and v.get("Id") is not None]
        else:
            fresh = [v for v in build._enumerate(up) if v.get("Id") not in before]  # noqa: SLF001
        if len(fresh) != len(wanted):
            raise E3DError("app_not_responding",
                           f"Adding {len(wanted)} x {item} created {len(fresh)} visuals, expected {len(wanted)}.",
                           hint="Check the model for stray visuals and that the Tanks and Pipes catalog is loaded.",
                           docs_anchor="app_not_responding")
        for v, part in zip(fresh, wanted):
            ids[part["name"]] = str(v["Id"])
            renames.append({"Id": str(v["Id"]), "Name": part["name"]})
    if renames:
        _call(up, "modify_visual", {"visualInfos": renames})
    return ids


def _numeric_rows(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """``e3db_tp conns`` rows with ``world_center`` and ``world_normal`` as 3-lists (the bridge sends ``(x,y,z)`` text)."""
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        for key in ("world_center", "world_normal"):
            vec = _vec(row.get(key))
            item[key] = list(vec) if vec is not None else None
        out.append(item)
    return out


def _center(reply: Mapping[str, Any], fallback_at: Sequence[float]) -> Tuple[float, float, float]:
    lo, hi = _vec(reply.get("bounds_min")), _vec(reply.get("bounds_max"))
    if lo is not None and hi is not None:
        return ((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, (lo[2] + hi[2]) / 2)
    loc = _vec(reply.get("location"))
    return loc if loc is not None else (float(fallback_at[0]), float(fallback_at[1]), float(fallback_at[2]))


def _connect_all(up: Upstream, plan: Mapping[str, Any], centers: Mapping[str, Tuple[float, float, float]],
                 max_new: int) -> Dict[str, Any]:
    """Connect the planned pairs one per call; returns ``{connections, rule_violations, errors, runaway, not_attempted}``."""
    group = plan["group"]
    done: List[Dict[str, Any]] = []
    violations: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for i, conn in enumerate(plan["connections"]):
        a, b = f"{group}{_SEP}{conn['from']}", f"{group}{_SEP}{conn['to']}"
        entry: Dict[str, Any] = {"from": a, "to": b, "pipes": [], "valves": [], "from_connector": None,
                                 "to_connector": None, "rule_ok": False, "new_visuals": 0, "connected": False}
        try:
            ca, cb = _tp_rows(up, "conns", visual=a), _tp_rows(up, "conns", visual=b)
            allow_a = pid_tp.allowed_connectors("outlet", centers[a], _numeric_rows(ca), centers[b], a)
            allow_b = pid_tp.allowed_connectors("inlet", centers[b], _numeric_rows(cb), centers[a], b)
            entry["allow_from"], entry["allow_to"] = allow_a, allow_b
            before = _visual_count(up)
            reply = _tp_dict(up, "connect", **{"from": a, "to": b, "allow_from": allow_a, "allow_to": allow_b,
                                               "max_new_visuals": max_new})
            after = max(_visual_count(up), reply.get("visual_count_after") if isinstance(
                reply.get("visual_count_after"), int) else 0)
        except E3DError as exc:
            entry["error"] = f"{exc.code}: {exc.message}"[:500]
            errors.append({"from": a, "to": b, "error": entry["error"]})
            done.append(entry)
            continue
        new = reply.get("new_visuals") if isinstance(reply.get("new_visuals"), int) else after - before
        entry.update(pipes=[str(x) for x in reply.get("pipes") or []], valves=[str(x) for x in reply.get("valves") or []],
                     from_connector=reply.get("from_connector"), to_connector=reply.get("to_connector"),
                     rule_ok=reply.get("rule_ok") is True, new_visuals=new, connected=bool(reply.get("pipes")),
                     from_start=ca, visual_count_before=before, visual_count_after=after)
        done.append(entry)
        if reply.get("runaway") is True or after > before + max_new or new > max_new:
            return {"connections": done, "rule_violations": violations, "errors": errors,
                    "runaway": {"from": a, "to": b, "visual_count_before": before, "visual_count_after": after,
                                "new_visuals": new, "max_new_visuals": max_new,
                                "reply_runaway": reply.get("runaway") is True},
                    "not_attempted": [{"from": f"{group}{_SEP}{c['from']}", "to": f"{group}{_SEP}{c['to']}"}
                                      for c in plan["connections"][i + 1:]]}
        if not entry["rule_ok"]:
            violations.append({"from": a, "to": b, "from_connector": entry["from_connector"],
                               "to_connector": entry["to_connector"], "allow_from": allow_a, "allow_to": allow_b})
    return {"connections": done, "rule_violations": violations, "errors": errors, "runaway": None, "not_attempted": []}


def _segments(up: Upstream, conn: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The straight pipes of a connection in flow order: ``{name, length, flipped}`` (flipped: flow runs End to Start)."""
    start_row = next((c for c in conn.get("from_start") or [] if c.get("name") == conn.get("from_connector")), None)
    cur = _vec(start_row.get("world_center")) if isinstance(start_row, Mapping) else None
    segs: List[Dict[str, Any]] = []
    for pipe in conn["pipes"]:
        rows = {r.get("name"): r for r in _tp_rows(up, "conns", visual=pipe)}
        if "Start" not in rows or "End" not in rows:
            continue  # a bend or a fitting
        s, e = _vec(rows["Start"].get("world_center")), _vec(rows["End"].get("world_center"))
        if s is None or e is None:
            continue
        flipped = cur is not None and math.dist(cur, e) < math.dist(cur, s)
        cur = s if flipped else e
        segs.append({"name": pipe, "length": math.dist(s, e), "flipped": flipped})
    return segs


def _place_on(segs: Sequence[Mapping[str, Any]], fraction: float) -> Optional[Tuple[str, float]]:
    """The straight pipe and the local Start-to-End fraction for ``fraction`` of the flow length."""
    if not segs:
        return None
    total = sum(s["length"] for s in segs)
    if total <= 0:
        s = segs[0]
        return s["name"], (1.0 - fraction if s["flipped"] else fraction)
    target, cum = fraction * total, 0.0
    for s in segs:
        if target <= cum + s["length"] + 1e-12 or s is segs[-1]:
            local = (target - cum) / s["length"] if s["length"] > 0 else fraction
            local = min(1.0, max(0.0, local))
            return s["name"], round(1.0 - local if s["flipped"] else local, 6)
        cum += s["length"]
    return None


def _mount_all(up: Upstream, plan: Mapping[str, Any], connected: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """``e3db_tp mount`` for every planned mount; each entry says whether it is aligned and verified."""
    group = plan["group"]
    out: List[Dict[str, Any]] = []
    planned = {(f"{group}{_SEP}{c['from']}", f"{group}{_SEP}{c['to']}"): c for c in plan["connections"]}
    for made in connected:
        conn = planned.get((made["from"], made["to"]))
        if conn is None or not conn["mounts"]:
            continue
        segs = _segments(up, made) if made.get("pipes") else []
        for m in conn["mounts"]:
            name = f"{group}{_SEP}{m['visual']}"
            entry: Dict[str, Any] = {"node_id": m["node_id"], "visual": name, "pipe": None, "fraction": m["fraction"],
                                     "aligned": False, "verified": False}
            spot = _place_on(segs, m["fraction"])
            if spot is None:
                entry["error"] = "no straight pipe on the connection to mount on"
                out.append(entry)
                continue
            pipe, local = spot
            entry.update(pipe=pipe, local_fraction=local)
            try:
                reply = _tp_dict(up, "mount", component=name, pipe=pipe, fraction=local)
            except E3DError as exc:
                entry["error"] = f"{exc.code}: {exc.message}"[:500]
                out.append(entry)
                continue
            rot, prot = _vec(reply.get("rotation")), _vec(reply.get("pipe_rotation"))
            entry.update(aligned=_same_rotation(rot, prot), parent=reply.get("parent"),
                         rotation=reply.get("rotation"), pipe_rotation=reply.get("pipe_rotation"),
                         location=reply.get("location"))
            entry["verified"] = entry["aligned"] and reply.get("parent") == pipe
            if not entry["aligned"]:
                entry["error"] = "mount_unaligned: the component's rotation differs from the pipe's"
            out.append(entry)
    return out


def _read_back(up: Upstream, plan: Mapping[str, Any], expect_loc: Mapping[str, Sequence[float]]) -> Dict[str, Any]:
    """One ``e3db_get_many`` for every sized and duty property and every unmounted part's location."""
    expected: List[Tuple[str, str, Any]] = []
    for w in list(plan["sizes"]) + list(plan["duty"]["writes"]):
        for prop, value in w["properties"].items():
            expected.append((w["visual"], prop, value))
    reads: Dict[str, List[str]] = {}
    for visual, prop, _ in expected:
        reads.setdefault(visual, [])
        if prop not in reads[visual]:
            reads[visual].append(prop)
    for visual in expect_loc:
        reads.setdefault(visual, []).append("WorldLocation")
    got = _read_many(up, reads)
    failures: List[Dict[str, Any]] = []
    checked = 0
    for visual, prop, value in expected:
        text, err = got[(visual, prop)]
        checked += 1
        if err or not _close(text, value):
            failures.append({"visual": visual, "property": prop, "expected": value, "observed": text, "error": err})
    for visual, base in expect_loc.items():
        text, err = got[(visual, "WorldLocation")]
        checked += 1
        if err or not _near(_vec(text), base):
            failures.append({"visual": visual, "property": "WorldLocation", "expected": list(base), "observed": text,
                             "error": err})
    return {"verified": not failures, "checked": checked, "failures": failures}


def push(up: Upstream, prep: Mapping[str, Any], group: Optional[str], replace: bool, params: Any = None,
         solution: Any = None, max_new_visuals: int = DEFAULT_MAX_NEW_VISUALS) -> Dict[str, Any]:
    """Build the graph of ``prep`` with Tanks and Pipes parts and verify it; see the module docstring for the order.

    ``prep`` is the ``e3d_pid`` preparation (``source`` must be the ``tanks_and_pipes`` source, ``layout`` and
    ``topology`` set); ``params`` the 0019 sidecar (``process.Params``) and ``solution`` its solved operating point
    (both optional; sizes come from the sidecar, the duty from the solution). T&P not loaded, an invalid group and a
    sizing problem are ``invalid_value`` before the first write. Returns ``{status, action, parts_source, group,
    nodes, connections, mounts, sizes, duty, unconnectable, fallback, rule_violations, visual_count}`` plus
    ``mount_unaligned``, ``errors``, ``readback`` and ``unmapped_fields``; ``status`` is ``ok`` only when every
    connection, mount and read-back verified, ``runaway`` when the visual-count guard stopped the connects (then
    ``runaway`` and ``not_attempted`` say where), else ``unverified``.
    """
    if not isinstance(max_new_visuals, int) or isinstance(max_new_visuals, bool) or max_new_visuals < 0:
        raise _invalid("max_new_visuals must be an integer of 0 or more.")
    plan = _plan(prep, group, params, solution)
    name = plan["group"]
    info = _tp_dict(up, "info")
    if info.get("found") is not True:
        raise _invalid("Tanks and Pipes is not loaded in the open model.",
                       "Load the Tanks and Pipes package in Emulate3D (its catalog is TanksAndPipesCatalog).")
    _call(up, RESET_TOOL, {})
    built = build.push(up, parts_mod.normalise(plan["build_list"]), replace)
    result: Dict[str, Any] = {
        "status": "unverified", "action": "push", "parts_source": pid_tp.NAME, "group": name, "nodes": [],
        "connections": [], "mounts": [], "mount_unaligned": [], "sizes": plan["sizes"], "duty": plan["duty"],
        "unconnectable": plan["unconnectable"], "fallback": plan["fallback"], "rule_violations": [],
        "unmapped_fields": plan["unmapped_fields"], "errors": [], "build": built, "visual_count": None}
    if built.get("status") != "ok":
        result["errors"].append("the fallback parts and the script host were not verified; nothing else was built")
        return result

    ids = _add_catalog_parts(up, plan)
    names_now = {v.get("Name") for v in build._enumerate(up)}  # noqa: SLF001
    for missing in sorted(n for n in ids if n not in names_now):
        result["errors"].append(f"{missing} was not renamed")
    if plan["sizes"]:
        _call(up, "modify_visual", {"visualInfos": [{"Id": ids[w["visual"]], "Properties": dict(w["properties"])}
                                                    for w in plan["sizes"]]})
    centers: Dict[str, Tuple[float, float, float]] = {}
    expect_loc: Dict[str, Tuple[float, float, float]] = {}
    for p in plan["parts"]:
        placed = _tp_dict(up, "place", visual=p["name"], base=build.fmt_vec(p["at"]))
        centers[p["name"]] = _center(placed, p["at"])
        if not p["mounted"]:
            expect_loc[p["name"]] = tuple(float(c) for c in p["at"])  # type: ignore[assignment]

    done = _connect_all(up, plan, centers, max_new_visuals)
    result["connections"] = [{k: v for k, v in c.items() if k not in ("from_start", "allow_from", "allow_to")}
                             for c in done["connections"]]
    result["rule_violations"] = done["rule_violations"]
    result["errors"].extend(f"connect {e['from']} -> {e['to']}: {e['error']}" for e in done["errors"])
    result["nodes"] = _nodes(plan, ids)
    if done["runaway"] is not None:
        result.update(status="runaway", runaway=done["runaway"], not_attempted=done["not_attempted"])
        result["visual_count"] = done["runaway"]["visual_count_after"]
        return result

    mounts = _mount_all(up, plan, [c for c in done["connections"] if c.get("connected")])
    result["mounts"] = [{k: v for k, v in m.items()} for m in mounts]
    result["mount_unaligned"] = [m["visual"] for m in mounts if m.get("pipe") and not m["aligned"]]
    planned_mounts = sum(len(c["mounts"]) for c in plan["connections"])
    if len(mounts) < planned_mounts:
        result["errors"].append(f"{planned_mounts - len(mounts)} mount(s) were not attempted: their connection failed")
    if plan["duty"]["writes"]:
        _call(up, "modify_visual", {"visualInfos": [{"Id": ids[w["visual"]], "Properties": dict(w["properties"])}
                                                    for w in plan["duty"]["writes"]]})
    _call(up, RESET_TOOL, {})
    readback = _read_back(up, plan, {k: v for k, v in expect_loc.items() if k in ids})
    result["readback"] = readback
    result["visual_count"] = _visual_count(up)
    ok = (not result["errors"] and not done["errors"] and not result["rule_violations"] and readback["verified"]
          and all(c["connected"] for c in done["connections"]) and len(mounts) == planned_mounts
          and all(m["verified"] for m in mounts))
    result["status"] = "ok" if ok else "unverified"
    for n in result["nodes"]:
        if n["catalog"] != pid_tp.FALLBACK:
            n["verified"] = ok
    return result


def _nodes(plan: Mapping[str, Any], ids: Mapping[str, str]) -> List[Dict[str, Any]]:
    """One entry per layout node: catalog nodes with their visual name and Id, fallback nodes by the primitive kit."""
    out: List[Dict[str, Any]] = []
    fallback = {f["node_id"] for f in plan["fallback"]}
    group = plan["group"]
    for nid, entry in plan["layout"].nodes.items():
        full = f"{group}{_SEP}{entry['visual']}"
        if nid in fallback:
            out.append({"node_id": nid, "visual": full, "catalog": pid_tp.FALLBACK, "verified": True})
        else:
            out.append({"node_id": nid, "visual": full, "catalog": plan["catalog"].get(nid), "id": ids.get(full),
                        "verified": False})
    return out


# ------------------------------------------------------------------ start


def _find_ids(up: Upstream, names: Sequence[str]) -> Dict[str, str]:
    known = {str(v.get("Name")): str(v.get("Id")) for v in build._enumerate(up)}  # noqa: SLF001
    return {n: known[n] for n in names if n in known}


def start(up: Upstream, prep: Mapping[str, Any], group: Optional[str], params: Any = None,
          solution: Any = None) -> Dict[str, Any]:
    """Run the start sequence of the T&P parts of ``group`` step by step; no connect is ever made.

    ``e3db_tp list`` (prefix ``<group>__``) feeds ``pid_tp.start_sequence``; its steps run in order: ``reset``
    (``e3db_reset_safe``), ``energise`` / ``activate`` / ``start`` (booleans, one ``e3db_set_many`` each), ``open``
    (numbers, one ``modify_visual``, SI). Every step is read back with one ``e3db_get_many``; a step that does not
    verify stops the sequence. Returns ``{status, action: "start", group, steps: [{step, tool, writes, skipped,
    verified}]}`` (``status`` ``ok`` only when every step verified, else ``unverified`` with ``stopped_at``).
    """
    source = _source_of(prep)
    name = pid_layout.default_group(prep["layout"]) if group is None else group
    tp_list = _tp_rows(up, "list", prefix=f"{name}{_SEP}")
    steps = source.start_sequence(prep["layout"], params, solution, tp_list)
    results: List[Dict[str, Any]] = []
    stopped: Optional[str] = None
    for step in steps:
        writes = step["writes"]
        entry: Dict[str, Any] = {"step": step["step"], "tool": step["tool"], "writes": writes,
                                 "skipped": step.get("skipped", []), "verified": False}
        results.append(entry)
        if step["tool"] == RESET_TOOL:
            reply = _call(up, RESET_TOOL, {})
            entry["verified"] = not (isinstance(reply, Mapping) and _number(reply.get("time")) not in (None, 0.0))
        elif not writes:
            entry["verified"] = True
        elif step["tool"] == "e3db_set_many":
            for w in writes:
                if not all(isinstance(v, bool) for v in w["properties"].values()):
                    raise _invalid(f"{w['visual']}: e3db_set_many takes booleans only for Tanks and Pipes; numbers go "
                                   "through modify_visual in SI.")
            applied = pid_apply.apply(up, [{"visual": w["visual"], "properties": w["properties"]} for w in writes])
            entry["verified"] = applied["status"] == "ok" and _verify_writes(up, writes, entry)
        elif step["tool"] == "modify_visual":
            ids = _find_ids(up, [w["visual"] for w in writes])
            lost = [w["visual"] for w in writes if w["visual"] not in ids]
            if lost:
                entry["error"] = f"not found in the model: {', '.join(lost)}"
            else:
                _call(up, "modify_visual", {"visualInfos": [{"Id": ids[w["visual"]], "Properties": dict(w["properties"])}
                                                            for w in writes]})
                entry["verified"] = _verify_writes(up, writes, entry)
        if not entry["verified"]:
            stopped = step["step"]
            break
    out = {"status": "ok" if stopped is None else "unverified", "action": "start", "group": name, "steps": results}
    if stopped is not None:
        out["stopped_at"] = stopped
    return out


def _verify_writes(up: Upstream, writes: Sequence[Mapping[str, Any]], entry: Dict[str, Any]) -> bool:
    """Read every written property back with one ``e3db_get_many``; failures go to ``entry['failures']``."""
    reads = {w["visual"]: list(w["properties"]) for w in writes}
    got = _read_many(up, reads)
    failures: List[Dict[str, Any]] = []
    for w in writes:
        for prop, value in w["properties"].items():
            text, err = got[(w["visual"], prop)]
            ok = (not err) and ((_bool_text(text) is value) if isinstance(value, bool) else _close(text, value))
            if not ok:
                failures.append({"visual": w["visual"], "property": prop, "expected": value, "observed": text,
                                 "error": err})
    if failures:
        entry["failures"] = failures
    return not failures


# ------------------------------------------------------------------ verify


def _reaches(up: Upstream, start_name: str, target: str, stop_at: Sequence[str],
             cache: Dict[str, List[Dict[str, Any]]]) -> bool:
    """True when a chain of connected connectors leads from ``start_name`` to ``target`` (not through other parts)."""
    seen, queue, visits = {start_name}, [start_name], 0
    while queue and visits < MAX_WALK:
        current = queue.pop(0)
        visits += 1
        if current not in cache:
            cache[current] = _tp_rows(up, "conns", visual=current)
        for c in cache[current]:
            other = c.get("connected_to")
            if not isinstance(other, str) or not other:
                continue
            visual = other.rsplit(".", 1)[0]
            if visual == target:
                return True
            if visual in seen:
                continue
            seen.add(visual)
            if visual not in stop_at:
                queue.append(visual)
    return False


def verify(up: Upstream, prep: Mapping[str, Any], group: Optional[str], params: Any = None) -> Dict[str, Any]:
    """Check the model against the plan without writing anything.

    Every planned part is present (``e3db_tp list``) and at its base (``e3db_get_many``); every planned connection is
    present on the planned parts (``e3db_tp conns``, following connected connectors through pipes and valves, never
    through another part); every planned mount is parented to a pipe with the pipe's rotation; the fallback parts and
    the script host are checked with the group census. ``params`` only decides which boundaries are catalog parts.
    Returns the 0018 ``verify`` shape ``{status, action, group, exists, nodes, missing, misplaced, orphans,
    coverage}`` plus ``connections`` ``[{from, to, present}]`` and ``mounts`` ``[{node_id, visual, pipe, present,
    aligned}]``.
    """
    plan = _plan(prep, group, params, None)
    name = plan["group"]
    lay = plan["layout"]
    rows = {str(r.get("name")): r for r in _tp_rows(up, "list", prefix=f"{name}{_SEP}")}
    census = build.census(up, name)
    bplan = parts_mod.normalise(plan["build_list"])
    missing_b, misplaced_b, orphans = build._verify(bplan, census)  # noqa: SLF001
    orphans = [o for o in orphans if o not in plan["by_name"]]
    missing = list(missing_b)
    misplaced: List[Dict[str, Any]] = list(misplaced_b)

    reads: Dict[str, List[str]] = {}
    for p in plan["parts"]:
        if p["name"] in rows and not p["mounted"]:
            reads.setdefault(p["name"], []).append("WorldLocation")
    mount_plan = [(c, m) for c in plan["connections"] for m in c["mounts"]]
    for _, m in mount_plan:
        full = f"{name}{_SEP}{m['visual']}"
        parent = rows.get(full, {}).get("parent")
        if full in rows and parent:
            reads.setdefault(full, []).append("WorldRotationDegrees")
            reads.setdefault(str(parent), [])
            if "WorldRotationDegrees" not in reads[str(parent)]:
                reads[str(parent)].append("WorldRotationDegrees")
    got = _read_many(up, reads)

    nodes: List[Dict[str, Any]] = []
    fallback_ids = {f["node_id"] for f in plan["fallback"]}
    seen = {str(c.get("name")): c.get("location") for c in census.get("children") or [] if isinstance(c, dict)}
    world = {p.name: p.world for p in bplan.parts}
    for nid, entry in lay.nodes.items():
        full = f"{name}{_SEP}{entry['visual']}"
        if nid in fallback_ids:
            if full not in world:
                continue  # the kit drew nothing for this node
            observed = seen.get(full) if full in seen else None
            ok = full in seen and _near(build.parse_vec(observed), world[full])
            nodes.append({"node_id": nid, "visual": full, "verified": ok, "observed": observed,
                          "expected": list(world[full])})
            continue
        part = plan["by_name"][full]
        want = part["at"]
        if full not in rows:
            missing.append(full)
            nodes.append({"node_id": nid, "visual": full, "verified": False, "observed": None, "expected": list(want)})
            continue
        observed, ok = None, True
        if not part["mounted"]:
            observed, err = got[(full, "WorldLocation")]
            ok = not err and _near(_vec(observed), want)
            if not ok:
                misplaced.append({"node_id": nid, "name": full, "expected": list(want), "observed": observed})
        nodes.append({"node_id": nid, "visual": full, "verified": ok, "observed": observed, "expected": list(want)})
    host = plan["process_host"]
    if host not in seen and host not in missing:
        missing.append(host)

    connectable = [p["name"] for p in plan["parts"] if not p["inline"]]
    cache: Dict[str, List[Dict[str, Any]]] = {}
    connections: List[Dict[str, Any]] = []
    for c in plan["connections"]:
        a, b = f"{name}{_SEP}{c['from']}", f"{name}{_SEP}{c['to']}"
        present = a in rows and b in rows and _reaches(up, a, b, connectable, cache)
        connections.append({"from": a, "to": b, "present": present})
    mounts: List[Dict[str, Any]] = []
    for _, m in mount_plan:
        full = f"{name}{_SEP}{m['visual']}"
        row = rows.get(full)
        parent = row.get("parent") if row else None
        prow = rows.get(str(parent)) if parent else None
        if prow is not None:
            is_pipe = "pipe" in str(prow.get("native_type", "")).lower()
        else:  # the list only has pipes under a part of the prefix: ask the parent for its Start and End connectors
            try:
                names = {c.get("name") for c in _tp_rows(up, "conns", visual=str(parent))} if parent else set()
            except E3DError:
                names = set()
            is_pipe = {"Start", "End"} <= names
        aligned = False
        if row and parent and is_pipe:
            aligned = _same_rotation(_vec(got[(full, "WorldRotationDegrees")][0]),
                                     _vec(got[(str(parent), "WorldRotationDegrees")][0]))
        mounts.append({"node_id": m["node_id"], "visual": full, "pipe": parent if is_pipe else None,
                       "present": bool(row and is_pipe), "aligned": aligned})
    coverage = {"nodes_total": len(lay.nodes), "built": len(nodes), "placeholders": len(lay.unmapped),
                "logic_only": len(lay.logic_only), "not_built": len(lay.nodes) - len(nodes),
                "catalog": len(plan["parts"]), "fallback": len(plan["fallback"])}
    ok = (bool(census.get("exists")) and not missing and not misplaced and not orphans
          and all(n["verified"] for n in nodes) and all(c["present"] for c in connections)
          and all(m["present"] and m["aligned"] for m in mounts))
    return {"status": "ok" if ok else "unverified", "action": "verify", "group": name,
            "exists": bool(census.get("exists")), "nodes": nodes, "missing": missing, "misplaced": misplaced,
            "orphans": orphans, "coverage": coverage, "connections": connections, "mounts": mounts}
