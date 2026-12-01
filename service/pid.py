"""``e3d_pid``: build a P&ID knowledge graph into the open model (PRD 0018 task 5).

The pipeline is :mod:`service.pid_graph` (import, validation, topology), :mod:`service.pid_layout` (placement, pipe
routing and the ``e3d_build`` parts list), :mod:`service.pid_parts` (the swappable parts source) and
:mod:`service.pid_tags` (tag map and unmatched report). This module only wires them to the tool surface.

Actions: ``check``, ``plan``, ``verify`` and ``tagmap`` write nothing to the model; ``push`` goes through
:func:`service.build.push` (its replace rule and census verdict are unchanged), then adds the per-node report of
``verify``. ``verify`` reads the group census once and compares each node's anchor visual with its planned location
within :data:`service.build.TOLERANCE_M`.

PRD 0019 adds seven actions that are thin calls into the process kit: ``solve`` and ``tune`` (:mod:`service.process`,
:mod:`service.process_solve`, :mod:`service.tuning`; offline, no upstream call), ``apply`` (:mod:`service.pid_apply`),
``bind`` and ``loopcheck`` (:mod:`service.pid_bind`), ``record`` (:mod:`service.trend`) and ``rules``
(:mod:`service.rules`; reads a trend CSV, no upstream call). ``push``, ``apply``, ``bind``, ``loopcheck`` and ``record``
write to (or run) the model; a dry-run ``apply`` does not.

PRD 0020 adds the ``tanks_and_pipes`` parts source (:mod:`service.pid_tp`, :mod:`service.pid_tp_push`,
:mod:`service.pid_process`) and two actions, ``start`` and ``process``. With ``parts_source="tanks_and_pipes"``:
``check`` and ``plan`` add ``catalog``, ``connections``, ``unconnectable``, ``size_writes`` and ``duty_writes`` (nothing
is written); ``push`` and ``verify`` go to :mod:`service.pid_tp_push`; ``start`` runs the start sequence; ``process``
installs the pH and lime script layer on ``<group>__process_host``; ``bind`` and ``loopcheck`` bind each scaled pair to its
mirror property. With the default ``primitive`` source every action is as before, and ``start`` and ``process`` are
``invalid_value``.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Tuple

from service import (build, datafiles, guard, parts as parts_mod, pid_apply, pid_bind, pid_graph, pid_layout, pid_parts,
                     pid_process, pid_tags, pid_tp, pid_tp_push, process, process_solve, rules as rules_mod, trend, tuning)
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

PID_ACTIONS = ("check", "plan", "push", "verify", "tagmap", "solve", "tune", "apply", "bind", "loopcheck", "record", "rules",
               "start", "process")
#: Actions that change the model or run it (audited with their status as the outcome); ``apply`` with ``dry_run`` does not.
WRITING_ACTIONS = ("push", "apply", "bind", "loopcheck", "record", "start", "process")
SUBFOLDER = "pid"
TRENDS_SUBFOLDER = "trends"
#: Files in the ``pid`` data folder larger than this are refused before they are read.
MAX_FILE_BYTES = 20 * 1024 * 1024
#: The full argument set of the tool (``push`` is the mutating action; the guard checks every call).
ARGUMENTS = ("action", "graph", "graph_file", "parts_source", "group", "sheet_width_m", "plc_tags", "plc_tags_file",
             "tagmap", "tagmap_file", "replace", "process_options", "max_new_visuals", "params", "params_file", "design",
             "loops", "writes", "property_map", "dry_run", "server", "address", "spec", "trend_file", "trend_csv", "rules", "timeout_s")
BINDING_NOTE = ("This is a bind plan and an unmatched report only: no tag was bound and no property was written. "
                "Use action=\"bind\" to apply the plan.")

guard.register_mutation_tool("e3d_pid", ARGUMENTS)


def _invalid(message: str, hint: str = "", state: Optional[Dict[str, Any]] = None) -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value",
                    state=state)


# ------------------------------------------------------------------ input


def _read_file(config: Config, name: Any, what: str, default_suffix: Optional[str] = None,
               subfolder: str = SUBFOLDER) -> str:
    """Read ``name`` from the ``subfolder`` data folder as text (size capped); a bad name or file is ``invalid_value``."""
    if not isinstance(name, str) or not name.strip():
        raise _invalid(f"{what} must be the name of a file in the {subfolder} folder.")
    if default_suffix and not name.lower().endswith(default_suffix):
        name += default_suffix
    path = datafiles.resolve(config, subfolder, name)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise _invalid(f"{name!r} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.",
                       "Split the graph or the tag list; the limit is 20 MB per file.")
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        raise _invalid(f"{name!r} is not readable text ({exc}).") from None


def _pairs(graph: Any, graph_file: Any, plc_tags: Any, plc_tags_file: Any, tagmap: Any, tagmap_file: Any) -> None:
    """Enforce exactly one of graph/graph_file and at most one of each other inline/file pair."""
    if (graph is None) == (graph_file is None):
        raise _invalid("give exactly one of graph (the object inline) or graph_file (a file in the pid folder).",
                       "Example: graph_file='plant_a' reads pid/plant_a.json in the data folder (E3D_DATA_DIR).")
    for inline, file, label in ((plc_tags, plc_tags_file, "plc_tags"), (tagmap, tagmap_file, "tagmap")):
        if inline is not None and file is not None:
            raise _invalid(f"give at most one of {label} (inline) or {label}_file (a file in the pid folder).")


def _load_graph(config: Config, graph: Any, graph_file: Any) -> Any:
    if graph is not None:
        return graph
    text = _read_file(config, graph_file, "graph_file", ".json")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise _invalid(f"{graph_file!r} is not valid JSON ({exc}).") from None


def _load_table(config: Config, inline: Any, file: Any, what: str) -> Any:
    """Return an inline tag list/map, or the text of its file (a ``.json`` file is parsed); ``None`` when neither."""
    if inline is not None or file is None:
        return inline
    text = _read_file(config, file, f"{what}_file")
    if isinstance(file, str) and file.lower().endswith(".json"):
        try:
            return json.loads(text)
        except ValueError as exc:
            raise _invalid(f"{file!r} is not valid JSON ({exc}).") from None
    return text


# ------------------------------------------------------------------ pipeline


def _prepare(data: Any, parts_source: Any, sheet_width_m: Any) -> Dict[str, Any]:
    """Load, validate, reduce and lay out ``data``. ``layout`` is ``None`` when the graph has problems."""
    source = pid_parts.get(parts_source)
    graph, problems, warnings = pid_graph.load(data)
    out: Dict[str, Any] = {"source": source, "graph": graph, "problems": problems, "warnings": warnings,
                           "topology": None, "layout": None}
    if graph is not None:
        topo = pid_graph.topology(graph)
        kwargs = {} if sheet_width_m is None else {"sheet_width_m": sheet_width_m}
        out["topology"] = topo
        out["layout"] = pid_layout.layout(topo, source, **kwargs)
    return out


def _require_valid(prep: Mapping[str, Any]) -> None:
    if prep["layout"] is None:
        problems = list(prep["problems"])
        shown = " ".join(f"[{i + 1}] {p}" for i, p in enumerate(problems[:20]))
        raise _invalid(f"The graph has {len(problems)} problem(s): {shown}",
                       "Run e3d_pid(action='check') until problems is empty.", {"problems": problems})


def _node_counts(data: Any) -> Dict[str, int]:
    nodes = data.get("nodes") if isinstance(data, Mapping) else None
    counts = Counter(str(n.get("type")) for n in nodes if isinstance(n, Mapping)) if isinstance(nodes, list) else Counter()
    return dict(sorted(counts.items()))


def _check(data: Any, prep: Mapping[str, Any]) -> Dict[str, Any]:
    lay: Optional[pid_layout.Layout] = prep["layout"]
    topo: Optional[pid_graph.Topology] = prep["topology"]
    families = Counter(v["family"] for v in lay.nodes.values() if v["family"]) if lay else Counter()
    return {
        "status": "ok" if lay is not None else "invalid", "action": "check", "problems": list(prep["problems"]),
        "warnings": list(prep["warnings"]), "counts": _node_counts(data),
        "families": dict(sorted(families.items())), "unmapped": list(lay.unmapped) if lay else [],
        "logic_only": list(lay.logic_only) if lay else [],
        "unpaired_connectors": list(topo.unpaired_connectors) if topo else [],
        "mapping_table": prep["source"].table(),
    }


def _group_of(lay: pid_layout.Layout, group: Optional[str]) -> str:
    return pid_layout.default_group(lay) if group is None else group


def _plan(prep: Mapping[str, Any], group: Optional[str]) -> Dict[str, Any]:
    lay: pid_layout.Layout = prep["layout"]
    plist = pid_layout.parts_list(lay, group)
    placement = Counter(v["placement"] for v in lay.nodes.values())
    return {
        "status": "ok", "action": "plan", "group": plist["group"], "warnings": list(prep["warnings"]),
        "nodes": lay.to_dict()["nodes"], "placement": {k: placement[k] for k in pid_layout.PLACEMENTS if placement[k]},
        "unmapped": list(lay.unmapped), "logic_only": list(lay.logic_only), "nudged": list(lay.nudged),
        "renamed": list(lay.renamed), "unrouted": list(lay.unrouted), "bounds": lay.bounds,
        "parts_count": len(plist["parts"]), "parts": plist,
    }


def _node_report(lay: pid_layout.Layout, plan: parts_mod.Plan, census: Mapping[str, Any]
                 ) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]], Dict[str, int]]:
    """Check every node's anchor visual against ``census``: ``(nodes, missing, misplaced, coverage)``."""
    seen = {str(c.get("name")): c.get("location") for c in census.get("children") or [] if isinstance(c, dict)}
    world = {p.name: p.world for p in plan.parts}
    nodes: List[Dict[str, Any]] = []
    missing: List[str] = []
    misplaced: List[Dict[str, Any]] = []
    for nid, view in lay.nodes.items():
        full = f"{plan.group}{parts_mod.GROUP_PREFIX_SEP}{view['visual']}"
        if full not in world:
            continue  # the source drew nothing for this node
        want = world[full]
        observed = seen.get(full)
        got = build.parse_vec(observed) if full in seen else None
        entry = {"node_id": nid, "visual": full, "verified": False, "observed": observed if full in seen else None,
                 "expected": list(want)}
        if full not in seen:
            missing.append(full)
        elif got is None or any(abs(got[i] - want[i]) > build.TOLERANCE_M + 1e-9 for i in range(3)):
            misplaced.append({"node_id": nid, "name": full, "expected": list(want), "observed": observed})
        else:
            entry["verified"] = True
        nodes.append(entry)
    coverage = {"nodes_total": len(lay.nodes), "built": len(nodes), "placeholders": len(lay.unmapped),
                "logic_only": len(lay.logic_only), "not_built": len(lay.nodes) - len(nodes)}
    return nodes, missing, misplaced, coverage


