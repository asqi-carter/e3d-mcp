"""pH and lime script layer (PRD 0020, task C): the ``PidProcess`` model script, its config and a reference step.

The script ``bridge/PidProcess.cs`` runs in Emulate3D on one host visual. Every ``dt_s`` seconds of model time it reads
flows and tank volumes from visuals, keeps one concentration per tank zone (the PRD 0019 well mixed tank), turns the
concentration of an analysed tank into a pH reading through the analyser's curve, a dead time and a first-order lag,
and mirrors scaled values onto other properties. Everything it needs is one JSON text in its ``Config`` property:

* :func:`config` builds that text's object from a 0018 topology, a 0019 parameter sidecar, the visual names and the
  flow readings (every problem is collected, none is guessed);
* :func:`check_config` re-checks a config object (the installer refuses a bad one before any call);
* :func:`reference_step` is the pure-Python twin of the script's step, mirroring ``process.Tank`` and ``process.Lag``
  so the script's arithmetic can be compared with the 0019 model;
* :func:`install` creates the script project once, compiles ``PidProcess.cs`` and writes and reads back ``Config``.

Config schema ``e3d-pid-process/1``::

    {"schema", "dt_s", "scalar",
     "tanks": [{"visual", "zones", ["c0",] "inflows": [{"flow": {"visual", "property", "scale"},
                                                 "conc": number | {"tank": visual}, "lag_tau_s"}]}],
     "analysers": [{"visual", "property": "PV", "tank", "zone", "tau_s", "dead_s", "curve", "eng_lo", "eng_hi"}],
     "mirrors": [{"visual", "from", "to", "scale", "offset"}]}

``tanks`` lists an upstream tank before the tank it feeds. A tank's inflow concentration is a number (a boundary
scalar) or ``{"tank": visual}``, the out-concentration (last zone) of an earlier tank at the start of the step.
``c0`` (optional) is the tank's start concentration: every zone starts there instead of at the mixed inflow.
Flow readings are multiplied by ``scale`` to give m3/s; a negative flow reads as no flow.

Standard library plus the service's own bridge helpers; deterministic (no clock, no randomness).
"""
from __future__ import annotations

import copy
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

from service import bridge, core, pid_apply, tags
from service.errors import E3DError
from service.guard import NOTHING_WRITTEN
from service.process import EPS, clamp, interp_curve

SCHEMA = "e3d-pid-process/1"
PROJECT = "PidProcess"
SCRIPT_FILE = "PidProcess.cs"
CONFIG_PROPERTY = "Config"
STATUS_PROPERTY = "Status"
PV_PROPERTY = "PV"
VOLUME_PROPERTY = "CurrentVolume"
GET_MANY_TOOL = "e3db_get_many"
DEFAULT_DT_S = 0.25
MIN_DT_S = 1.0 / 32.0
MAX_DT_S = 64.0
MAX_ZONES = 50
_OPTION_KEYS = ("dt_s", "zones", "dissolution_tau_s", "scalar", "mirrors", "c0")
_CONFIG_KEYS = ("schema", "dt_s", "scalar", "tanks", "analysers", "mirrors")
_NULL_VALUE = "current value is null"
_FLOW_KEYS = ("visual", "property", "scale")
_MIRROR_KEYS = ("visual", "from", "to", "scale", "offset")


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _binary_ok(x: Any) -> bool:
    """True when ``x`` is a power of two from 1/32 to 64 s (a step the model clock adds without rounding)."""
    if not _num(x) or x <= 0:
        return False
    mantissa, _ = math.frexp(x)
    return mantissa == 0.5 and MIN_DT_S <= x <= MAX_DT_S


_DT_HINT = "a power of two from 1/32 to 64 (0.03125, 0.125, 0.25, 0.5, 1, 2 ... 64); steps like 0.1 s stall the model"


# ------------------------------------------------------------------ config checks


def _check_flow(where: str, flow: Any, problems: List[str]) -> Optional[Dict[str, Any]]:
    """Check one flow entry ``{visual, property, scale}``; returns it normalised, or ``None`` after adding problems."""
    if not isinstance(flow, Mapping):
        problems.append(f"{where}: expected an object {{visual, property, scale}}")
        return None
    start = len(problems)
    for key in sorted(str(k) for k in flow if k not in _FLOW_KEYS):
        problems.append(f"{where}: unknown key {key!r}")
    for key in ("visual", "property"):
        if not _text(flow.get(key)):
            problems.append(f"{where}: {key} must be a non-empty text, got {flow.get(key)!r}")
    scale = flow.get("scale", 1.0)
    if not _num(scale):
        problems.append(f"{where}: scale must be a finite number, got {scale!r}")
    if len(problems) > start:
        return None
    return {"visual": flow["visual"], "property": flow["property"], "scale": float(scale)}


