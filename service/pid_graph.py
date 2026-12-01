"""P&ID graph import, validation and process topology (standard library only).

The input is the JSON knowledge graph written by the pid-to-kg builder (schema major 1). Two entry points:

* :func:`load` validates a parsed document and returns ``(Graph | None, problems, warnings)``. *Problems* refuse the
  graph (the first element is then ``None``); *warnings* never do. Every problem is collected, none stops the scan.
* :func:`topology` reduces a loaded :class:`Graph` to what a layout needs: process items, pipe runs, attachments,
  logic-only instruments, a deterministic flow order and the control loops.

Topology conventions:

* Process items are ``Equipment``, ``Component``, ``Boundary``, ``OffPageConnector`` and in-line ``Instrument`` nodes
  (an instrument with a ``FLOWS_TO`` edge). Mounted equipment stays an item and is additionally listed as an attachment.
* A pipe run joins two consecutive items and collapses the ``PipeSegment`` chain between them. A run id is
  ``RUN:<id of the first edge>``. A run has ``from``/``to`` of ``None`` where a segment chain starts or ends open.
* An off-page connector pair (``attributes.linked_to``) forms one run with ``off_page`` true and no segments.
* Flow order is a Kahn sort over the runs: source boundaries first, ties by node id, a cycle broken at the smallest id.
"""
from __future__ import annotations

import heapq
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

SUPPORTED_SCHEMA_MAJOR = 1
REQUIRED_KEYS = ("generator", "generated_at", "plant", "nodes", "edges")
KNOWN_TOP_LEVEL_KEYS = frozenset(REQUIRED_KEYS) | {"schema_version", "stats", "issues"}
NODE_TYPES = frozenset({"Plant", "Sheet", "Equipment", "Component", "Instrument", "PipeSegment", "Boundary",
                        "OffPageConnector", "ControlLoop"})
EDGE_TYPES = frozenset({"FLOWS_TO", "MEMBER_OF", "MEASURES", "SIGNAL_TO", "FEEDS", "ACTUATES", "PART_OF", "TRIPS"})
LOW_CONFIDENCE = 0.5
QA_SEVERITIES = ("error", "warning")
PROCESS_TYPES = frozenset({"Equipment", "Component", "Boundary", "OffPageConnector"})
LOGIC_LOCATIONS = frozenset({"dcs", "plc", "scada", "sis", "computer", "main_panel", "behind_panel"})

_VERSION_RE = re.compile(r"^\s*(\d+)(?:\.\d+)*\s*$")
_INCH_MARK = r"(?:\"|”|″|in\b)"
_SIZE_FRACTION_RE = re.compile(r"^\s*(?:(\d+)\s*[- ]\s*)?(\d+)\s*/\s*(\d+)\s*" + _INCH_MARK, re.IGNORECASE)
_SIZE_DECIMAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*" + _INCH_MARK, re.IGNORECASE)