def _plan_of(prep: Mapping[str, Any], group: Optional[str]) -> Tuple[pid_layout.Layout, parts_mod.Plan]:
    lay: pid_layout.Layout = prep["layout"]
    return lay, parts_mod.normalise(pid_layout.parts_list(lay, group))


def _verify(up: Upstream, prep: Mapping[str, Any], group: Optional[str]) -> Dict[str, Any]:
    lay, plan = _plan_of(prep, group)
    census = build.census(up, plan.group)
    nodes, missing, misplaced, coverage = _node_report(lay, plan, census)
    orphans = [str(o) for o in census.get("orphans") or []]
    ok = bool(census.get("exists")) and not missing and not misplaced and not orphans
    return {"status": "ok" if ok else "unverified", "action": "verify", "group": plan.group,
            "exists": bool(census.get("exists")), "nodes": nodes, "missing": missing, "misplaced": misplaced,
            "orphans": orphans, "coverage": coverage}


def _push(up: Upstream, prep: Mapping[str, Any], group: Optional[str], replace: bool, started: List[bool]) -> Dict[str, Any]:
    lay, plan = _plan_of(prep, group)
    started.append(True)  # from here on the model may change
    result = build.push(up, plan, replace)
    census = build.census(up, plan.group)
    nodes, _, _, coverage = _node_report(lay, plan, census)
    status = result["status"]
    if status == "ok" and not all(n["verified"] for n in nodes):
        status = "unverified"
    return {**result, "status": status, "action": "push", "nodes": nodes, "coverage": coverage}