def _check_mirror(i: int, m: Any, problems: List[str]) -> Optional[Dict[str, Any]]:
    """Check one mirror ``{visual, from, to, scale[, offset]}``; returns it normalised, or ``None`` after problems."""
    where = f"mirrors[{i}]"
    if not isinstance(m, Mapping):
        problems.append(f"{where}: expected an object {{visual, from, to, scale, offset}}")
        return None
    start = len(problems)
    for key in sorted(str(k) for k in m if k not in _MIRROR_KEYS):
        problems.append(f"{where}: unknown key {key!r}")
    for key in ("visual", "from", "to"):
        if not _text(m.get(key)):
            problems.append(f"{where}: {key} must be a non-empty text, got {m.get(key)!r}")
    if "scale" not in m or not _num(m["scale"]):
        problems.append(f"{where}: scale must be a finite number, got {m.get('scale')!r}")
    offset = m.get("offset", 0.0)
    if not _num(offset):
        problems.append(f"{where}: offset must be a finite number, got {offset!r}")
    if len(problems) > start:
        return None
    return {"visual": m["visual"], "from": m["from"], "to": m["to"], "scale": float(m["scale"]),
            "offset": float(offset)}


def _check_mirrors(raw: Any, problems: List[str]) -> List[Dict[str, Any]]:
    """Check a mirrors list (each entry, and that no ``visual.to`` is written twice); returns the normalised entries."""
    if not isinstance(raw, list):
        problems.append(f"mirrors: expected a list of {{visual, from, to, scale, offset}}, got {type(raw).__name__}")
        return []
    out: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, str], int] = {}
    for i, m in enumerate(raw):
        norm = _check_mirror(i, m, problems)
        if norm is None:
            continue
        key = (norm["visual"], norm["to"])
        if key in seen:
            problems.append(f"mirrors[{i}]: {key[0]}.{key[1]} is already written by mirrors[{seen[key]}] "
                            f"(it would be set twice)")
            continue
        seen[key] = i
        out.append(norm)
    return out


