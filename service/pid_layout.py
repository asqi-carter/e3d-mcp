"""Layout and parts list for ``e3d_pid`` (PRD 0018 task 3, standard library only).

:func:`layout` places the process items of a :class:`service.pid_graph.Topology` in metres (x east, y up, z north, the
``e3d_build`` convention), routes every pipe run and returns a :class:`Layout`. :func:`parts_list` turns a layout into
one ``e3d_build`` parts list. Everything is deterministic: no set iteration, no time, no randomness.

Sheets sit left to right in sheet order (``plant.sheets``, then ``Sheet`` nodes, then sheets the nodes name), each
``sheet_width_m`` wide and ``sheet_width_m * sheet_aspect`` deep, ``sheet_gap_m`` apart. A node is placed by the first
of these that applies (the choice is recorded per node in ``placement``):

* ``bbox``: the centre of its provenance bbox on the first sheet (in sheet order) that has one,
  ``x = sheet_x0 + cx * width``, ``z = (1 - cy) * depth`` (the page top is north);
* ``parent``: mounted equipment on the top of its parent;
* ``measures``: an instrument beside what it measures (the node, or the middle of the run it is on);
* ``flow``: the midpoint of the nearest placed upstream and downstream items along the runs (one side only: a step
  east of the upstream item or west of the downstream one);
* ``row``: a row along the south edge of its sheet, in flow order.

Nodes laid out are the process items, the instruments attached to something and the instruments attached to nothing.
Logic-only instruments, loops, pipe segments, the plant and the sheets get no node; logic-only instruments are listed.

Overlaps: nodes are visited in flow order (a node placed by ``parent`` or ``measures`` follows what it hangs on, so
those come after the nodes they depend on). A node whose plan footprint overlaps an earlier one moves east by the
overlap plus :data:`NUDGE_CLEARANCE_M`, repeated until clear; every move is one entry of ``nudged``
(``{node_id, visual, from, to, against}``, ``from`` and ``to`` are ``[x, z]``). A node mounted on its parent never
overlaps it.

Names: every node gets ``safe(tag or id)``; a clash (with another node's name or one of its part names) gets ``_2``,
``_3`` ... in flow order and is listed in ``renamed`` (``{node_id, from, to}``).

Pipes: each run with both ends goes from the ``out`` port of its source to the ``in`` port of its target: a riser to
the pipe elevation, a leg along x, a leg along z, a drop; axis-aligned cylinders with a sphere at each corner, zero
length legs skipped; an off-page run at twice the elevation. Runs are numbered ``k`` in flow order (routed ones only)
and the parts of run ``k`` are ``pipe_<k>_<j>`` with ``j`` counting the parts of the run (leg, corner, leg, ...) from 0.
The radius is half of ``size_in`` inches, else :data:`DEFAULT_PIPE_RADIUS_M`. Open-ended runs are listed in
``unrouted``.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from service import guard, parts as parts_mod
from service.errors import E3DError
from service.pid_graph import Graph, Topology
from service.pid_parts import materials_of, size_source_of

PLACEMENTS: Tuple[str, ...] = ("bbox", "parent", "measures", "flow", "row")
DEFAULT_GROUP_PREFIX = "PID_"
PIPE_MATERIAL = "pid_pipe"
PIPE_OFFPAGE_MATERIAL = "pid_pipe_offpage"
PIPE_PALETTE: Dict[str, Dict[str, Any]] = {
    PIPE_MATERIAL: {"color": [90, 100, 110], "reflectivity": 0.3},
    PIPE_OFFPAGE_MATERIAL: {"color": [200, 90, 160], "reflectivity": 0.3},
}
#: Pipe radius (metres) when the run has no size.
DEFAULT_PIPE_RADIUS_M = 0.04
INCH_M = 0.0254
#: Extra distance (metres) added to the overlap when a node is nudged east.
NUDGE_CLEARANCE_M = 0.25
#: Row fallback: distance of the row from the south edge, start margin and gap between nodes (metres).
ROW_Z_M = 1.0
ROW_MARGIN_M = 1.0
ROW_GAP_M = 1.0
#: Flow fallback with one placed neighbour: gap between the footprints (metres).
FLOW_GAP_M = 1.0
#: Measures fallback: gap between an instrument and what it measures, towards the north (metres).
MEASURES_GAP_M = 1.0
OFF_PAGE_FACTOR = 2.0

_EPS = 1e-9
_PIPE_NAME_RE = re.compile(r"^pipe_\d+_\d+$")
_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_\-]")
_GROUP_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_]+")


@dataclass
class Layout:
    """The result of :func:`layout`; see the module docstring. ``nodes`` is in flow order."""

    plant_id: str = ""
    sheets: List[Dict[str, Any]] = field(default_factory=list)
    nodes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    unmapped: List[Dict[str, Any]] = field(default_factory=list)
    logic_only: List[Dict[str, Any]] = field(default_factory=list)
    nudged: List[Dict[str, Any]] = field(default_factory=list)
    renamed: List[Dict[str, Any]] = field(default_factory=list)
    bounds: Dict[str, List[float]] = field(default_factory=dict)
    pipes: List[Dict[str, Any]] = field(default_factory=list)
    unrouted: List[str] = field(default_factory=list)
    parts: List[Dict[str, Any]] = field(default_factory=list)
    pipe_parts: List[Dict[str, Any]] = field(default_factory=list)
    materials: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Return the layout as plain data (the parts are in :func:`parts_list`)."""
        return copy.deepcopy({
            "plant_id": self.plant_id, "sheets": self.sheets, "nodes": self.nodes, "unmapped": self.unmapped,
            "logic_only": self.logic_only, "nudged": self.nudged, "renamed": self.renamed, "bounds": self.bounds,
            "pipes": self.pipes, "unrouted": self.unrouted})