def _bind_inputs(prep: Mapping[str, Any], group: Optional[str], plc_tags: Any, tagmap: Any, who: str
                 ) -> Tuple[str, Dict[str, Any]]:
    """The 0018 bind plan and unmatched report for ``who`` (an action name): ``(group, result)``."""
    if plc_tags is None:
        raise _invalid(f"{who} needs a controller tag list: give plc_tags (CSV text or a list of {{name, data_type}}) or "
                       "plc_tags_file (a file in the pid folder).",
                       "The tag map (tagmap or tagmap_file) is optional.")
    lay: pid_layout.Layout = prep["layout"]
    name = _group_of(lay, group)
    result, problems = pid_tags.bind_from_inputs(prep["topology"], lay, prep["source"], plc_tags, tagmap)
    if result is None:
        raise _invalid(f"The tag inputs have {len(problems)} problem(s): "
                       + " ".join(f"[{i + 1}] {p}" for i, p in enumerate(problems[:20])),
                       "Fix the listed rows; the tag list needs name,data_type and the tag map pid_tag,plc_tag,signal.",
                       {"problems": problems})
    return name, result


def _tagmap(prep: Mapping[str, Any], group: Optional[str], plc_tags: Any, tagmap: Any) -> Dict[str, Any]:
    name, result = _bind_inputs(prep, group, plc_tags, tagmap, "tagmap")
    return {"status": "ok", "action": "tagmap", "group": name, "note": BINDING_NOTE, **result}


def _model_plan(prep: Mapping[str, Any], group: Optional[str], plc_tags: Any, tagmap: Any, who: str,
                params: Optional[process.Params] = None) -> Tuple[str, Dict[str, Any], List[Dict[str, Any]]]:
    """The bind plan with each visual named as ``e3d_pid push`` builds it (``<group>__<visual>``).

    With the ``tanks_and_pipes`` source each scaled pair is bound to its mirror property (see :func:`_tp_scaled`).
    """
    name, result = _bind_inputs(prep, group, plc_tags, tagmap, who)
    plan = [{**e, "visual": f"{name}{parts_mod.GROUP_PREFIX_SEP}{e['visual']}" if e.get("visual") else e.get("visual")}
            for e in result["plan"]]
    if _is_tp(prep):
        plan = _tp_scaled(prep, plan, params)
    return name, {**result, "plan": plan}, plan


# ------------------------------------------------------------------ Tanks and Pipes (PRD 0020)

TP_ONLY_ACTIONS = ("start", "process")
_PUMP_ITEMS = (pid_tp.CENTRIFUGAL_VFD, pid_tp.CENTRIFUGAL_MAINTAINED, pid_tp.PD_VFD, pid_tp.PD_MAINTAINED)


def _is_tp(prep: Mapping[str, Any]) -> bool:
    """True when the prepared graph uses the ``tanks_and_pipes`` parts source."""
    return isinstance(prep.get("source"), pid_tp.TanksAndPipes)


def _require_tp(action: str, parts_source: Any) -> None:
    """``start`` and ``process`` only exist for ``tanks_and_pipes``: any other source is ``invalid_value``."""
    if not isinstance(pid_parts.get(parts_source), pid_tp.TanksAndPipes):
        raise _invalid(f"{action} needs parts_source='{pid_tp.NAME}'; the {parts_source!r} source has no {action}.",
                       f"Pass parts_source='{pid_tp.NAME}', or use push, bind and loopcheck with the primitive source.")


def _optional_params(config: Config, params: Any, params_file: Any, topology: Any) -> Optional[process.Params]:
    """The sidecar when one is given (``params`` or ``params_file``), else ``None``."""
    if params is None and params_file is None:
        return None
    return _load_params(config, params, params_file, topology)


def _design(design: Any) -> Optional[Dict[str, Any]]:
    if design is not None and not isinstance(design, Mapping):
        raise _invalid("design must be an object (setpoints, splits, sources, velocity_band_m_s).")
    return dict(design) if design else None


def _tp_solution(prep: Mapping[str, Any], loaded: Optional[process.Params], design: Any) -> Any:
    """The 0019 solution of ``loaded`` (``None`` without a sidecar); a flagged solution is still returned."""
    if loaded is None:
        return None
    return process_solve.solve(prep["topology"], loaded, _design(design))