def check_config(cfg: Any) -> List[str]:
    """Return every problem of a config object (empty when it is good); never raises."""
    if not isinstance(cfg, Mapping):
        return ["config: expected a JSON object"]
    problems: List[str] = []
    for key in sorted(str(k) for k in cfg if k not in _CONFIG_KEYS):
        problems.append(f"config: unknown key {key!r}")
    if cfg.get("schema") != SCHEMA:
        problems.append(f"config: schema must be {SCHEMA!r}, got {cfg.get('schema')!r}")
    if not _binary_ok(cfg.get("dt_s")):
        problems.append(f"config: dt_s must be {_DT_HINT}, got {cfg.get('dt_s')!r}")
    if not _text(cfg.get("scalar")):
        problems.append(f"config: scalar must be a non-empty text, got {cfg.get('scalar')!r}")
    tanks, analysers = cfg.get("tanks"), cfg.get("analysers")
    if not isinstance(tanks, list) or not tanks:
        problems.append("config: tanks must be a non-empty list")
        tanks = []
    if not isinstance(analysers, list):
        problems.append("config: analysers must be a list")
        analysers = []
    index: Dict[str, int] = {}
    zones: Dict[str, int] = {}
    for i, tk in enumerate(tanks):
        where = f"tanks[{i}]"
        if not isinstance(tk, Mapping):
            problems.append(f"{where}: expected an object")
            continue
        if not _text(tk.get("visual")):
            problems.append(f"{where}: visual must be a non-empty text, got {tk.get('visual')!r}")
        elif tk["visual"] in index:
            problems.append(f"{where}: tank {tk['visual']!r} is listed twice")
        else:
            index[tk["visual"]] = i
        z = tk.get("zones")
        if not _int(z) or not 1 <= z <= MAX_ZONES:
            problems.append(f"{where}: zones must be a whole number from 1 to {MAX_ZONES}, got {z!r}")
        elif _text(tk.get("visual")):
            zones[tk["visual"]] = z
        if "c0" in tk and not _num(tk["c0"]):
            problems.append(f"{where}: c0 must be a finite number, got {tk['c0']!r}")
        inflows = tk.get("inflows")
        if not isinstance(inflows, list):
            problems.append(f"{where}: inflows must be a list")
            continue
        for j, inf in enumerate(inflows):
            iw = f"{where}.inflows[{j}]"
            if not isinstance(inf, Mapping):
                problems.append(f"{iw}: expected an object")
                continue
            _check_flow(f"{iw}.flow", inf.get("flow"), problems)
            conc = inf.get("conc")
            if isinstance(conc, Mapping):
                ref = conc.get("tank")
                if set(conc) != {"tank"} or not _text(ref):
                    problems.append(f"{iw}: conc must be a number or {{\"tank\": visual}}, got {dict(conc)!r}")
                elif ref not in index:
                    if any(isinstance(t, Mapping) and t.get("visual") == ref for t in tanks):
                        problems.append(f"{iw}: conc refers to tank {ref!r}, which comes later; an upstream tank "
                                        f"must come before the tank it feeds")
                    else:
                        problems.append(f"{iw}: conc refers to tank {ref!r}, but no tank has that visual")
                elif index[ref] >= i:
                    problems.append(f"{iw}: conc refers to tank {ref!r} itself; an upstream tank "
                                    f"must come before the tank it feeds")
            elif not _num(conc):
                problems.append(f"{iw}: conc must be a finite number or {{\"tank\": visual}}, got {conc!r}")
            lag = inf.get("lag_tau_s", 0.0)
            if not _num(lag) or lag < 0:
                problems.append(f"{iw}: lag_tau_s must be a finite number of at least 0, got {lag!r}")
    seen_visuals = set()
    for i, ae in enumerate(analysers):
        where = f"analysers[{i}]"
        if not isinstance(ae, Mapping):
            problems.append(f"{where}: expected an object")
            continue
        if not _text(ae.get("visual")):
            problems.append(f"{where}: visual must be a non-empty text, got {ae.get('visual')!r}")
        elif ae["visual"] in seen_visuals:
            problems.append(f"{where}: analyser {ae['visual']!r} is listed twice")
        else:
            seen_visuals.add(ae["visual"])
        if ae.get("property") != PV_PROPERTY:
            problems.append(f"{where}: property must be {PV_PROPERTY!r}, got {ae.get('property')!r}")
        tank = ae.get("tank")
        if tank not in index:
            problems.append(f"{where}: no tank named {tank!r}")
        z = ae.get("zone")
        if not _int(z) or z < 1:
            problems.append(f"{where}: zone must be a whole number of at least 1, got {z!r}")
        elif tank in zones and z > zones[tank]:
            problems.append(f"{where}: zone {z} is past the {zones[tank]} zone(s) of tank {tank!r}")
        for key in ("tau_s", "dead_s"):
            v = ae.get(key)
            if not _num(v) or v < 0:
                problems.append(f"{where}: {key} must be a finite number of at least 0, got {v!r}")
        lo, hi = ae.get("eng_lo"), ae.get("eng_hi")
        if not _num(lo) or not _num(hi) or hi <= lo:
            problems.append(f"{where}: eng_lo and eng_hi must be finite numbers with eng_hi above eng_lo, got {lo!r}, {hi!r}")
        curve = ae.get("curve")
        ok = isinstance(curve, list) and len(curve) >= 2 and all(
            isinstance(p, (list, tuple)) and len(p) == 2 and _num(p[0]) and _num(p[1]) for p in curve)
        if not ok:
            problems.append(f"{where}: curve must be a list of at least two [x, y] finite pairs")
        elif any(b[0] <= a[0] for a, b in zip(curve, curve[1:])):
            problems.append(f"{where}: curve x values must be strictly increasing")
    if "mirrors" in cfg:
        _check_mirrors(cfg["mirrors"], problems)
    else:
        problems.append("config: mirrors must be a list (use [] for none)")
    return problems


# ------------------------------------------------------------------ config builder