@dataclass
class Graph:
    """A validated graph: the document's own dicts, in file order, plus an id index."""

    plant: Dict[str, Any]
    nodes: List[Dict[str, Any]]
    edges: List[Dict[str, Any]]
    schema_version: str = "1.0"
    generator: str = ""
    generated_at: str = ""
    issues: List[Any] = field(default_factory=list)
    _index: Dict[str, Dict[str, Any]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._index = {n["id"]: n for n in self.nodes}

    def node(self, node_id: str) -> Optional[Dict[str, Any]]:
        """Return the node with this id, or ``None``."""
        return self._index.get(node_id)


@dataclass
class Topology:
    """Process topology of a :class:`Graph` (see the module docstring for the conventions)."""

    items: List[Dict[str, Any]] = field(default_factory=list)
    runs: List[Dict[str, Any]] = field(default_factory=list)
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    logic_only: List[Dict[str, Any]] = field(default_factory=list)
    unpaired_connectors: List[str] = field(default_factory=list)
    unattached: List[str] = field(default_factory=list)
    flow_order: List[str] = field(default_factory=list)
    loops: List[Dict[str, Any]] = field(default_factory=list)
    #: The graph this topology was reduced from (the layout reads bboxes and attributes from it); not compared or shown.
    graph: Optional[Graph] = field(default=None, repr=False, compare=False)


# ------------------------------------------------------------------ helpers


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _attrs(obj: Dict[str, Any]) -> Dict[str, Any]:
    a = obj.get("attributes")
    return a if isinstance(a, dict) else {}


def _str_list(v: Any) -> List[str]:
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def parse_size_in(line_number: Any) -> Optional[float]:
    """Nominal pipe size in inches from a line number: ``3"-PF-102`` -> 3.0, ``1-1/2"-X`` -> 1.5; else ``None``."""
    if not isinstance(line_number, str):
        return None
    m = _SIZE_FRACTION_RE.match(line_number)
    if m:
        den = int(m.group(3))
        if den == 0:
            return None
        return float(int(m.group(1) or 0)) + int(m.group(2)) / den
    m = _SIZE_DECIMAL_RE.match(line_number)
    return float(m.group(1)) if m else None


def _schema_problem(data: Dict[str, Any]) -> Optional[str]:
    if "schema_version" not in data:
        return None  # missing means 1.0
    v = data["schema_version"]
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return f"schema_version {v!r} is not a version string"
    m = _VERSION_RE.match(str(v))
    if not m:
        return f"schema_version {v!r} is not a version string"
    if int(m.group(1)) != SUPPORTED_SCHEMA_MAJOR:
        return f"schema_version {v!r}: only schema major {SUPPORTED_SCHEMA_MAJOR} is supported"
    return None


def _qa_text(issue: Dict[str, Any]) -> str:
    for key in ("message", "text", "detail", "description", "code"):
        if _is_str(issue.get(key)):
            return issue[key]
    return "(no message)"


# ------------------------------------------------------------------ load


def load(data: Any) -> Tuple[Optional[Graph], List[str], List[str]]:
    """Validate a parsed graph document.

    Returns ``(graph, problems, warnings)``. Any problem refuses the graph (``graph`` is ``None``); warnings are
    returned either way. Everything wrong is reported, not just the first finding. ``data`` is not modified.
    """
    problems: List[str] = []
    warnings: List[str] = []
    if not isinstance(data, dict):
        return None, ["graph must be a JSON object"], warnings

    for key in REQUIRED_KEYS:
        if key not in data:
            problems.append(f"missing required key: {key}")
    msg = _schema_problem(data)
    if msg:
        problems.append(msg)
    for key in ("generator", "generated_at"):
        if key in data and not _is_str(data[key]):
            problems.append(f"{key} must be a non-empty string")
    if "plant" in data and not isinstance(data["plant"], dict):
        problems.append("plant must be an object")
    for key in sorted(k for k in data if isinstance(k, str) and k not in KNOWN_TOP_LEVEL_KEYS):
        warnings.append(f"unknown top-level key: {key}")

    ids = _check_nodes(data.get("nodes"), "nodes" in data, problems, warnings)
    _check_edges(data.get("edges"), "edges" in data, ids, problems, warnings)
    issues = _qa_warnings(data.get("issues"), warnings)

    if problems:
        return None, problems, warnings
    graph = Graph(plant=data["plant"], nodes=data["nodes"], edges=data["edges"],
                  schema_version=str(data.get("schema_version", "1.0")), generator=data["generator"],
                  generated_at=data["generated_at"], issues=issues)
    return graph, problems, warnings


def _check_nodes(nodes: Any, present: bool, problems: List[str], warnings: List[str]) -> set:
    ids: set = set()
    if not present:
        return ids
    if not isinstance(nodes, list):
        problems.append("nodes must be a list")
        return ids
    for i, node in enumerate(nodes):
        where = f"nodes[{i}]"
        if not isinstance(node, dict):
            problems.append(f"{where}: node must be an object")
            continue
        nid, ntype = node.get("id"), node.get("type")
        if not _is_str(nid):
            problems.append(f"{where}: bad id {nid!r} (non-empty string required)")
        else:
            where = f"nodes[{i}] {nid}"
            if nid in ids:
                problems.append(f"{where}: duplicate node id {nid!r}")
            ids.add(nid)
        if not _is_str(ntype):
            problems.append(f"{where}: bad type {ntype!r} (non-empty string required)")
        elif ntype not in NODE_TYPES:
            warnings.append(f"{where}: unknown node type {ntype!r}")
        if not _is_str(node.get("label")):
            problems.append(f"{where}: bad label {node.get('label')!r} (non-empty string required)")
        conf = node.get("confidence")
        if isinstance(conf, (int, float)) and not isinstance(conf, bool) and conf < LOW_CONFIDENCE:
            warnings.append(f"{where}: low confidence {conf} (below {LOW_CONFIDENCE})")
    return ids


def _check_edges(edges: Any, present: bool, ids: set, problems: List[str], warnings: List[str]) -> None:
    if not present:
        return
    if not isinstance(edges, list):
        problems.append("edges must be a list")
        return
    for i, edge in enumerate(edges):
        where = f"edges[{i}]"
        if not isinstance(edge, dict):
            problems.append(f"{where}: edge must be an object")
            continue
        eid = edge.get("id")
        if not _is_str(eid):
            problems.append(f"{where}: bad id {eid!r} (non-empty string required)")
        else:
            where = f"edges[{i}] {eid}"
        etype = edge.get("type")
        if not _is_str(etype):
            problems.append(f"{where}: bad type {etype!r} (non-empty string required)")
        elif etype not in EDGE_TYPES:
            warnings.append(f"{where}: unknown edge type {etype!r}")
        for end in ("source", "target"):
            value = edge.get(end)
            if not _is_str(value):
                problems.append(f"{where}: bad {end} {value!r} (non-empty string required)")
            elif value not in ids:
                problems.append(f"{where}: dangling {end} {value!r} is not a node id")


def _qa_warnings(issues: Any, warnings: List[str]) -> List[Any]:
    if issues is None:
        return []
    if not isinstance(issues, list):
        warnings.append("graph QA: issues is not a list; ignored")
        return []
    for issue in issues:
        if isinstance(issue, dict) and issue.get("severity") in QA_SEVERITIES:
            warnings.append(f"graph QA: {issue['severity']}: {_qa_text(issue)}")
    return issues


# ------------------------------------------------------------------ topology


def _item(node: Dict[str, Any]) -> Dict[str, Any]:
    a = _attrs(node)
    return {"id": node["id"], "type": node["type"], "kind": node.get("kind"), "label": node["label"],
            "tag": node.get("tag"), "name": node.get("name"), "direction": a.get("direction"),
            "sheets": _str_list(node.get("sheets"))}


def _location(node: Dict[str, Any]) -> str:
    loc = _attrs(node).get("location")
    return re.sub(r"[\s-]+", "_", loc.strip().lower()) if isinstance(loc, str) else ""


def topology(graph: Graph) -> Topology:
    """Reduce a loaded graph to process items, runs, attachments, logic-only instruments, flow order and loops."""
    nodes = {n["id"]: n for n in graph.nodes}
    flows = [e for e in graph.edges if e["type"] == "FLOWS_TO"]
    inline = {e[end] for e in flows for end in ("source", "target") if nodes[e[end]]["type"] == "Instrument"}

    item_ids = sorted(n["id"] for n in graph.nodes
                      if n["type"] in PROCESS_TYPES or (n["type"] == "Instrument" and n["id"] in inline))
    item_set = set(item_ids)
    segments = {n["id"] for n in graph.nodes if n["type"] == "PipeSegment"}

    pairs, unpaired = _connector_pairs(graph, nodes)
    paired_edges = {frozenset(p) for p in pairs}

    out: Dict[str, List[Dict[str, Any]]] = {}
    has_in = set()
    for e in flows:
        out.setdefault(e["source"], []).append(e)
        has_in.add(e["target"])

    runs: List[Dict[str, Any]] = []
    used_ids: set = set()

    def emit(start: Optional[str], end: Optional[str], first_edge: Optional[Dict[str, Any]], chain: List[str],
             edges: List[Dict[str, Any]]) -> None:
        line = next((ln for ln in (_line_number(nodes[s]) for s in chain) if ln), None)
        if line is None:
            line = next((_attrs(e).get("line_number") for e in edges if _is_str(_attrs(e).get("line_number"))), None)
        base = "RUN:" + (first_edge["id"] if first_edge else chain[0])
        rid, n = base, 1
        while rid in used_ids:
            n += 1
            rid = f"{base}#{n}"
        used_ids.add(rid)
        runs.append({"id": rid, "from": start, "to": end, "segments": list(chain), "line_number": line,
                     "size_in": parse_size_in(line)})

    def walk(start: Optional[str], seg: str, chain: List[str], edges: List[Dict[str, Any]],
             first: Optional[Dict[str, Any]]) -> None:
        chain = chain + [seg]
        nexts = [e for e in out.get(seg, ()) if e["target"] in item_set or e["target"] in segments]
        if not nexts:
            emit(start, None, first, chain, edges)
            return
        for e in nexts:
            if e["target"] in item_set:
                emit(start, e["target"], first, chain, edges + [e])
            elif e["target"] not in chain:
                walk(start, e["target"], chain, edges + [e], first)

    for src in item_ids:
        for e in out.get(src, ()):
            tgt = e["target"]
            if tgt in item_set:
                if frozenset((src, tgt)) in paired_edges:
                    continue  # represented by the off-page run
                emit(src, tgt, e, [], [e])
            elif tgt in segments:
                walk(src, tgt, [], [e], e)
    for seg in sorted(segments - has_in):
        walk(None, seg, [], [], None)
    for a, b in pairs:
        line = next((_attrs(nodes[x]).get("line_number") for x in (a, b)
                     if _is_str(_attrs(nodes[x]).get("line_number"))), None)
        rid = f"OFFPAGE:{a}>{b}"
        runs.append({"id": rid, "from": a, "to": b, "segments": [], "line_number": line,
                     "size_in": parse_size_in(line), "off_page": True})

    run_of_segment: Dict[str, str] = {}
    for r in runs:
        for s in r["segments"]:
            run_of_segment.setdefault(s, r["id"])

    attachments, logic_only, unattached = _attachments(graph, nodes, inline, item_set, run_of_segment)
    order = _flow_order(item_ids, nodes, runs)
    by_id = {i: _item(nodes[i]) for i in item_ids}
    loops = [_loop(n) for n in graph.nodes if n["type"] == "ControlLoop"]
    return Topology(items=[by_id[i] for i in order], runs=runs, attachments=attachments, logic_only=logic_only,
                    unpaired_connectors=unpaired, unattached=unattached, flow_order=order, loops=loops,
                    graph=graph)


def _line_number(node: Dict[str, Any]) -> Optional[str]:
    for v in (_attrs(node).get("line_number"), node.get("tag")):
        if _is_str(v):
            return v
    return None


def _connector_pairs(graph: Graph, nodes: Dict[str, Dict[str, Any]]) -> Tuple[List[Tuple[str, str]], List[str]]:
    connectors = sorted(n["id"] for n in graph.nodes if n["type"] == "OffPageConnector")
    pairs: List[Tuple[str, str]] = []
    seen: set = set()
    paired: set = set()
    for a in connectors:
        b = _attrs(nodes[a]).get("linked_to")
        if not isinstance(b, str) or b == a or b not in nodes or nodes[b]["type"] != "OffPageConnector":
            continue
        key = frozenset((a, b))
        paired.update(key)
        if key in seen:
            continue
        seen.add(key)
        if _attrs(nodes[a]).get("direction") == "in" and _attrs(nodes[b]).get("direction") == "out":
            a, b = b, a
        pairs.append((a, b))
    return pairs, [c for c in connectors if c not in paired]


def _attachments(graph: Graph, nodes: Dict[str, Dict[str, Any]], inline: set, item_set: set,
                 run_of_segment: Dict[str, str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    attachments: List[Dict[str, Any]] = []
    logic_only: List[Dict[str, Any]] = []
    unattached: List[str] = []
    measures: Dict[str, List[str]] = {}
    for e in graph.edges:
        if e["type"] == "MEASURES":
            measures.setdefault(e["source"], []).append(e["target"])

    for n in sorted((n for n in graph.nodes if n["type"] == "Instrument" and n["id"] not in inline),
                    key=lambda n: n["id"]):
        loc = _location(n)
        if loc in LOGIC_LOCATIONS:
            logic_only.append({"id": n["id"], "tag": n.get("tag"), "label": n["label"], "location": loc,
                               "role": _attrs(n).get("role")})
            continue
        found = False
        for target in measures.get(n["id"], ()):
            if target in item_set:
                attachments.append({"id": n["id"], "kind": "instrument", "target": target, "target_kind": "item"})
                found = True
            elif target in run_of_segment:
                attachments.append({"id": n["id"], "kind": "instrument", "target": run_of_segment[target],
                                    "target_kind": "run"})
                found = True
        if not found:
            unattached.append(n["id"])

    host_of: Dict[str, List[str]] = {}
    for e in graph.edges:
        if e["type"] == "PART_OF" and nodes[e["source"]]["type"] == "Equipment":
            host_of.setdefault(e["source"], []).append(e["target"])
    tags = {n["tag"]: n["id"] for n in graph.nodes if _is_str(n.get("tag"))}
    for n in graph.nodes:
        part_of = _attrs(n).get("part_of")
        if n["type"] == "Equipment" and isinstance(part_of, str):
            host_of.setdefault(n["id"], []).append(part_of if part_of in nodes else tags.get(part_of, part_of))
    for eid in sorted(host_of):
        done: set = set()
        for host in host_of[eid]:
            if host in item_set and host != eid and host not in done:
                done.add(host)
                attachments.append({"id": eid, "kind": "mounted", "target": host, "target_kind": "item"})
    return attachments, logic_only, unattached


def _flow_order(item_ids: Iterable[str], nodes: Dict[str, Dict[str, Any]], runs: List[Dict[str, Any]]) -> List[str]:
    ids = list(item_ids)
    preds: Dict[str, set] = {i: set() for i in ids}
    succs: Dict[str, set] = {i: set() for i in ids}
    for r in runs:
        a, b = r["from"], r["to"]
        if a in preds and b in preds and a != b:
            preds[b].add(a)
            succs[a].add(b)

    def rank(i: str) -> Tuple[int, str]:
        source = nodes[i]["type"] == "Boundary" and _attrs(nodes[i]).get("direction") == "source"
        return (0 if source else 1, i)

    # A source boundary is always ready: it starts the flow even if a stray edge points at it.
    waiting = {i: len(preds[i]) for i in ids}
    for i in ids:
        if rank(i)[0] == 0:
            waiting[i] = 0
    ready = [rank(i) for i in ids if waiting[i] == 0]
    heapq.heapify(ready)
    done: set = set()
    order: List[str] = []
    while len(order) < len(ids):
        if not ready:  # cycle: break it at the smallest remaining id
            cur = min(i for i in ids if i not in done)
        else:
            cur = heapq.heappop(ready)[1]
            if cur in done:
                continue
        done.add(cur)
        order.append(cur)
        for nxt in succs[cur]:
            if nxt in done:
                continue
            waiting[nxt] -= 1
            if waiting[nxt] <= 0:
                heapq.heappush(ready, rank(nxt))
    return order


def _loop(node: Dict[str, Any]) -> Dict[str, Any]:
    a = _attrs(node)
    return {"id": node["id"], "label": node["label"], "loop_type": a.get("loop_type"), "variable": a.get("variable"),
            "sensors": _str_list(a.get("sensors")), "controllers": _str_list(a.get("controllers")),
            "final_elements": _str_list(a.get("final_elements"))}