def _rated_m3s(params: Optional[process.Params], node_id: str) -> Optional[float]:
    """The rated flow (m3/s) of ``node_id`` from the sidecar's ``q_rated_m3h``, when it has one."""
    fields = params.nodes.get(node_id, {}) if params is not None else {}
    q = fields.get("q_rated_m3h")
    return float(q) / 3600.0 if isinstance(q, (int, float)) and not isinstance(q, bool) and q > 0 else None


def _tp_scaled(prep: Mapping[str, Any], plan: List[Dict[str, Any]], params: Optional[process.Params]
               ) -> List[Dict[str, Any]]:
    """Bind-plan entries with ``scale`` and ``native_property``; a scaled pair also gets its mirror.

    ``pid_tp.signal_scale`` decides. A scaled entry's ``property`` becomes the mirror (a custom property the script
    layer copies to or from ``native_property``) and it gains ``mirror``, ``offset`` and ``copy``; an unscaled entry
    keeps its property. A speed row in percent without a rated flow is ``invalid_value`` (nothing is guessed).
    """
    source, topo = prep["source"], prep["topology"]
    out: List[Dict[str, Any]] = []
    for e in plan:
        node = dict(topo.graph.node(e["node_id"]) or {})
        sc = source.signal_scale(node, e["signal"], e, _rated_m3s(params, e["node_id"]))
        entry = {**e, "scale": sc["scale"], "native_property": sc["native_property"]}
        if sc["mirror"]:
            entry.update(property=sc["mirror"], mirror=sc["mirror"], offset=sc["offset"], copy=dict(sc["copy"]))
        out.append(entry)
    return out


def _tp_view(config: Config, prep: Mapping[str, Any], group: Optional[str], params: Any, params_file: Any,
             design: Any) -> Dict[str, Any]:
    """The ``check`` and ``plan`` additions of the ``tanks_and_pipes`` source (read-only, nothing is written)."""
    lay: Optional[pid_layout.Layout] = prep["layout"]
    out: Dict[str, Any] = {"catalog": {}, "connections": [], "unconnectable": [], "size_writes": [],
                           "size_problems": [], "size_notes": [], "unmapped_fields": [], "duty_writes": [],
                           "duty_skipped": []}
    if lay is None:
        return out
    topo, source = prep["topology"], prep["source"]
    loaded = _optional_params(config, params, params_file, topo)
    name = _group_of(lay, group)
    cplan = source.connection_plan(topo, lay, loaded)
    sizes = source.size_writes(lay, loaded, name, topo)
    out.update(catalog=source.catalog(topo, loaded), connections=cplan["connections"],
               unconnectable=cplan["unconnectable"], size_writes=sizes["writes"], size_problems=sizes["problems"],
               size_notes=sizes["notes"], unmapped_fields=sizes["unmapped_fields"])
    solution = _tp_solution(prep, loaded, design)
    if solution is not None:
        duty = source.duty_writes(solution, lay, loaded, name, topo)
        out.update(duty_writes=duty["writes"], duty_skipped=duty["skipped"],
                   solve_status="ok" if solution.ok else "flagged", solve_flags=list(solution.flags))
    return out


def _tp_run(started: List[bool], fn: Any, *args: Any) -> Dict[str, Any]:
    """Call a ``pid_tp_push`` or ``pid_process`` function; mark the run as started unless it refused before writing."""
    try:
        return fn(*args)
    except E3DError as exc:
        if not (exc.code == "invalid_value" and guard.NOTHING_WRITTEN in exc.message):
            started.append(True)
        raise


def _max_new_visuals(value: Any) -> int:
    if value is None:
        return pid_tp_push.DEFAULT_MAX_NEW_VISUALS
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _invalid("max_new_visuals must be an integer of 0 or more.",
                       f"The default is {pid_tp_push.DEFAULT_MAX_NEW_VISUALS}.")
    return value


def _tp_push(up: Upstream, config: Config, prep: Mapping[str, Any], group: Optional[str], replace: bool, params: Any,
             params_file: Any, design: Any, max_new_visuals: Any, started: List[bool]) -> Dict[str, Any]:
    """``push`` with Tanks and Pipes parts, sized and given its duty from the sidecar and its 0019 solution."""
    limit = _max_new_visuals(max_new_visuals)
    loaded = _optional_params(config, params, params_file, prep["topology"])
    solution = _tp_solution(prep, loaded, design)
    result = _tp_run(started, pid_tp_push.push, up, prep, group, replace, loaded, solution, limit)
    started.append(True)
    if solution is not None:
        result = {**result, "solve_status": "ok" if solution.ok else "flagged", "solve_flags": list(solution.flags)}
    return result


def _tp_verify(up: Upstream, config: Config, prep: Mapping[str, Any], group: Optional[str], params: Any,
               params_file: Any) -> Dict[str, Any]:
    loaded = _optional_params(config, params, params_file, prep["topology"])
    return pid_tp_push.verify(up, prep, group, loaded)


def _tp_start(up: Upstream, config: Config, prep: Mapping[str, Any], group: Optional[str], params: Any,
              params_file: Any, design: Any, started: List[bool]) -> Dict[str, Any]:
    """``start``: the sidecar is required (the start sequence opens valves and starts what the sidecar says)."""
    loaded = _load_params(config, params, params_file, prep["topology"])
    solution = _tp_solution(prep, loaded, design)
    result = _tp_run(started, pid_tp_push.start, up, prep, group, loaded, solution)
    started.append(True)
    return result