# ------------------------------------------------------------------ small helpers


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _r(v: float) -> float:
    out = round(float(v), 6)
    return 0.0 if out == 0 else out  # no -0.0 in the output


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check_param(name: str, value: Any, positive: bool) -> float:
    if not _finite(value) or (value <= 0 if positive else value < 0):
        raise _invalid(f"{name} must be a finite number {'greater than' if positive else 'of at least'} 0, got {value!r}.")
    return float(value)


def safe(text: Any) -> str:
    """Return a visual name from ``text``: each character outside ``[A-Za-z0-9_-]`` becomes ``_`` and leading
    non-alphanumerics are stripped (``node`` when nothing is left)."""
    out = _UNSAFE_RE.sub("_", text if isinstance(text, str) else str(text))
    out = re.sub(r"^[^A-Za-z0-9]+", "", out)
    return out or "node"


def default_group(lay: Layout) -> str:
    """Return ``PID_`` plus the plant id made safe for a group name (letters, digits, ``_``; no ``__``)."""
    body = _GROUP_UNSAFE_RE.sub("_", lay.plant_id if isinstance(lay.plant_id, str) else "")
    body = re.sub(r"_+", "_", body).strip("_")
    return DEFAULT_GROUP_PREFIX + (body or "plant")


def _sheet_order(graph: Graph) -> List[str]:
    order: List[str] = []

    def add(sid: Any) -> None:
        if _is_str(sid) and sid not in order:
            order.append(sid)

    plant_sheets = graph.plant.get("sheets") if isinstance(graph.plant, Mapping) else None
    for sid in plant_sheets if isinstance(plant_sheets, list) else ():
        add(sid)
    for n in graph.nodes:
        if n.get("type") == "Sheet":
            add(n["id"])
    for n in graph.nodes:
        for sid in n.get("sheets") if isinstance(n.get("sheets"), list) else ():
            add(sid)
        for p in n.get("provenance") if isinstance(n.get("provenance"), list) else ():
            if isinstance(p, Mapping):
                add(p.get("sheet"))
    return order


def _bbox_centre(bbox: Any) -> Optional[Tuple[float, float]]:
    if isinstance(bbox, (list, tuple)) and len(bbox) == 4 and all(_finite(v) for v in bbox):
        return ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
    return None


def _vec(v: Any) -> Tuple[float, float, float]:
    ok = isinstance(v, (list, tuple)) and len(v) == 3 and all(_finite(x) for x in v)
    if not ok:
        raise _invalid(f"a parts source returned {v!r} where three finite numbers (w, d, h or dx, dy, dz) were expected.")
    return (float(v[0]), float(v[1]), float(v[2]))


# ------------------------------------------------------------------ layout


