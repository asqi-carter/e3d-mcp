"""Tag map, naming rules, bind plan and unmatched report for ``e3d_pid`` (standard library only; PRD 0018 task 4).

Inputs are a controller tag list (``name``, ``data_type``) and an optional tag map (``pid_tag``, ``plc_tag``,
``signal`` and optionally ``data_type``, ``direction``, ``eng_lo``, ``eng_hi``, ``units``), each as CSV text or a list
of objects. :func:`parse_plc_tags` and :func:`parse_tagmap` return ``(rows, problems)``; a problem names the row.

:func:`bind_plan` matches the drawing tags of a topology to controller tags and returns the plan and the report. It
binds nothing. Conventions:

* Expected signals per node come from the node type and kind (:func:`expected_signals`). A signal is *required* or
  optional; only required signals can be ``unmatched_pid``.
* A tag map row for a (drawing tag, signal) pair wins; the auto rules are not used for that pair, and a controller tag
  that only an auto rule would have matched is listed in ``unmatched_plc`` with reason ``superseded_by_tagmap``.
* Auto rule: normalise (upper case, keep ``A-Z0-9``) and match the normalised drawing tag plus one suffix of the
  signal. Several distinct controller tags for one pair are ``ambiguous``; one controller tag claimed by two pairs is a
  ``conflict``; a wrong data type is ``type_mismatch``. None of these three is in the plan.
* A tag map row that names a drawing tag that does not exist, a signal the node does not take, or a controller tag that
  is not in the list binds nothing; it is listed in ``tagmap_unused`` (an addition to the documented result keys).

Directions: ``to_plc`` (access ``write_to_plc``) for ``pv sw run_fb open_fb closed_fb``; ``from_plc`` (access
``read_from_plc``) for ``cmd out run speed``.
"""
from __future__ import annotations

import csv
import io
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .errors import E3DError
from .pid_graph import LOGIC_LOCATIONS, Topology
from .pid_parts import MOUNTED_KINDS, PUMP_KINDS

#: signal -> direction, in the order a node's signals are reported.
SIGNAL_DIRECTION: Dict[str, str] = {
    "pv": "to_plc", "sw": "to_plc", "cmd": "from_plc", "out": "from_plc", "run": "from_plc", "run_fb": "to_plc",
    "open_fb": "to_plc", "closed_fb": "to_plc", "speed": "from_plc",
}
ACCESS: Dict[str, str] = {"to_plc": "write_to_plc", "from_plc": "read_from_plc"}
_DIRECTION_ALIASES: Dict[str, str] = {
    "to_plc": "to_plc", "write_to_plc": "to_plc", "from_plc": "from_plc", "read_from_plc": "from_plc"}
REAL_SIGNALS = frozenset({"pv", "out", "speed"})
#: signal -> auto-match suffixes; "" means the drawing tag alone (rule ``exact``).
SUFFIXES: Dict[str, Tuple[str, ...]] = {
    "pv": ("", "PV", "VAL"), "sw": ("", "SW"), "cmd": ("CMD", "OPEN"), "out": ("OUT", "CV", "POS"),
    "run": ("RUN", "START"), "run_fb": ("RUNFB", "RUNNING", "FB"), "open_fb": ("ZSO", "OPENFB"),
    "closed_fb": ("ZSC", "CLOSEDFB"), "speed": ("SPD", "SPEED", "SPEEDREF"),
}
PLC_COLUMNS = ("name", "data_type")
TAGMAP_COLUMNS = ("pid_tag", "plc_tag", "signal", "data_type", "direction", "eng_lo", "eng_hi", "units")
TAGMAP_REQUIRED = ("pid_tag", "plc_tag", "signal")
ONOFF_KINDS = ("on_off_valve", "solenoid_valve", "motor_operated_valve")

_NORM_RE = re.compile(r"[^A-Z0-9]")


def normalize(text: Any) -> str:
    """Upper-case ``text`` and keep only ``A-Z`` and ``0-9``."""
    return _NORM_RE.sub("", str(text).upper()) if text is not None else ""


# ------------------------------------------------------------------ parsing