def _tp_flows(prep: Mapping[str, Any], name: str, loaded: process.Params) -> Dict[str, Dict[str, Any]]:
    """``{run id: {visual, property, scale}}`` from the connection plan: pump ``CurrentFlow``, flow meter ``Flow``,
    else the flow source's ``Flow`` (all SI, scale 1). A run no part reads is left out (the config then reports it)."""
    source, topo, lay = prep["source"], prep["topology"], prep["layout"]
    catalog = source.catalog(topo, loaded)
    sep = parts_mod.GROUP_PREFIX_SEP
    flows: Dict[str, Dict[str, Any]] = {}
    for conn in source.connection_plan(topo, lay, loaded)["connections"]:
        entry: Optional[Dict[str, Any]] = None
        for m in conn["mounts"]:
            if catalog.get(m["node_id"]) in _PUMP_ITEMS:
                entry = {"visual": f"{name}{sep}{m['visual']}", "property": "CurrentFlow", "scale": 1.0}
                break
        if entry is None:
            for m in conn["mounts"]:
                if catalog.get(m["node_id"]) == pid_tp.FLOW_METER:
                    entry = {"visual": f"{name}{sep}{m['visual']}", "property": "Flow", "scale": 1.0}
                    break
        if entry is None and catalog.get(conn["from_id"]) in (pid_tp.FLOW_SOURCE, pid_tp.PRESSURE_SOURCE):
            entry = {"visual": f"{name}{sep}{conn['from']}", "property": "Flow", "scale": 1.0}
        if entry is not None:
            for rid in conn["run_ids"]:
                flows[rid] = dict(entry)
    return flows


def _tp_process(up: Upstream, config: Config, prep: Mapping[str, Any], group: Optional[str], params: Any,
                params_file: Any, options: Any, plc_tags: Any, tagmap: Any, started: List[bool]) -> Dict[str, Any]:
    """``process``: build the script-layer config offline (any problem is ``invalid_value``, nothing written), then
    install it on ``<group>__process_host``. Mirrors come from the bind plan (when ``plc_tags`` is given) and from
    ``process_options.mirrors``."""
    lay: pid_layout.Layout = prep["layout"]
    loaded = _load_params(config, params, params_file, prep["topology"])
    opts = _json_arg(options, "process_options")
    if opts is None:
        opts = {}
    if not isinstance(opts, Mapping):
        raise _invalid("process_options must be an object: {dt_s, zones, dissolution_tau_s, c0, scalar, mirrors}.")
    if plc_tags is None and tagmap is not None:
        raise _invalid("tagmap needs plc_tags: the mirrors come from the bind plan.")
    name = _group_of(lay, group)
    built: List[Dict[str, Any]] = []
    if plc_tags is not None:
        _, _, plan = _model_plan(prep, group, plc_tags, tagmap, "process", loaded)
        seen = set()
        for e in plan:
            if e.get("mirror") and e.get("visual"):
                m = {"visual": e["visual"], "from": e["copy"]["from"], "to": e["copy"]["to"], "scale": e["scale"],
                     "offset": e["offset"]}
                key = (m["visual"], m["from"], m["to"])
                if key not in seen:
                    seen.add(key)
                    built.append(m)
    merged = dict(opts)
    if built:
        extra = merged.get("mirrors")
        if extra is None:
            merged["mirrors"] = built
        elif isinstance(extra, list):
            merged["mirrors"] = built + extra  # a malformed user mirror is reported by the config check
    sep = parts_mod.GROUP_PREFIX_SEP
    names = {nid: f"{name}{sep}{entry['visual']}" for nid, entry in lay.nodes.items()}
    flows = _tp_flows(prep, name, loaded)
    cfg, problems = pid_process.config(prep["topology"], loaded, names, flows, merged)
    if cfg is None:
        raise _invalid(f"The process config has {len(problems)} problem(s): "
                       + " ".join(f"[{i + 1}] {p}" for i, p in enumerate(problems[:20])),
                       "Fix the listed items (the sidecar or process_options) and run process again; a run is metered "
                       "by a pump, a flow meter or a source on its connection.",
                       {"problems": problems})
    host = f"{name}{sep}{pid_tp_push.PROCESS_HOST}"
    done = _tp_run(started, pid_process.install, up, host, cfg)
    started.append(True)
    return {**done, "action": "process", "group": name, "dt_s": cfg["dt_s"], "scalar": cfg["scalar"],
            "tanks": [t["visual"] for t in cfg["tanks"]], "analysers": [a["visual"] for a in cfg["analysers"]],
            "mirrors": cfg["mirrors"], "flows": flows}


# ------------------------------------------------------------------ process kit (PRD 0019)