def layout(topology: Topology, source: Any, sheet_width_m: float = 40.0, sheet_aspect: float = 0.7,
           sheet_gap_m: float = 10.0, pipe_elevation_m: float = 1.0) -> Layout:
    """Lay out ``topology`` in metres with the parts ``source`` and route its pipe runs (see the module docstring).

    ``topology`` must come from :func:`service.pid_graph.topology` (it carries the graph); a bad parameter or a
    topology without a graph is ``invalid_value``.
    """
    width = _check_param("sheet_width_m", sheet_width_m, True)
    aspect = _check_param("sheet_aspect", sheet_aspect, True)
    gap = _check_param("sheet_gap_m", sheet_gap_m, False)
    elevation = _check_param("pipe_elevation_m", pipe_elevation_m, True)
    graph = topology.graph
    if graph is None:
        raise _invalid("the topology carries no graph; build it with pid_graph.topology(graph).")
    depth = width * aspect

    sheet_ids = _sheet_order(graph) or [""]
    sheets = [{"id": sid, "x0": _r(i * (width + gap)), "width": _r(width), "depth": _r(depth)}
              for i, sid in enumerate(sheet_ids)]
    sheet_x0 = {sid: i * (width + gap) for i, sid in enumerate(sheet_ids)}

    # -- the nodes to lay out, in flow order
    inline_ids = {i["id"] for i in topology.items if i.get("type") == "Instrument"}
    attached: Dict[str, List[Dict[str, Any]]] = {}
    for a in topology.attachments:
        attached.setdefault(a["id"], []).append(a)
    extra = sorted({a["id"] for a in topology.attachments if a["kind"] == "instrument"} | set(topology.unattached))
    order: List[str] = []
    for nid in list(topology.flow_order) + extra:
        if nid not in order and graph.node(nid) is not None:
            order.append(nid)
    index = {nid: i for i, nid in enumerate(order)}
    views: Dict[str, Dict[str, Any]] = {}
    for nid in order:
        view = dict(graph.node(nid))  # type: ignore[arg-type]
        if nid in inline_ids:
            view["inline"] = True
        views[nid] = view
    fp: Dict[str, Tuple[float, float, float]] = {nid: _vec(source.footprint(views[nid])) for nid in order}
    runs_by_id = {r["id"]: r for r in topology.runs}

    pos: Dict[str, List[float]] = {}
    how: Dict[str, str] = {}
    anchor: Dict[str, Tuple[str, str, str]] = {}  # node -> (placement, target, target_kind)
    seq: Dict[str, int] = {}

    def place(nid: str, at: Sequence[float], placement: str, anc: Optional[Tuple[str, str, str]] = None) -> None:
        pos[nid] = [float(at[0]), float(at[1]), float(at[2])]
        how[nid] = placement
        seq[nid] = len(seq)
        if anc is not None:
            anchor[nid] = anc

    # -- 1. bbox
    for nid in order:
        found = _bbox_position(views[nid], sheet_ids, sheet_x0, width, depth)
        if found is not None:
            place(nid, found, "bbox")

    def dependent_at(nid: str, anc: Tuple[str, str, str]) -> Optional[List[float]]:
        kind, target, target_kind = anc
        if kind == "parent":
            if target not in pos:
                return None
            return [pos[target][0], pos[target][1] + fp[target][2], pos[target][2]]
        if target_kind == "run":
            run = runs_by_id.get(target)
            ends = [pos[e] for e in ((run or {}).get("from"), (run or {}).get("to")) if e in pos]
            if not ends:
                return None
            cx = sum(p[0] for p in ends) / len(ends)
            cz = sum(p[2] for p in ends) / len(ends)
            return [cx, 0.0, cz + fp[nid][1] / 2 + MEASURES_GAP_M]
        if target not in pos:
            return None
        return [pos[target][0], 0.0, pos[target][2] + (fp[target][1] + fp[nid][1]) / 2 + MEASURES_GAP_M]

    def anchors_of(nid: str) -> List[Tuple[str, str, str]]:
        out = []
        for a in attached.get(nid, ()):
            out.append(("parent", a["target"], "item") if a["kind"] == "mounted"
                       else ("measures", a["target"], a["target_kind"]))
        return out

    # -- 2. parent and measures (repeated: an anchor may itself have just been placed)
    def resolve_dependents() -> None:
        changed = True
        while changed:
            changed = False
            for nid in order:
                if nid in pos:
                    continue
                for anc in anchors_of(nid):
                    at = dependent_at(nid, anc)
                    if at is not None:
                        place(nid, at, anc[0], anc)
                        changed = True
                        break

    resolve_dependents()

    # -- 3. flow, then row
    preds: Dict[str, List[str]] = {nid: [] for nid in order}
    succs: Dict[str, List[str]] = {nid: [] for nid in order}
    for r in topology.runs:
        a, b = r.get("from"), r.get("to")
        if a in preds and b in preds and a != b:
            succs[a].append(b)
            preds[b].append(a)
    row_next: Dict[str, float] = {}

    def waiting_for_anchor(nid: str) -> bool:
        for kind, target, target_kind in anchors_of(nid):
            run = runs_by_id.get(target) if target_kind == "run" else None
            ends = [e for e in ((run or {}).get("from"), (run or {}).get("to")) if e in index] if run else [target]
            if any(e in index and e not in pos for e in ends):
                return True
        return False

    def nearest(nid: str, graph_map: Dict[str, List[str]]) -> Optional[str]:
        seen = {nid}
        level = [nid]
        while level:
            nxt: List[str] = []
            for cur in level:
                for n in graph_map[cur]:
                    if n not in seen:
                        seen.add(n)
                        nxt.append(n)
            nxt.sort(key=index.__getitem__)
            hit = [n for n in nxt if n in pos]
            if hit:
                return hit[0]
            level = nxt
        return None

    while True:
        todo = [nid for nid in order if nid not in pos]
        if not todo:
            break
        nid = next((n for n in todo if not waiting_for_anchor(n)), todo[0])
        up, down = nearest(nid, preds), nearest(nid, succs)
        w = fp[nid][0]
        if up is not None and down is not None:
            place(nid, [(pos[up][0] + pos[down][0]) / 2, 0.0, (pos[up][2] + pos[down][2]) / 2], "flow")
        elif up is not None:
            place(nid, [pos[up][0] + (fp[up][0] + w) / 2 + FLOW_GAP_M, 0.0, pos[up][2]], "flow")
        elif down is not None:
            place(nid, [pos[down][0] - (fp[down][0] + w) / 2 - FLOW_GAP_M, 0.0, pos[down][2]], "flow")
        else:
            sid = _home_sheet(views[nid], sheet_ids)
            x = row_next.get(sid, sheet_x0[sid] + ROW_MARGIN_M)
            place(nid, [x + w / 2, 0.0, ROW_Z_M], "row")
            row_next[sid] = x + w + ROW_GAP_M
        resolve_dependents()

    # -- names (flow order)
    visual, renamed = _name_nodes(order, views, source)

    # -- 4. overlaps
    independent = [n for n in order if how[n] not in ("parent", "measures")]
    dependents = sorted((n for n in order if how[n] in ("parent", "measures")), key=seq.__getitem__)
    nudged: List[Dict[str, Any]] = []
    done: List[str] = []
    for nid in independent + dependents:
        if nid in anchor:
            at = dependent_at(nid, anchor[nid])
            if at is not None:
                pos[nid] = at
        while True:
            hit = _first_overlap(nid, done, pos, fp, how, anchor)
            if hit is None:
                break
            before = pos[nid][0]
            move = (pos[hit][0] + fp[hit][0] / 2) - (pos[nid][0] - fp[nid][0] / 2) + NUDGE_CLEARANCE_M
            pos[nid][0] += move
            nudged.append({"node_id": nid, "visual": visual[nid], "from": [_r(before), _r(pos[nid][2])],
                           "to": [_r(pos[nid][0]), _r(pos[nid][2])], "against": hit})
        done.append(nid)

    at_of = {nid: (_r(pos[nid][0]), _r(pos[nid][1]), _r(pos[nid][2])) for nid in order}

    # -- node table and kit parts
    nodes: Dict[str, Dict[str, Any]] = {}
    parts: List[Dict[str, Any]] = []
    unmapped: List[Dict[str, Any]] = []
    placeholder = getattr(source, "is_placeholder", None)
    for nid in order:
        view = views[nid]
        family = source.classify(view)
        nodes[nid] = {"visual": visual[nid], "family": family, "placement": how[nid], "at": list(at_of[nid]),
                      "footprint": [_r(v) for v in fp[nid]], "size_source": size_source_of(source, view)}
        parts.extend(source.parts(view, visual[nid], at_of[nid]))
        if (placeholder(view) if callable(placeholder) else family == "placeholder"):
            unmapped.append({"node_id": nid, "type": view.get("type"), "kind": view.get("kind"),
                             "visual": visual[nid]})

    materials = dict(materials_of(source))
    materials.update(copy.deepcopy(PIPE_PALETTE))
    pipes, pipe_parts, unrouted = _route_runs(topology, order, views, source, at_of, elevation)

    plant = graph.plant if isinstance(graph.plant, Mapping) else {}
    plant_id = plant.get("id") if _is_str(plant.get("id")) else plant.get("name")
    return Layout(plant_id=plant_id if _is_str(plant_id) else "", sheets=sheets, nodes=nodes, unmapped=unmapped,
                  logic_only=copy.deepcopy(list(topology.logic_only)), nudged=nudged, renamed=renamed,
                  bounds=_bounds(nodes, pipes), pipes=pipes, unrouted=unrouted, parts=parts, pipe_parts=pipe_parts,
                  materials=materials)