def _cell(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ("" if v is None else str(v).strip())


def _records(data: Any, what: str, columns: Sequence[str], required: Sequence[str], strict: bool
             ) -> Tuple[List[Tuple[int, Dict[str, Any]]], List[str]]:
    """Return ``[(row number, {column: value})]`` from CSV text or a list of objects, and the header problems."""
    problems: List[str] = []
    if isinstance(data, str):
        text = data.lstrip("﻿")
        if not text.strip():
            return [], ([] if not required or what == "tag map" else [f"{what}: empty input, a header row is required"])
        reader = csv.reader(io.StringIO(text))
        raw = [r for r in reader if any(c.strip() for c in r)]
        header = [c.strip().lower() for c in raw[0]]
        seen = set()
        for c in header:
            if c in seen:
                problems.append(f"{what} header: duplicate column {c!r}")
            seen.add(c)
        unknown = [c for c in header if c not in columns]
        problems += [f"{what} header: missing required column {c!r}" for c in required if c not in header]
        if strict:
            problems += [f"{what} header: unknown column {c!r} (columns: {', '.join(columns)})" for c in unknown]
        if problems:
            return [], problems
        out: List[Tuple[int, Dict[str, Any]]] = []
        for i, cells in enumerate(raw[1:], start=1):
            if len(cells) > len(header):
                problems.append(f"{what} row {i}: {len(cells)} cells but the header has {len(header)}")
                continue
            out.append((i, {h: (cells[j] if j < len(cells) else "") for j, h in enumerate(header)}))
        return out, problems
    if isinstance(data, (list, tuple)):
        out = []
        for i, item in enumerate(data, start=1):
            if not isinstance(item, Mapping):
                problems.append(f"{what} row {i}: must be an object, got {type(item).__name__}")
                continue
            rec = {str(k).strip().lower(): v for k, v in item.items()}
            if strict:
                bad = sorted(k for k in rec if k not in columns)
                if bad:
                    problems.append(f"{what} row {i}: unknown field {bad[0]!r} (fields: {', '.join(columns)})")
                    continue
            out.append((i, rec))
        return out, problems
    return [], [f"{what} must be CSV text or a list of objects, got {type(data).__name__}"]


def _number(v: Any) -> Tuple[Optional[float], bool]:
    """Return ``(value, ok)``; blank is ``(None, True)``."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None, True
    if isinstance(v, bool):
        return None, False
    try:
        f = float(v.strip() if isinstance(v, str) else v)
    except (TypeError, ValueError):
        return None, False
    return (f, True) if math.isfinite(f) else (None, False)


def parse_plc_tags(data: Any) -> Tuple[List[Dict[str, str]], List[str]]:
    """Parse a controller tag list (CSV with ``name,data_type`` or a list of objects) into ``[{name, data_type}]``.

    Extra columns are ignored; ``data_type`` is upper-cased. Returns ``(rows, problems)``.
    """
    records, problems = _records(data, "controller tag list", PLC_COLUMNS, PLC_COLUMNS, False)
    rows: List[Dict[str, str]] = []
    for i, rec in records:
        name, dtype = _cell(rec.get("name")), _cell(rec.get("data_type"))
        if not name:
            problems.append(f"controller tag list row {i}: name is empty")
        elif "data_type" not in rec:
            problems.append(f"controller tag list row {i} ({name}): data_type is missing")
        else:
            rows.append({"name": name, "data_type": dtype.upper()})
    return rows, problems


def parse_tagmap(data: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Parse a tag map (CSV or list of objects) into rows with the eight tag map keys.

    Only ``pid_tag``, ``plc_tag`` and ``signal`` are required. ``signal`` is lower-cased and must be known;
    ``direction`` (``to_plc``/``from_plc``, or the access names) must agree with the signal; ``eng_lo``/``eng_hi``
    become floats. A blank or ``None`` input is an empty map. Returns ``(rows, problems)``.
    """
    if data is None:
        return [], []
    records, problems = _records(data, "tag map", TAGMAP_COLUMNS, TAGMAP_REQUIRED, True)
    rows: List[Dict[str, Any]] = []
    for i, rec in records:
        where = f"tag map row {i} ({_cell(rec.get('pid_tag')) or '?'})"
        bad: List[str] = []
        for col in TAGMAP_REQUIRED:
            if not _cell(rec.get(col)):
                bad.append(f"{col} is empty")
        signal = _cell(rec.get("signal")).lower()
        if signal and signal not in SIGNAL_DIRECTION:
            bad.append(f"unknown signal {signal!r} (signals: {', '.join(SIGNAL_DIRECTION)})")
        direction: Optional[str] = None
        raw_dir = _cell(rec.get("direction")).lower()
        if raw_dir:
            direction = _DIRECTION_ALIASES.get(raw_dir)
            if direction is None:
                bad.append(f"unknown direction {raw_dir!r} (use to_plc or from_plc)")
            elif signal in SIGNAL_DIRECTION and direction != SIGNAL_DIRECTION[signal]:
                bad.append(f"direction {raw_dir!r} contradicts signal {signal!r} (which is {SIGNAL_DIRECTION[signal]})")
        nums: Dict[str, Optional[float]] = {}
        for col in ("eng_lo", "eng_hi"):
            nums[col], ok = _number(rec.get(col))
            if not ok:
                bad.append(f"{col} {rec.get(col)!r} is not a number")
        if nums.get("eng_lo") is not None and nums.get("eng_hi") is not None and nums["eng_lo"] > nums["eng_hi"]:
            bad.append("eng_lo is above eng_hi")
        if bad:
            problems += [f"{where}: {b}" for b in bad]
            continue
        rows.append({"pid_tag": _cell(rec.get("pid_tag")), "plc_tag": _cell(rec.get("plc_tag")), "signal": signal,
                     "data_type": _cell(rec.get("data_type")).upper() or None, "direction": direction,
                     "eng_lo": nums["eng_lo"], "eng_hi": nums["eng_hi"], "units": _cell(rec.get("units")) or None})
    return rows, problems


# ------------------------------------------------------------------ expected signals


def _kind(node: Mapping[str, Any]) -> str:
    k = node.get("kind")
    return re.sub(r"[\s-]+", "_", k.strip().lower()) if isinstance(k, str) else ""


def _attrs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    a = node.get("attributes")
    return a if isinstance(a, Mapping) else {}


def _location(node: Mapping[str, Any]) -> str:
    loc = _attrs(node).get("location")
    return re.sub(r"[\s-]+", "_", loc.strip().lower()) if isinstance(loc, str) else ""


def _is_logic_only(node: Mapping[str, Any]) -> bool:
    return node.get("type") == "Instrument" and _location(node) in LOGIC_LOCATIONS


def _signals_of(node: Mapping[str, Any]) -> List[Tuple[str, bool, bool]]:
    """Return ``[(signal, required, auto)]`` for a node: ``auto`` false means only a tag map row can bind it."""
    ntype, kind = node.get("type"), _kind(node)
    if ntype == "Instrument":
        if _is_logic_only(node):
            return []
        role = _attrs(node).get("role")
        what = kind or (role.strip().lower() if isinstance(role, str) else "")
        if what == "transmitter":
            return [("pv", True, True)]
        if what == "switch":
            return [("sw", True, True)]
        return []
    if ntype == "Component":
        if kind == "control_valve":
            return [("out", True, True)]
        if kind in ONOFF_KINDS:
            return [("cmd", True, True), ("open_fb", False, True), ("closed_fb", False, True)]
        return []
    if ntype == "Equipment":
        if kind in PUMP_KINDS:
            driver = _attrs(node).get("driver")
            vfd = isinstance(driver, str) and driver.strip().lower() == "vfd"
            return [("run", True, True), ("run_fb", False, True), ("speed", False, vfd)]
        if kind in MOUNTED_KINDS:
            return [("run", True, True)]
    return []


def _nodes(topology: Topology) -> List[Dict[str, Any]]:
    graph = topology.graph
    if graph is None:
        raise E3DError("invalid_value", "the topology carries no graph; build it with pid_graph.topology(graph).",
                       hint="Pass the Topology returned by service.pid_graph.topology().")
    return sorted(graph.nodes, key=lambda n: n["id"])


def _pid_tag(node: Mapping[str, Any]) -> Optional[str]:
    t = node.get("tag")
    return t if isinstance(t, str) and t.strip() else None


def expected_signals(topology: Topology) -> List[Dict[str, Any]]:
    """Return the signals each node should have: ``[{node_id, pid_tag, signal, required, auto}]``, by node id.

    ``auto`` is false for a signal only a tag map row can bind (``speed`` on a pump that is not VFD driven).
    """
    out: List[Dict[str, Any]] = []
    for node in _nodes(topology):
        for signal, required, auto in _signals_of(node):
            out.append({"node_id": node["id"], "pid_tag": _pid_tag(node), "signal": signal, "required": required,
                        "auto": auto})
    return out


# ------------------------------------------------------------------ bind plan


def _expected_type(signal: str) -> str:
    return "REAL" if signal in REAL_SIGNALS else "BOOL"


def bind_plan(topology: Topology, lay: Any, source: Any, plc_tags: Sequence[Mapping[str, Any]],
              tagmap: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Match drawing tags to controller tags and return the bind plan and unmatched report (binds nothing).

    ``plc_tags`` and ``tagmap`` are parsed rows (:func:`parse_plc_tags`, :func:`parse_tagmap`). ``lay`` is the
    :class:`service.pid_layout.Layout` (or ``None``: visuals are then ``None``); ``source`` is the parts source that
    names the property of each signal. Returns ``{plan, matched, ambiguous, conflicts, type_mismatch, unmatched_pid,
    unmatched_plc, logic_only, summary, tagmap_unused}``; see the module docstring.
    """
    nodes = _nodes(topology)
    by_node = {n["id"]: n for n in nodes}
    types: Dict[str, str] = {}
    for row in plc_tags:
        types.setdefault(row["name"], str(row.get("data_type") or "").upper())
    by_norm: Dict[str, List[str]] = {}
    for name in types:
        by_norm.setdefault(normalize(name), []).append(name)

    # Tag map rows, by (node id, signal); a row names a node by tag or by id.
    key_to_node: Dict[str, str] = {}
    for n in nodes:
        for k in (_pid_tag(n), n["id"]):
            if k and normalize(k):
                key_to_node.setdefault(normalize(k), n["id"])
    rows_by_pair: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
    tagmap_unused: List[Dict[str, Any]] = []

    def unused(row: Mapping[str, Any], reason: str) -> None:
        tagmap_unused.append({"pid_tag": row["pid_tag"], "plc_tag": row["plc_tag"], "signal": row["signal"],
                              "reason": reason})

    for row in tagmap or ():
        nid = key_to_node.get(normalize(row["pid_tag"]))
        if nid is None:
            unused(row, "no_such_node")
        elif row["signal"] not in {s for s, _, _ in _signals_of(by_node[nid])} and not (
                row["signal"] == "speed" and by_node[nid].get("type") == "Equipment"
                and _kind(by_node[nid]) in PUMP_KINDS):
            unused(row, "signal_not_applicable")
        else:
            rows_by_pair.setdefault((nid, row["signal"]), []).append(row)

    # Resolve every expected (node, signal) pair to one candidate, several, or none.
    resolved: List[Dict[str, Any]] = []  # {pair, plc_tag, rule, row}
    ambiguous: List[Dict[str, Any]] = []
    unmatched_pid: List[Dict[str, Any]] = []
    superseded: Dict[str, Dict[str, Any]] = {}
    optional_unmatched = 0
    expected_required = expected_optional = 0

    pairs: List[Tuple[Mapping[str, Any], str, bool, bool]] = []
    for n in nodes:
        sigs = _signals_of(n)
        have = {s for s, _, _ in sigs}
        for s, required, auto in sigs:
            pairs.append((n, s, required, auto))
        if n.get("type") == "Equipment" and _kind(n) in PUMP_KINDS and (n["id"], "speed") in rows_by_pair \
                and "speed" not in have:
            pairs.append((n, "speed", False, False))

    for node, signal, required, auto in pairs:
        if required:
            expected_required += 1
        elif auto or (node["id"], signal) in rows_by_pair:
            expected_optional += 1
        pid_tag = _pid_tag(node)
        info = {"node_id": node["id"], "pid_tag": pid_tag, "signal": signal}
        rows = rows_by_pair.get((node["id"], signal), [])
        cands: List[Dict[str, Any]] = []
        reason = "no_candidate"
        auto_names: List[Tuple[str, str]] = []
        if pid_tag and normalize(pid_tag):
            for suffix in SUFFIXES[signal]:
                for name in by_norm.get(normalize(pid_tag) + suffix, ()):
                    auto_names.append((name, "exact" if suffix == "" else f"suffix:{suffix}"))
        if rows:
            seen: set = set()
            for row in rows:
                if row["plc_tag"] in seen:
                    continue
                seen.add(row["plc_tag"])
                if row["plc_tag"] in types:
                    cands.append({"plc_tag": row["plc_tag"], "rule": "tagmap", "row": row})
                else:
                    unused(row, "plc_tag_not_in_controller_list")
                    reason = "tagmap_plc_tag_not_in_controller_list"
            for name, _ in auto_names:
                if name not in seen:
                    superseded.setdefault(name, {**info, "by": sorted(seen)[0]})
        elif auto:
            seen_auto: set = set()
            for name, rule in auto_names:
                if name not in seen_auto:
                    seen_auto.add(name)
                    cands.append({"plc_tag": name, "rule": rule, "row": None})
        if not cands:
            if required:
                unmatched_pid.append({**info, "reason": reason})
            elif auto:
                optional_unmatched += 1
        elif len(cands) > 1:
            ambiguous.append({**info, "candidates": [{"plc_tag": c["plc_tag"], "rule": c["rule"]} for c in cands]})
        else:
            resolved.append({**info, "plc_tag": cands[0]["plc_tag"], "rule": cands[0]["rule"],
                             "row": cands[0]["row"], "node": node})

    # One controller tag claimed by two pairs is a conflict; neither is planned.
    claims: Dict[str, List[Dict[str, Any]]] = {}
    for r in resolved:
        claims.setdefault(r["plc_tag"], []).append(r)
    conflicts: List[Dict[str, Any]] = []
    survivors: List[Dict[str, Any]] = []
    for r in resolved:
        group = claims[r["plc_tag"]]
        if len(group) == 1:
            survivors.append(r)
        elif r is group[0]:
            conflicts.append({"plc_tag": r["plc_tag"], "claims": [
                {"node_id": g["node_id"], "pid_tag": g["pid_tag"], "signal": g["signal"], "rule": g["rule"]}
                for g in group]})

    plan: List[Dict[str, Any]] = []
    matched: List[Dict[str, Any]] = []
    type_mismatch: List[Dict[str, Any]] = []
    has_exists = callable(getattr(source, "signal_property_exists", None))
    for r in survivors:
        signal, plc_tag = r["signal"], r["plc_tag"]
        dtype, want = types[plc_tag], _expected_type(signal)
        if dtype != want:
            type_mismatch.append({"node_id": r["node_id"], "pid_tag": r["pid_tag"], "signal": signal,
                                  "plc_tag": plc_tag, "data_type": dtype, "expected": want, "rule": r["rule"]})
            continue
        row = r["row"] or {}
        direction = SIGNAL_DIRECTION[signal]
        visual = None
        if lay is not None:
            visual = (getattr(lay, "nodes", None) or {}).get(r["node_id"], {}).get("visual")
        plan.append({"node_id": r["node_id"], "pid_tag": r["pid_tag"], "signal": signal, "plc_tag": plc_tag,
                     "data_type": dtype, "direction": direction, "access": ACCESS[direction], "visual": visual,
                     "property": source.signal_property(r["node"], signal),
                     "property_exists": bool(source.signal_property_exists(r["node"], signal)) if has_exists else False,
                     "eng_lo": row.get("eng_lo"), "eng_hi": row.get("eng_hi"), "units": row.get("units"),
                     "rule": r["rule"]})
        matched.append({"node_id": r["node_id"], "pid_tag": r["pid_tag"], "signal": signal, "plc_tag": plc_tag,
                        "rule": r["rule"]})

    referenced = {p["plc_tag"] for p in plan} | {t["plc_tag"] for t in type_mismatch} | set(claims)
    for a in ambiguous:
        referenced.update(c["plc_tag"] for c in a["candidates"])
    unmatched_plc: List[Dict[str, Any]] = []
    for name, dtype in types.items():
        if name in referenced:
            continue
        if name in superseded:
            s = superseded[name]
            unmatched_plc.append({"plc_tag": name, "data_type": dtype, "reason": "superseded_by_tagmap",
                                  "node_id": s["node_id"], "pid_tag": s["pid_tag"], "signal": s["signal"],
                                  "tagmap_plc_tag": s["by"]})
        else:
            unmatched_plc.append({"plc_tag": name, "data_type": dtype, "reason": "unused"})

    logic_only = [{"node_id": n["id"], "pid_tag": _pid_tag(n), "label": n.get("label"), "location": _location(n),
                   "role": _attrs(n).get("role")} for n in nodes if _is_logic_only(n)]

    result: Dict[str, Any] = {
        "plan": plan, "matched": matched, "ambiguous": ambiguous, "conflicts": conflicts,
        "type_mismatch": type_mismatch, "unmatched_pid": unmatched_pid, "unmatched_plc": unmatched_plc,
        "logic_only": logic_only, "tagmap_unused": tagmap_unused}
    result["summary"] = {k: len(v) for k, v in result.items()}
    result["summary"].update({"expected_required": expected_required, "expected_optional": expected_optional,
                              "optional_unmatched": optional_unmatched, "controller_tags": len(types)})
    return result


def bind_from_inputs(topology: Topology, lay: Any, source: Any, plc_tags: Any, tagmap: Any = None
                     ) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Parse the raw inputs (CSV text or lists of objects) and run :func:`bind_plan`.

    Returns ``(result, problems)``; any parse problem refuses the run (``result`` is ``None``).
    """
    tags, p1 = parse_plc_tags(plc_tags)
    rows, p2 = parse_tagmap(tagmap)
    if p1 or p2:
        return None, p1 + p2
    return bind_plan(topology, lay, source, tags, rows), []