def _json_arg(value: Any, what: str) -> Any:
    """``value`` itself, or the parsed JSON when it is text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as exc:
            raise _invalid(f"{what} is not valid JSON ({exc}).") from None
    return value


def _at_most_one(label: str, inline: Any, file: Any) -> None:
    if inline is not None and file is not None:
        raise _invalid(f"give at most one of {label} (inline) or {label}_file (a file in the pid folder).")


def _load_params(config: Config, params: Any, params_file: Any, topology: Any) -> process.Params:
    """The parameter sidecar from ``params`` or ``params_file`` (exactly one), validated against ``topology``."""
    if (params is None) == (params_file is None):
        raise _invalid("give exactly one of params (the sidecar inline) or params_file (a file in the pid folder).",
                       "Example: params_file='plant_a.params' reads pid/plant_a.params.json in the data folder.")
    raw = _json_arg(params, "params") if params is not None else _json_arg(
        _read_file(config, params_file, "params_file", ".json"), repr(params_file))
    loaded, problems = process.load_params(raw, topology)
    if loaded is None:
        raise _invalid(f"The parameter sidecar has {len(problems)} problem(s): "
                       + " ".join(f"[{i + 1}] {p}" for i, p in enumerate(problems[:20])),
                       "Fix the listed fields; see the e3d-process-params/1 schema.", {"problems": problems})
    return loaded


def _solve(prep: Mapping[str, Any], loaded: process.Params, design: Any) -> Dict[str, Any]:
    if design is not None and not isinstance(design, Mapping):
        raise _invalid("design must be an object (setpoints, splits, sources, velocity_band_m_s).")
    solution = process_solve.solve(prep["topology"], loaded, dict(design) if design else None)
    return {"status": "ok" if solution.ok else "flagged", "action": "solve", **solution.to_dict(),
            "params_out": process_solve.write_params(solution, loaded).to_json()}


def _tune(prep: Mapping[str, Any], loaded: process.Params, loops: Any) -> Dict[str, Any]:
    if loops is not None and not (isinstance(loops, list) and all(isinstance(x, str) for x in loops)):
        raise _invalid("loops must be a list of loop ids.")
    model = process.ProcessModel.from_topology(prep["topology"], loaded)
    try:
        tuned = tuning.tune_all(model, loops)
    except ValueError as exc:
        raise _invalid(str(exc), "Loop ids are the LOOP:<id> names that solve and the sidecar list.") from None
    return {"status": "ok", "action": "tune", "loops": tuned, "unresolved": list(model.unresolved)}


def _apply_params(config: Config, prep: Mapping[str, Any], group: Optional[str], params: Any, params_file: Any,
                  property_map: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(writes, extra)``: the visual writes a sidecar gives through ``property_map``, plus the unmapped report."""
    if property_map is None:
        raise _invalid("apply with a sidecar needs property_map: {family: {field: property}}.",
                       "A field with no entry is reported in unmapped_fields, never guessed.")
    if params_file is not None:
        params = _read_file(config, params_file, "params_file", ".json")
    lay: pid_layout.Layout = prep["layout"]
    name = _group_of(lay, group)
    out = pid_apply.writes_from_params(params, lay, property_map, name)
    extra = {"group": name, "unmapped_fields": out["unmapped_fields"], "unknown_nodes": out["unknown_nodes"]}
    if not out["writes"]:
        raise _invalid("No sidecar field maps to a visual property, so there is nothing to write.",
                       "Add the fields to property_map; see unmapped_fields in state.", extra)
    return out["writes"], extra


def _record(up: Upstream, config: Config, spec: Any, timeout_s: Any, started: List[bool]) -> Dict[str, Any]:
    spec = _json_arg(spec, "spec")
    if not isinstance(spec, Mapping):
        raise _invalid("record needs spec: {name, duration_s, sample_s, properties, tags, events, ...}.",
                       "sample_s must be a binary fraction of a second (1/32 to 64); see the e3d_pid description.")
    if timeout_s is not None and "timeout_s" not in spec:
        spec = {**spec, "timeout_s": timeout_s}
    started.append(True)
    return {**trend.record(up, config, spec), "action": "record"}


def _record_tp(up: Upstream, config: Config, spec: Mapping[str, Any], timeout_s: Any, graph: Any, graph_file: Any,
               plc_tags: Any, plc_tags_file: Any, tagmap: Any, tagmap_file: Any, params: Any, params_file: Any,
               design: Any, group: Optional[str], sheet_width_m: Any, started: List[bool]) -> Dict[str, Any]:
    """``record`` with ``tanks_and_pipes`` and ``reset: true``: reset, run the start sequence, then record (PRD 0021, E19).

    The spec is validated first (``trend._validate``, the check ``trend.record`` runs), then the graph and the sidecar are
    required and the graph is prepared and checked as for ``start``. ``pid_tp_push.start`` runs (its first step is the
    reset); only when its status is ``ok`` does ``trend.record`` run, with the spec and ``reset`` false. The result is the
    record result plus ``start``; otherwise nothing is recorded and the result is ``{status: unverified, action: record,
    recorded: false, start}``.
    """
    if timeout_s is not None and "timeout_s" not in spec:
        spec = {**spec, "timeout_s": timeout_s}
    trend._validate(config, spec)
    if (graph is None and graph_file is None) or (params is None and params_file is None):
        raise _invalid("record with reset: true and parts_source='tanks_and_pipes' runs the start sequence after the reset, "
                       "so it needs the graph (graph or graph_file) and the sidecar (params or params_file).",
                       "Give both, or set reset to false in the spec to record without the start sequence.")
    _pairs(graph, graph_file, plc_tags, plc_tags_file, tagmap, tagmap_file)
    _at_most_one("params", params, params_file)
    prep = _prepare(_load_graph(config, graph, graph_file), pid_tp.NAME, sheet_width_m)
    _require_valid(prep)
    start = _tp_start(up, config, prep, group, params, params_file, design, started)
    if start.get("status") != "ok":
        return {"status": "unverified", "action": "record", "recorded": False, "start": start}
    started.append(True)
    return {**trend.record(up, config, {**spec, "reset": False}), "action": "record", "start": start}


def _rules(config: Config, trend_file: Any, trend_csv: Any, rules: Any) -> Dict[str, Any]:
    if (trend_file is None) == (trend_csv is None):
        raise _invalid("give exactly one of trend_file (a CSV in the trends folder) or trend_csv (the CSV text inline).")
    rules = _json_arg(rules, "rules")
    if not isinstance(rules, list):
        raise _invalid("rules must be a list of rule objects, each with a type.")
    text = trend_csv if trend_csv is not None else _read_file(config, trend_file, "trend_file", ".csv", TRENDS_SUBFOLDER)
    if not isinstance(text, str):
        raise _invalid("trend_csv must be the CSV text.")
    return {**rules_mod.check(text, rules), "action": "rules"}