def _bbox_position(node: Mapping[str, Any], sheet_ids: Sequence[str], sheet_x0: Mapping[str, float], width: float,
                   depth: float) -> Optional[List[float]]:
    prov = [p for p in (node.get("provenance") or []) if isinstance(p, Mapping)]
    for sid in sheet_ids:
        for p in prov:
            centre = _bbox_centre(p.get("bbox")) if p.get("sheet") == sid else None
            if centre is not None:
                return [sheet_x0[sid] + centre[0] * width, 0.0, (1.0 - centre[1]) * depth]
    return None


def _home_sheet(node: Mapping[str, Any], sheet_ids: Sequence[str]) -> str:
    named = [s for s in (node.get("sheets") or []) if isinstance(s, str)]
    named += [p.get("sheet") for p in (node.get("provenance") or []) if isinstance(p, Mapping)]
    for sid in sheet_ids:
        if sid in named:
            return sid
    return sheet_ids[0]


def _name_nodes(order: Sequence[str], views: Mapping[str, Mapping[str, Any]],
                source: Any) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    base = {nid: safe(views[nid].get("tag") if _is_str(views[nid].get("tag")) else nid) for nid in order}
    reserved = set(base.values())
    used: set = set()
    used_parts: set = set()
    names: Dict[str, str] = {}
    renamed: List[Dict[str, Any]] = []

    def part_names(nid: str, cand: str) -> List[str]:
        return [p["name"] for p in source.parts(views[nid], cand, (0.0, 0.0, 0.0))]

    def free(nid: str, cand: str) -> bool:
        pn = part_names(nid, cand)
        return cand not in used and not any(n in used_parts or _PIPE_NAME_RE.match(n) for n in pn + [cand])

    for nid in order:
        cand, k = base[nid], 1
        while not free(nid, cand) or (cand != base[nid] and cand in reserved):
            k += 1
            cand = f"{base[nid]}_{k}"
        used.add(cand)
        used_parts.update(part_names(nid, cand))
        names[nid] = cand
        if cand != base[nid]:
            renamed.append({"node_id": nid, "from": base[nid], "to": cand})
    return names, renamed