def config(topology: Any, params: Any, names: Mapping[str, str], flows: Mapping[str, Mapping[str, Any]],
           options: Optional[Mapping[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Build a PidProcess config: returns ``(config | None, problems)``; every problem is collected.

    ``topology`` is a 0018 ``pid_graph.Topology``, ``params`` a 0019 ``process.Params``, ``names`` maps a tank or
    analyser node id to its visual name and ``flows`` maps a run id to ``{visual, property, scale}`` (the reading
    that is that run's flow; ``scale`` converts to m3/s). Tracked tanks are those an analyser (an instrument with a
    ``curve`` attached to a tank or reactor) measures and every tank upstream of them; each of their inflow runs
    needs a flow entry (otherwise ``unmetered inflow``). An inflow's concentration is traced upstream through the
    pass-through items to a source boundary (its scalar) or to another tank (``{"tank": visual}``).

    ``options``: ``dt_s`` (binary fraction, default 0.25), ``zones`` ``{tank id: n}`` (default 1), ``dissolution_tau_s``
    ``{node id on a dosed stream: seconds}`` (a first-order lag on that stream's concentration), ``scalar`` (the
    boundary scalar to track; needed only when the boundaries carry several), ``mirrors``
    ``[{visual, from, to, scale, offset}]`` and ``c0`` ``{tank id: number}`` (the start concentration of a tracked
    tank; a tank without one starts at its mixed inflow and gets no ``c0`` key).
    """
    problems: List[str] = []
    opts: Mapping[str, Any] = {} if options is None else options
    if not isinstance(opts, Mapping):
        return None, ["options: expected an object"]
    for key in sorted(str(k) for k in opts if k not in _OPTION_KEYS):
        problems.append(f"options: unknown option {key!r} (allowed: {', '.join(_OPTION_KEYS)})")
    dt_s = DEFAULT_DT_S
    if "dt_s" in opts:
        if _binary_ok(opts["dt_s"]):
            dt_s = float(opts["dt_s"])
        else:
            problems.append(f"options.dt_s must be {_DT_HINT}, got {opts['dt_s']!r}")
    items: Dict[str, Dict[str, Any]] = {i["id"]: i for i in topology.items}
    runs: Dict[str, Dict[str, Any]] = {r["id"]: r for r in topology.runs}
    in_runs: Dict[str, List[str]] = {}
    for rid in sorted(runs):
        if runs[rid]["to"] is not None:
            in_runs.setdefault(runs[rid]["to"], []).append(rid)

    def vessel(node: str) -> bool:
        item = items.get(node)
        if item is None or item.get("type") == "Boundary":
            return False
        fields = params.nodes.get(node, {})
        return item.get("kind") == "tank" or any(k in fields for k in ("area_m2", "diameter_m", "strapping"))

    # the scalar to track
    available = sorted({n for b in params.boundaries.values() for n in (b.get("scalars") or {})})
    scalar: Optional[str] = None
    if "scalar" in opts:
        if opts["scalar"] in available:
            scalar = opts["scalar"]
        else:
            problems.append(f"options.scalar {opts['scalar']!r} is not a boundary scalar (available: "
                            f"{', '.join(available) or 'none'})")
    elif len(available) == 1:
        scalar = available[0]
    elif available:
        problems.append(f"scalar: the boundaries carry several scalars ({', '.join(available)}); set options.scalar")
    else:
        problems.append("scalar: no boundary carries a scalar in the params (nothing to track)")

    # analysers and the tanks they measure
    analysed: Dict[str, str] = {}
    for a in topology.attachments:
        if a["kind"] == "instrument" and a["target_kind"] == "item" and vessel(a["target"]) \
                and "curve" in params.nodes.get(a["id"], {}):
            analysed[a["id"]] = a["target"]
    if not analysed:
        problems.append("analyser: no instrument with a curve in the params is attached to a tank or reactor")

    # tracked tanks: the measured ones and everything upstream of them
    flow_entries: Dict[str, Optional[Dict[str, Any]]] = {}
    for rid in sorted(flows) if isinstance(flows, Mapping) else []:
        if rid not in runs:
            problems.append(f"flows: {rid!r} is not a run of the topology")
        else:
            flow_entries[rid] = _check_flow(f"flows[{rid}]", flows[rid], problems)
    if not isinstance(flows, Mapping):
        problems.append("flows: expected an object {run id: {visual, property, scale}}")

    def trace(run_id: str) -> Tuple[Optional[Tuple[str, Any]], List[str], Optional[str]]:
        """Walk upstream from a run: ``((kind, value), path, problem)`` with kind ``conc`` or ``tank``."""
        path: List[str] = []
        cur = runs[run_id]["from"]
        while True:
            if cur is None:
                return None, path, f"run {run_id} has no source (it starts open)"
            if cur in path:
                return None, path, f"run {run_id} loops back through {cur}"
            item = items.get(cur)
            if item is None:
                return None, path, f"run {run_id}: {cur} is not a process item"
            path.append(cur)
            if item.get("type") == "Boundary":
                if item.get("direction") != "source":
                    return None, path, f"run {run_id} starts at {cur}, which is not a source boundary"
                sc = (params.boundaries.get(cur, {}).get("scalars") or {})
                if scalar is None:
                    return ("conc", None), path, None
                if scalar not in sc:
                    return None, path, f"boundary {cur} has no scalar {scalar!r} in the params"
                return ("conc", float(sc[scalar])), path, None
            if vessel(cur):
                return ("tank", cur), path, None
            ins = in_runs.get(cur, [])
            if len(ins) != 1:
                return None, path, (f"{cur} has {len(ins)} inlet runs; the dosed concentration needs exactly one "
                                    f"(no rule for a join)")
            cur = runs[ins[0]]["from"]

    tracked: List[str] = []
    todo = sorted(set(analysed.values()))
    traced: Dict[str, List[Tuple[str, Optional[Dict[str, Any]], Optional[Tuple[str, Any]], List[str]]]] = {}
    while todo:
        tid = todo.pop(0)
        if tid in tracked:
            continue
        tracked.append(tid)
        rows = []
        for rid in in_runs.get(tid, []):
            result, path, problem = trace(rid)
            if problem:
                problems.append(f"{tid}: {problem}")
            elif result is not None and result[0] == "tank" and result[1] not in tracked and result[1] not in todo:
                todo.append(result[1])
            if rid not in flow_entries and rid in runs:
                problems.append(f"{tid}: unmetered inflow {rid} (no flows entry): give the run a flow reading")
            rows.append((rid, flow_entries.get(rid), result, path))
        traced[tid] = rows
    tracked = [t for t in topology.flow_order if t in tracked] + [t for t in tracked if t not in topology.flow_order]

    # names
    visual_of: Dict[str, str] = {}
    for tid in tracked + sorted(analysed):
        name = names.get(tid) if isinstance(names, Mapping) else None
        if _text(name):
            visual_of[tid] = name
        else:
            problems.append(f"names: no visual name for {tid}")

    # zones
    zones: Dict[str, int] = {t: 1 for t in tracked}
    if "zones" in opts:
        raw_zones = opts["zones"]
        if not isinstance(raw_zones, Mapping):
            problems.append("options.zones: expected an object {tank id: zones}")
        else:
            for key in sorted(raw_zones, key=str):
                z = raw_zones[key]
                if key not in zones:
                    problems.append(f"options.zones: {key!r} is not a tracked tank (tracked: {', '.join(tracked) or 'none'})")
                elif not _int(z) or not 1 <= z <= MAX_ZONES:
                    problems.append(f"options.zones[{key}]: must be a whole number from 1 to {MAX_ZONES}, got {z!r}")
                else:
                    zones[key] = z

    # start concentrations
    c0_of: Dict[str, float] = {}
    if "c0" in opts:
        raw_c0 = opts["c0"]
        if not isinstance(raw_c0, Mapping):
            problems.append("options.c0: expected an object {tank id: concentration}")
        else:
            for key in sorted(raw_c0, key=str):
                v = raw_c0[key]
                if key not in zones:
                    problems.append(f"options.c0: {key!r} is not a tracked tank (tracked: {', '.join(tracked) or 'none'})")
                elif not _num(v):
                    problems.append(f"options.c0[{key}]: must be a finite number, got {v!r}")
                else:
                    c0_of[key] = float(v)

    # dissolution lags
    lag_of: Dict[str, float] = {}
    if "dissolution_tau_s" in opts:
        raw_lags = opts["dissolution_tau_s"]
        if not isinstance(raw_lags, Mapping):
            problems.append("options.dissolution_tau_s: expected an object {node id: seconds}")
        else:
            for key in sorted(raw_lags, key=str):
                v = raw_lags[key]
                if key not in items:
                    problems.append(f"options.dissolution_tau_s: {key!r} is not a node of the topology")
                elif not _num(v) or v < 0:
                    problems.append(f"options.dissolution_tau_s[{key}]: must be a finite number of at least 0, got {v!r}")
                else:
                    lag_of[key] = float(v)
    used_lag_keys: set = set()

    tanks_cfg: List[Dict[str, Any]] = []
    for tid in tracked:
        inflows: List[Dict[str, Any]] = []
        for rid, flow, result, path in traced.get(tid, []):
            keys = [k for k in path if k in lag_of]
            used_lag_keys.update(keys)
            if len(keys) > 1:
                problems.append(f"options.dissolution_tau_s: {', '.join(keys)} are all on the stream of {rid}; give one")
            if flow is None or result is None:
                continue
            if result[0] == "tank":
                if result[1] not in visual_of:
                    continue  # reported as a missing name
                conc: Any = {"tank": visual_of[result[1]]}
            else:
                conc = result[1]
            inflows.append({"flow": flow, "conc": conc, "lag_tau_s": lag_of[keys[0]] if keys else 0.0})
        if tid in visual_of:
            entry: Dict[str, Any] = {"visual": visual_of[tid], "zones": zones[tid], "inflows": inflows}
            if tid in c0_of:
                entry["c0"] = c0_of[tid]
            tanks_cfg.append(entry)
    for key in sorted(set(lag_of) - used_lag_keys):
        problems.append(f"options.dissolution_tau_s: {key!r} is on no stream into a tracked tank")

    analysers_cfg: List[Dict[str, Any]] = []
    for aid in sorted(analysed):
        f = params.nodes[aid]
        if not (_num(f.get("eng_lo")) and _num(f.get("eng_hi"))):
            problems.append(f"{aid}: the analyser needs eng_lo and eng_hi in the params (the PV is clamped to them)")
            continue
        if aid not in visual_of or analysed[aid] not in visual_of:
            continue
        analysers_cfg.append({"visual": visual_of[aid], "property": PV_PROPERTY, "tank": visual_of[analysed[aid]],
                              "zone": zones[analysed[aid]], "tau_s": float(f.get("tau_s", 0.0)),
                              "dead_s": float(f.get("dead_s", 0.0)),
                              "curve": [[float(x), float(y)] for x, y in f["curve"]],
                              "eng_lo": float(f["eng_lo"]), "eng_hi": float(f["eng_hi"])})

    mirrors = _check_mirrors(opts["mirrors"], problems) if "mirrors" in opts else []
    if problems:
        return None, problems
    cfg = {"schema": SCHEMA, "dt_s": dt_s, "scalar": scalar, "tanks": tanks_cfg, "analysers": analysers_cfg,
           "mirrors": mirrors}
    problems = check_config(cfg)
    return (None, problems) if problems else (cfg, [])


# ------------------------------------------------------------------ reference step


def _read(readings: Mapping[str, Mapping[str, float]], visual: str, prop: str) -> float:
    try:
        v = readings[visual][prop]
    except (KeyError, TypeError):
        raise ValueError(f"missing reading {visual}.{prop}") from None
    if not _num(v):
        raise ValueError(f"reading {visual}.{prop} is not a finite number: {v!r}")
    return float(v)


def _zone_step(c: float, target: float, q_in: float, v0: float, v1: float, dt: float) -> float:
    """One zone, as ``process.Tank.step``: exact exponential update at the mean volume; a dry zone takes the inflow."""
    if q_in > EPS and v1 > EPS:
        return c + (target - c) * (1.0 - math.exp(-q_in * dt / max(0.5 * (v0 + v1), EPS)))
    if q_in > EPS:
        return target
    return c


def reference_step(cfg: Mapping[str, Any], state: Optional[Mapping[str, Any]], readings: Mapping[str, Mapping[str, float]],
                   dt: float) -> Dict[str, Any]:
    """Advance the script's model one step; returns the new state (``cfg``, ``state`` and ``readings`` are untouched).

    ``readings`` maps ``visual -> property -> number`` for every flow, tank volume (``CurrentVolume``) and mirror
    source of the config (a missing one raises ``ValueError``). ``state`` is ``None`` for the first step or an earlier
    result; it is plain JSON: ``{"steps", "tanks": {visual: {"c": [per zone], "v_prev", "lag": [per inflow]}},
    "analysers": {visual: {"y", "buf"}}, "outputs": {visual: {property: value}}}``.

    Order of one step: a tank not in ``state`` starts with every zone at its ``c0`` when the config gives it one,
    else at the flow-weighted inflow concentration, with its previous volume equal to the reading; then every tank (in config order) updates all its zones from the concentrations
    held at the start of the step (an upstream tank's out-concentration included): inflow lags first (the first
    sample starts the lag at its input), then zone 1 takes the mixed inflow and zone ``k`` takes zone ``k - 1``,
    each as :meth:`process.Tank.step` with the through-flow ``q_in`` and the zone volume ``V / zones`` (mean of the
    previous and the current reading); then each analyser reads its zone: curve, dead time of ``round(dead_s / dt)``
    samples, first-order lag (``process.Lag``), clamp to ``[eng_lo, eng_hi]``; then the mirrors.
    """
    st: Dict[str, Any] = copy.deepcopy(dict(state)) if state is not None else {}
    tanks_state: Dict[str, Dict[str, Any]] = st.setdefault("tanks", {})
    an_state: Dict[str, Dict[str, Any]] = st.setdefault("analysers", {})
    st["steps"] = int(st.get("steps", 0)) + 1
    tanks: List[Mapping[str, Any]] = list(cfg["tanks"])
    volumes = {tk["visual"]: max(0.0, _read(readings, tk["visual"], VOLUME_PROPERTY)) for tk in tanks}
    qs: Dict[str, List[float]] = {}
    for tk in tanks:
        qs[tk["visual"]] = [max(0.0, _read(readings, i["flow"]["visual"], i["flow"]["property"]) * i["flow"]["scale"])
                            for i in tk["inflows"]]

    def inflow_conc(inf: Mapping[str, Any], last: Mapping[str, float]) -> float:
        conc = inf["conc"]
        return last[conc["tank"]] if isinstance(conc, Mapping) else float(conc)

    # start state of tanks not seen before: flow-weighted mix of the inflow concentrations
    last = {v: ts["c"][-1] for v, ts in tanks_state.items() if v in volumes}
    for tk in tanks:
        v = tk["visual"]
        if v in tanks_state:
            continue
        if "c0" in tk:
            mix = float(tk["c0"])
        else:
            q_sum = s_sum = 0.0
            for inf, q in zip(tk["inflows"], qs[v]):
                q_sum += q
                s_sum += q * inflow_conc(inf, last)
            if q_sum > EPS:
                mix = s_sum / q_sum
            else:
                mix = inflow_conc(tk["inflows"][0], last) if tk["inflows"] else 0.0
        tanks_state[v] = {"c": [mix] * tk["zones"], "v_prev": volumes[v], "lag": [None] * len(tk["inflows"])}
        last[v] = mix
    last = {tk["visual"]: tanks_state[tk["visual"]]["c"][-1] for tk in tanks}  # concentrations at the start of the step
    for tk in tanks:
        v, ts = tk["visual"], tanks_state[tk["visual"]]
        lag = list(ts.get("lag") or [])
        lag += [None] * (len(tk["inflows"]) - len(lag))
        s_sum = q_in = 0.0
        for k, (inf, q) in enumerate(zip(tk["inflows"], qs[v])):
            conc = inflow_conc(inf, last)
            tau = float(inf.get("lag_tau_s", 0.0))
            if tau > 0.0:  # process.Lag with no curve and no dead time
                y = conc if lag[k] is None else lag[k]
                lag[k] = y + (conc - y) * (1.0 - math.exp(-dt / tau))
                conc = lag[k]
            q_in += q
            s_sum += q * conc
        zones = tk["zones"]
        old = list(ts["c"]) + [0.0] * (zones - len(ts["c"]))
        v0, v1 = ts["v_prev"] / zones, volumes[v] / zones
        new: List[float] = []
        for j in range(zones):
            target = (s_sum / q_in if q_in > EPS else 0.0) if j == 0 else old[j - 1]
            new.append(_zone_step(old[j], target, q_in, v0, v1, dt))
        ts["c"], ts["v_prev"], ts["lag"] = new, volumes[v], lag
    outputs: Dict[str, Dict[str, float]] = {}
    for ae in cfg["analysers"]:
        x = interp_curve(ae["curve"], tanks_state[ae["tank"]]["c"][ae["zone"] - 1])
        a = an_state.get(ae["visual"]) or {"y": None, "buf": None}
        y = x if a.get("y") is None else a["y"]
        n = int(round(ae["dead_s"] / dt)) if dt > 0 else 0
        buf = list(a["buf"]) if a.get("buf") is not None else [y] * n
        if n > 0:
            buf.append(x)
            x = buf.pop(0)
        tau = ae["tau_s"]
        y = x if tau <= 0 else y + (x - y) * (1.0 - math.exp(-dt / tau))
        an_state[ae["visual"]] = {"y": y, "buf": buf}
        outputs.setdefault(ae["visual"], {})[ae["property"]] = clamp(y, ae["eng_lo"], ae["eng_hi"])
    for m in cfg["mirrors"]:
        outputs.setdefault(m["visual"], {})[m["to"]] = _read(readings, m["visual"], m["from"]) * m["scale"] + m["offset"]
    st["outputs"] = outputs
    return st


# ------------------------------------------------------------------ installer


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _listing(up: Any) -> List[Tuple[str, str]]:
    """The document's scripts as ``[(name, type)]`` from ``get_scripts`` (an empty body is no scripts); typed error."""
    res = up.call(bridge.SCRIPTS_TOOL, {})
    if not res.ok:
        if res.error_message == bridge.EMPTY_RESULT_MESSAGE and not res.is_error:
            return []
        raise core.bridge_error(res.error_message or f"empty result from {bridge.SCRIPTS_TOOL}", upstream=up)
    scripts = bridge.parse_scripts(res.value)
    if scripts is None:
        raise E3DError("app_not_responding", f"{bridge.SCRIPTS_TOOL} returned a reply this service cannot read.",
                       hint="Check that Emulate3D is open with its MCP server running, then try again.",
                       docs_anchor="app_not_responding")
    return scripts


def install(up: Any, host: str, cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Create the ``PidProcess`` script project on ``host`` (once), compile ``PidProcess.cs`` and write ``Config``.

    A bad ``cfg`` or an empty ``host`` is refused before any call (``invalid_value``). The document's scripts are
    listed first; a project named ``PidProcess`` of any type is not created again. A host that already has a script
    is ``invalid_value``; a compile error is ``bridge_compile_failed`` and nothing else is written. The script
    creates its ``Config`` property when it compiles; the config text is then written with one ``e3db_set_many``
    (``config_write`` ``set_many``). A first write that the bridge refuses with ``invalid_value`` and "current value is
    null" is written once with ``modify_visual`` instead (``config_write`` ``modify_visual``); any other refusal is
    raised. The text is read back with ``e3db_get_many``. Returns ``{status, host, project, created, compiled,
    verified, config_bytes, config_write}``; ``status`` is ``ok`` only when the written text read back unchanged,
    else ``unverified``.
    """
    problems = check_config(cfg)
    if problems:
        raise _invalid("The config is not valid: " + "; ".join(problems[:8]) + ("; ..." if len(problems) > 8 else ""),
                       "Build it with pid_process.config and fix the problems it lists.")
    if not _text(host):
        raise _invalid("host must be the name of a visual without a script.")
    created = not any(name == PROJECT for name, _kind in _listing(up))
    if created:
        res = up.call(bridge.CREATE_PROJECT_TOOL, {"options": {"Visual": {"Name": host}, "Name": PROJECT, "CSharpType": 0}},
                      timeout_s=bridge.COMPILE_TIMEOUT_S)
        if not res.ok:
            if (res.error_message or "").strip() == bridge.VISUAL_HAS_SCRIPT:
                raise _invalid(f"{host!r} already has a script (one script per visual).",
                               "Name a visual without a script as the host.")
            raise core.bridge_error(res.error_message or f"empty result from {bridge.CREATE_PROJECT_TOOL}", upstream=up)
    err = bridge._compile_bridge(up, PROJECT, bridge.load_bridge_sources((SCRIPT_FILE,)))
    if err is not None:
        raise err
    text = json.dumps(cfg, separators=(",", ":"))
    config_write = "set_many"
    applied: Mapping[str, Any] = {}
    try:
        applied = pid_apply.apply(up, {host: {CONFIG_PROPERTY: text}})
    except E3DError as err:
        if err.code != "invalid_value" or _NULL_VALUE not in err.message:
            raise
        config_write = "modify_visual"
        res = up.call("modify_visual", {"visualInfos": [{"Name": host, "Properties": {CONFIG_PROPERTY: text}}]})
        if not res.ok:
            raise core.bridge_error(res.error_message or "empty result from modify_visual", upstream=up) from None
    reply = tags._bridge(up, GET_MANY_TOOL, {"reads": [{"visual": host, "properties": [CONFIG_PROPERTY]}]})
    got: Any = None
    if isinstance(reply, list):
        for entry in reply:
            if isinstance(entry, Mapping) and entry.get("visual") == host and isinstance(entry.get("values"), Mapping):
                got = entry["values"].get(CONFIG_PROPERTY)
    verified = (config_write == "modify_visual" or applied["status"] == "ok") and got == text
    return {"status": "ok" if verified else "unverified", "host": host, "project": PROJECT, "created": created,
            "compiled": True, "verified": verified, "config_bytes": len(text.encode("utf-8")), "config_write": config_write}