# ------------------------------------------------------------------ entry point


def _run_bound(up: Upstream, config: Config, action: str, prep: Mapping[str, Any], group: Optional[str], plc_tags: Any,
               tagmap: Any, server: Any, address: Any, timeout_s: Any, started: List[bool],
               params: Optional[process.Params] = None) -> Dict[str, Any]:
    """``bind`` and ``loopcheck``: the 0018 bind plan, then the :mod:`service.pid_bind` call on the model-side names."""
    name, result, plan = _model_plan(prep, group, plc_tags, tagmap, action, params)
    if not isinstance(server, str) or not server.strip():
        raise _invalid(f"{action} needs server: the name of the tag server.", "Example: server='Echo1'.")
    extra = {} if timeout_s is None else {"timeout_s": timeout_s}
    started.append(True)  # from here on the model, the server or the run clock may change
    if action == "bind":
        done = pid_bind.bind_all(up, config, server, plan, address, **extra)
    else:
        if address is not None:
            raise _invalid("address is for bind only: loopcheck needs a server that is already connected.")
        done = pid_bind.loopcheck(up, server, plan, **extra)
    return {**result, **done, "action": action, "group": name}


def run_pid(
    up: Upstream,
    audit: AuditLog,
    config: Config,
    action: str,
    graph: Optional[Dict[str, Any]] = None,
    graph_file: Optional[str] = None,
    parts_source: str = pid_parts.DEFAULT_PARTS_SOURCE,
    group: Optional[str] = None,
    sheet_width_m: Optional[float] = None,
    plc_tags: Any = None,
    plc_tags_file: Optional[str] = None,
    tagmap: Any = None,
    tagmap_file: Optional[str] = None,
    replace: bool = False,
    process_options: Optional[Dict[str, Any]] = None,
    max_new_visuals: Optional[int] = None,
    params: Any = None,
    params_file: Optional[str] = None,
    design: Optional[Dict[str, Any]] = None,
    loops: Optional[List[str]] = None,
    writes: Any = None,
    property_map: Optional[Dict[str, Dict[str, str]]] = None,
    dry_run: bool = False,
    server: Optional[str] = None,
    address: Optional[str] = None,
    spec: Optional[Dict[str, Any]] = None,
    trend_file: Optional[str] = None,
    trend_csv: Optional[str] = None,
    rules: Optional[List[Dict[str, Any]]] = None,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Run an ``e3d_pid`` action through the guard, the pipeline and one audit line (``e3d_pid``, ``<action>:<target>``).

    ``check``, ``plan``, ``push``, ``verify`` and ``tagmap`` are as in PRD 0018 (``check`` returns ``{status, problems,
    warnings, counts, families, unmapped, logic_only, unpaired_connectors, mapping_table}``; ``push`` refuses a graph with
    problems with ``invalid_value`` before anything is written, else returns the ``e3d_build`` push result plus ``nodes``
    and ``coverage``; ``verify`` reads one census; ``tagmap`` returns the bind plan and unmatched report).

    PRD 0019: ``solve`` and ``tune`` need the graph and a sidecar (``params`` or ``params_file``) and write nothing;
    ``apply`` takes ``writes`` or a sidecar plus ``property_map`` and sets everything in one bridge call; ``bind`` and
    ``loopcheck`` take the graph, ``plc_tags`` and ``server``; ``record`` takes ``spec``; ``rules`` takes ``trend_file``
    or ``trend_csv`` and ``rules``. Refusals are typed :class:`E3DError`; a refused call writes nothing. The audit outcome
    is the result status for ``push``, ``apply`` (not a dry run), ``bind``, ``loopcheck``, ``record``, ``start`` and
    ``process``, else ``read``.

    PRD 0020, ``parts_source="tanks_and_pipes"``: ``check`` and ``plan`` add ``catalog``, ``connections``,
    ``unconnectable``, ``size_writes`` and ``duty_writes`` (with a sidecar); ``push`` and ``verify`` go to
    :mod:`service.pid_tp_push` (``max_new_visuals`` is the visual-count guard of one connect); ``start`` (needs a
    sidecar) runs the start sequence; ``process`` (needs a sidecar; ``process_options`` and optional ``plc_tags`` and
    ``tagmap``) installs the script layer; ``bind`` and ``loopcheck`` bind scaled pairs to their mirror property.
    ``start`` and ``process`` with any other parts source are ``invalid_value``. ``process_options`` is ``{dt_s, zones,
    dissolution_tau_s, c0, scalar, mirrors}``; ``c0`` is ``{tank node id: number}``, the start concentration of a tracked
    tank (the scalar, in the unit of the inflow ``conc``), so a reset is not a cold start.

    PRD 0021, record start hook: ``record`` with ``parts_source="tanks_and_pipes"`` and a spec with ``reset`` true
    validates the spec first (a bad spec is ``invalid_value`` before anything runs), then needs the graph (``graph`` or
    ``graph_file``) and the sidecar (``params`` or ``params_file``; a missing one is ``invalid_value`` naming the start
    sequence). It runs ``start`` (its first step is the reset) with the 0019 solution of the sidecar, and only when the
    start status is ``ok`` records with ``reset`` false; the result is the record result plus ``start``. Otherwise nothing
    is recorded and the result is ``{status: "unverified", action: "record", recorded: false, start}``. With ``reset``
    false or absent, or any other parts source, ``record`` is unchanged (no graph needed). No argument is added.
    """
    started_at = time.monotonic()
    outcome, code = "error", None
    started: List[bool] = []
    target = str(group) if isinstance(group, str) and group else "inline" if graph is not None else str(graph_file or action)
    try:
        guard.check_mutation("e3d_pid", {
            "action": action, "graph": graph, "graph_file": graph_file, "parts_source": parts_source, "group": group,
            "sheet_width_m": sheet_width_m, "plc_tags": plc_tags, "plc_tags_file": plc_tags_file, "tagmap": tagmap,
            "tagmap_file": tagmap_file, "replace": replace, "process_options": process_options,
            "max_new_visuals": max_new_visuals, "params": params, "params_file": params_file,
            "design": design, "loops": loops, "writes": writes, "property_map": property_map, "dry_run": dry_run,
            "server": server, "address": address, "spec": spec, "trend_file": trend_file, "trend_csv": trend_csv,
            "rules": rules, "timeout_s": timeout_s})
        if action not in PID_ACTIONS:
            raise _invalid(f"Unknown action {action!r}.", f"action is one of: {', '.join(PID_ACTIONS)}.")
        if not isinstance(replace, bool):
            raise _invalid("replace must be true or false.")
        if not isinstance(dry_run, bool):
            raise _invalid("dry_run must be true or false.")
        if max_new_visuals is not None:
            _max_new_visuals(max_new_visuals)
        if group is not None and not isinstance(group, str):
            raise _invalid("group must be a string.")
        writes_only = action == "apply" and params is None and params_file is None
        if action == "rules":
            target = str(trend_file) if trend_file is not None else "inline"
            result = _rules(config, trend_file, trend_csv, rules)
        elif action == "record":
            target = str(spec.get("name")) if isinstance(spec, Mapping) and spec.get("name") else action
            parsed = _json_arg(spec, "spec")
            if (isinstance(parsed, Mapping) and parsed.get("reset") is True
                    and isinstance(pid_parts.get(parts_source), pid_tp.TanksAndPipes)):
                result = _record_tp(up, config, parsed, timeout_s, graph, graph_file, plc_tags, plc_tags_file, tagmap,
                                    tagmap_file, params, params_file, design, group, sheet_width_m, started)
            else:
                result = _record(up, config, spec, timeout_s, started)
        elif writes_only:
            target = "writes"
            if writes is None:
                raise _invalid("apply needs writes ({visual: {property: value}}) or a sidecar (params or params_file) "
                               "with property_map.")
            if not dry_run:
                started.append(True)
            result = {**pid_apply.apply(up, writes, dry_run), "action": "apply"}
        else:
            if action in TP_ONLY_ACTIONS:
                _require_tp(action, parts_source)
            _pairs(graph, graph_file, plc_tags, plc_tags_file, tagmap, tagmap_file)
            _at_most_one("params", params, params_file)
            pid_parts.get(parts_source)  # refuse an unknown parts source before any file is read
            data = _load_graph(config, graph, graph_file)
            prep = _prepare(data, parts_source, sheet_width_m)
            if prep["layout"] is not None:
                target = _group_of(prep["layout"], group)
            tp = _is_tp(prep)
            if action == "check":
                result = _check(data, prep)
                if tp:
                    result.update(_tp_view(config, prep, group, params, params_file, design))
            else:
                _require_valid(prep)
                if action == "plan":
                    result = _plan(prep, group)
                    if tp:
                        result.update(_tp_view(config, prep, group, params, params_file, design))
                elif action == "verify":
                    result = (_tp_verify(up, config, prep, group, params, params_file) if tp
                              else _verify(up, prep, group))
                elif action == "start":
                    result = _tp_start(up, config, prep, group, params, params_file, design, started)
                elif action == "process":
                    result = _tp_process(up, config, prep, group, params, params_file, process_options,
                                         _load_table(config, plc_tags, plc_tags_file, "plc_tags"),
                                         _load_table(config, tagmap, tagmap_file, "tagmap"), started)
                elif action == "tagmap":
                    result = _tagmap(prep, group, _load_table(config, plc_tags, plc_tags_file, "plc_tags"),
                                     _load_table(config, tagmap, tagmap_file, "tagmap"))
                elif action in ("solve", "tune"):
                    loaded = _load_params(config, params, params_file, prep["topology"])
                    result = _solve(prep, loaded, design) if action == "solve" else _tune(prep, loaded, loops)
                elif action == "apply":
                    if writes is not None:
                        raise _invalid("give writes or a sidecar (params or params_file), not both.")
                    plan_writes, extra = _apply_params(config, prep, group, params, params_file, property_map)
                    if not dry_run:
                        started.append(True)
                    result = {**pid_apply.apply(up, plan_writes, dry_run), **extra, "action": "apply"}
                elif action in ("bind", "loopcheck"):
                    result = _run_bound(up, config, action, prep, group,
                                        _load_table(config, plc_tags, plc_tags_file, "plc_tags"),
                                        _load_table(config, tagmap, tagmap_file, "tagmap"), server, address, timeout_s,
                                        started, _optional_params(config, params, params_file, prep["topology"])
                                        if tp else None)
                elif tp:
                    result = _tp_push(up, config, prep, group, replace, params, params_file, design, max_new_visuals,
                                      started)
                else:
                    result = _push(up, prep, group, replace, started)
        writing = action in WRITING_ACTIONS and not (action == "apply" and dry_run)
        outcome = str(result["status"]) if writing else "read"
        return result
    except E3DError as exc:
        outcome, code = ("error" if started else "refused"), exc.code
        raise
    finally:
        audit.record("e3d_pid", f"{action}:{target}", outcome, code=code, ms=(time.monotonic() - started_at) * 1000)