def _first_overlap(nid: str, done: Sequence[str], pos: Mapping[str, List[float]],
                   fp: Mapping[str, Tuple[float, float, float]], how: Mapping[str, str],
                   anchor: Mapping[str, Tuple[str, str, str]]) -> Optional[str]:
    w, d = fp[nid][0], fp[nid][1]
    if w <= 0 or d <= 0:
        return None
    for other in done:
        ow, od = fp[other][0], fp[other][1]
        if ow <= 0 or od <= 0:
            continue
        if (how[nid] == "parent" and anchor[nid][1] == other) or (how[other] == "parent" and anchor[other][1] == nid):
            continue  # stacked on its parent
        if (w + ow) / 2 - abs(pos[nid][0] - pos[other][0]) > _EPS and (d + od) / 2 - abs(pos[nid][2] - pos[other][2]) > _EPS:
            return other
    return None


# ------------------------------------------------------------------ pipes


def _pipe_radius(size_in: Any) -> float:
    if _finite(size_in) and size_in > 0:
        return _r(size_in * INCH_M / 2.0)
    return DEFAULT_PIPE_RADIUS_M


def _route_runs(topology: Topology, order: Sequence[str], views: Mapping[str, Mapping[str, Any]], source: Any,
                at_of: Mapping[str, Tuple[float, float, float]],
                elevation: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    index = {nid: i for i, nid in enumerate(order)}
    big = len(order)
    routable = [r for r in topology.runs if r.get("from") in index and r.get("to") in index]
    unrouted = [r["id"] for r in topology.runs if r not in routable]
    routable.sort(key=lambda r: (index[r["from"]], index[r["to"]], r["id"]))
    pipes: List[Dict[str, Any]] = []
    pipe_parts: List[Dict[str, Any]] = []
    for k, run in enumerate(routable):
        src, dst = run["from"], run["to"]
        out_p, in_p = _vec(source.port(views[src], "out")), _vec(source.port(views[dst], "in"))
        p0 = tuple(_r(at_of[src][i] + out_p[i]) for i in range(3))
        p1 = tuple(_r(at_of[dst][i] + in_p[i]) for i in range(3))
        off_page = bool(run.get("off_page"))
        height = _r(elevation * (OFF_PAGE_FACTOR if off_page else 1.0))
        corners = [p0, (p0[0], height, p0[2]), (p1[0], height, p0[2]), (p1[0], height, p1[2]), p1]
        radius = _pipe_radius(run.get("size_in"))
        material = PIPE_OFFPAGE_MATERIAL if off_page else PIPE_MATERIAL
        legs = [(a, b) for a, b in zip(corners, corners[1:]) if a != b]
        route_legs: List[Dict[str, Any]] = []
        names: List[str] = []
        for i, (a, b) in enumerate(legs):
            axis = "xyz"[[c for c in range(3) if a[c] != b[c]][0]]
            route_legs.append({"axis": axis, "start": list(a), "end": list(b)})
            pipe_parts.append({"kind": "cylinder", "name": f"pipe_{k}_{len(names)}",
                               "at": [_r((a[c] + b[c]) / 2) for c in range(3)], "radius": radius,
                               "length": _r(sum(abs(b[c] - a[c]) for c in range(3))), "axis": axis,
                               "material": material})
            names.append(pipe_parts[-1]["name"])
            if i < len(legs) - 1:
                pipe_parts.append({"kind": "sphere", "name": f"pipe_{k}_{len(names)}", "at": list(b), "radius": radius,
                                   "material": material})
                names.append(pipe_parts[-1]["name"])
        pipes.append({"run_id": run["id"], "name": f"pipe_{k}", "from": src, "to": dst, "off_page": off_page,
                      "size_in": run.get("size_in"), "radius": radius, "legs": route_legs, "parts": names})
    return pipes, pipe_parts, unrouted


def _bounds(nodes: Mapping[str, Mapping[str, Any]], pipes: Sequence[Mapping[str, Any]]) -> Dict[str, List[float]]:
    lo = [math.inf] * 3
    hi = [-math.inf] * 3

    def grow(point: Sequence[float], half: Sequence[float], up: float = 0.0) -> None:
        for c in range(3):
            lo[c] = min(lo[c], point[c] - half[c])
            hi[c] = max(hi[c], point[c] + half[c] + (up if c == 1 else 0.0))

    for v in nodes.values():
        w, d, h = v["footprint"]
        grow(v["at"], (w / 2, 0.0, d / 2), h)
    for route in pipes:
        r = route["radius"]
        for leg in route["legs"]:
            grow(leg["start"], (r, r, r))
            grow(leg["end"], (r, r, r))
    if not math.isfinite(lo[0]):
        return {"min": [0.0, 0.0, 0.0], "max": [0.0, 0.0, 0.0]}
    return {"min": [_r(v) for v in lo], "max": [_r(v) for v in hi]}


# ------------------------------------------------------------------ parts list


def parts_list(lay: Layout, group: Optional[str] = None) -> Dict[str, Any]:
    """Return one ``e3d_build`` parts list ``{group, origin, materials, parts}`` for ``lay``.

    ``group`` defaults to :func:`default_group`. An invalid group, or a list larger than ``e3d_build`` accepts
    (``parts.MAX_PARTS``), is ``invalid_value`` listing the problem: nothing is truncated.
    """
    name = default_group(lay) if group is None else group
    problems: List[str] = []
    if not isinstance(name, str) or not parts_mod._GROUP_RE.match(name):
        problems.append(f"group {name!r} must be letters, digits and '_' starting with a letter.")
    elif parts_mod.GROUP_PREFIX_SEP in name or name.startswith(parts_mod.TEMPLATE_PREFIX):
        problems.append(f"group {name!r} must not contain '{parts_mod.GROUP_PREFIX_SEP}' or start with "
                        f"{parts_mod.TEMPLATE_PREFIX}.")
    total = len(lay.parts) + len(lay.pipe_parts)
    if total > parts_mod.MAX_PARTS:
        problems.append(f"parts holds {total} items; at most {parts_mod.MAX_PARTS} per list (the plan has "
                        f"{len(lay.parts)} node parts and {len(lay.pipe_parts)} pipe parts).")
    if problems:
        raise parts_mod.refusal(problems)
    return {"group": name, "origin": [0, 0, 0], "materials": copy.deepcopy(lay.materials),
            "parts": copy.deepcopy(lay.parts) + copy.deepcopy(lay.pipe_parts)}
