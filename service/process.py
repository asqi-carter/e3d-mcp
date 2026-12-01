"""Reference process model (PRD 0019, Task A): parameter sidecar, elements and a dynamic model.

Pure Python, standard library only. Units are SI inside the model (m, m2, m3, s, kg, Pa, flows in m3/s); names ending
in ``_m3h`` are m3/h and appear only at interfaces that say so. Deterministic: no clock, no randomness.

Layers: :func:`load_params` (sidecar, every problem collected); the element dataclasses (:class:`Tank`,
:class:`CentrifugalPump`, :class:`PDPump`, :class:`Valve`, :class:`Lag`, :class:`Transmitter`, :class:`PI`);
:class:`ProcessModel` (one element per process item, flow solved per chain by bisection on Q); :func:`run`.
"""
from __future__ import annotations

import copy
import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

SCHEMA = "e3d-process-params/1"
G = 9.80665  # m/s2
INCH_M = 0.0254
DEFAULT_PIPE_SIZE_IN = 3.0
NOMINAL_RUN_LENGTH_M = 10.0  # PRD 0019: default line loss comes from the size and a nominal length
DARCY_F = 0.02
#: Valve head (m) for Q in m3/h: dP[bar] = SG (Q/(Kv f))^2 and head = dP 1e5 / (rho g) reduce to this for any density.
VALVE_HEAD_FACTOR = 100.0 / G
EPS = 1e-9
DEFAULT_DT_S = 0.25
CHARACTERISTICS = ("linear", "equal_percentage", "quick_opening")
DEFAULT_RANGEABILITY = 50.0


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def clamp(x: float, lo: float, hi: float) -> float:
    """Clamp ``x`` into ``[lo, hi]``."""
    return lo if x < lo else hi if x > hi else x


def interp_curve(curve: Iterable[Iterable[float]], x: float) -> float:
    """Piecewise-linear interpolation through ``[[x, y], ...]`` (sorted by x); outside the ends the end value holds."""
    pts = [(float(p[0]), float(p[1])) for p in curve]
    if not pts:
        return x
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def pipe_loss_k(size_in: Optional[float], length_m: float = NOMINAL_RUN_LENGTH_M) -> float:
    """Default line loss coefficient (s2/m5, ``h = k Q^2``) from nominal size (in) and a nominal length."""
    d = (size_in if size_in and size_in > 0 else DEFAULT_PIPE_SIZE_IN) * INCH_M
    area = math.pi * d * d / 4.0
    return DARCY_F * (length_m / d) / (2.0 * G * area * area)


def velocity_m_s(q_m3s: float, size_in: Optional[float]) -> Optional[float]:
    """Mean velocity in a line of nominal size ``size_in`` (inches); ``None`` when the size is unknown."""
    if not size_in or size_in <= 0:
        return None
    d = size_in * INCH_M
    return abs(q_m3s) / (math.pi * d * d / 4.0)


# ------------------------------------------------------------------ parameter sidecar

_TANK_FIELDS = {"diameter_m": "pos", "height_m": "pos", "area_m2": "pos", "level0_frac": "frac",
                "overflow_frac": "frac"}
_PUMP_FIELDS = {"h0_m": "size", "k_s2_m5": "size", "speed0_frac": "size", "q_design_m3h": "size",
                "q_rated_m3h": "pos"}
_VALVE_FIELDS = {"kv_m3h_bar": "pos", "rangeability": "pos", "opening0_frac": "frac", "stroke_s": "size"}
_RUN_FIELDS = {"loss_k_s2_m5": "size", "static_m": "num"}
_LAG_FIELDS = {"tau_s": "size", "dead_s": "size", "eng_lo": "num", "eng_hi": "num"}
_EXCH_FIELDS = {"tau_s": "size", "dead_s": "size", "effectiveness": "frac", "utility_q_design_m3h": "pos"}
_BOUNDARY_FIELDS = {"q_m3h": "size", "head_m": "num"}
_LOOP_FIELDS = {"sp": "num"}
_FAMILY_FIELDS = {"tank": _TANK_FIELDS, "pump": _PUMP_FIELDS, "valve": _VALVE_FIELDS, "run": _RUN_FIELDS,
                  "exchanger": _EXCH_FIELDS, "instrument": _LAG_FIELDS}


@dataclass
class Params:
    """A parsed parameter sidecar. ``nodes`` also holds pipe-run parameters keyed by run id."""

    fluid: Dict[str, float] = field(default_factory=lambda: {"density_kg_m3": 1000.0, "cp_j_kgk": 4180.0})
    nodes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    boundaries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    loops: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    schema: str = SCHEMA

    def to_json(self) -> Dict[str, Any]:
        """Return a plain-JSON copy of the sidecar."""
        return {"schema": self.schema, "fluid": copy.deepcopy(self.fluid), "nodes": copy.deepcopy(self.nodes),
                "boundaries": copy.deepcopy(self.boundaries), "loops": copy.deepcopy(self.loops)}

    def copy(self) -> "Params":
        """Return an independent deep copy."""
        return copy.deepcopy(self)


def _family_of(key: str, item: Optional[Dict[str, Any]], fields: Dict[str, Any]) -> str:
    if key.startswith(("RUN:", "OFFPAGE:")):
        return "run"
    if item is not None:
        kind = item.get("kind") or ""
        if item.get("type") == "Instrument":
            return "instrument"
        if kind == "tank":
            return "tank"
        if "pump" in kind:
            return "pump"
        if kind == "heat_exchanger":
            return "exchanger"
        if kind.endswith("valve"):
            return "valve"
    if "scalar" in fields:
        return "exchanger"
    for fam, names in (("tank", ("diameter_m", "area_m2", "strapping")), ("pump", ("h0_m", "q_rated_m3h")),
                       ("valve", ("kv_m3h_bar",)), ("run", ("loss_k_s2_m5", "static_m"))):
        if any(n in fields for n in names):
            return fam
    return "instrument"


def _check_fields(where: str, fields: Dict[str, Any], spec: Dict[str, str], problems: List[str]) -> None:
    for name in sorted(fields):
        con = spec.get(name)
        if con is None:
            continue
        v = fields[name]
        if not _num(v):
            problems.append(f"{where}: {name} must be a finite number, got {v!r}")
        elif con == "size" and v < 0:
            problems.append(f"{where}: {name} must not be negative, got {v!r}")
        elif con == "pos" and v <= 0:
            problems.append(f"{where}: {name} must be positive, got {v!r}")
        elif con == "frac" and not 0.0 <= v <= 1.0:
            problems.append(f"{where}: {name} must be between 0 and 1, got {v!r}")


def _check_pairs(where: str, name: str, pairs: Any, problems: List[str], monotonic: bool) -> None:
    if not isinstance(pairs, list) or len(pairs) < 2:
        problems.append(f"{where}: {name} must be a list of at least two [x, y] pairs")
        return
    for p in pairs:
        if not (isinstance(p, (list, tuple)) and len(p) == 2 and _num(p[0]) and _num(p[1])):
            problems.append(f"{where}: {name} entries must be [x, y] finite numbers, got {p!r}")
            return
    xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
    if any(b <= a for a, b in zip(xs, xs[1:])):
        problems.append(f"{where}: {name} first column must be strictly increasing")
    elif monotonic and (any(b <= a for a, b in zip(ys, ys[1:])) or min(ys) < 0):
        problems.append(f"{where}: {name} second column must be increasing and not negative")


def _check_node(key: str, fields: Dict[str, Any], family: str, problems: List[str]) -> None:
    where = f"nodes.{key}"
    _check_fields(where, fields, _FAMILY_FIELDS[family], problems)
    if family == "tank":
        if "height_m" not in fields and "strapping" not in fields:
            problems.append(f"{where}: missing height_m (or strapping)")
        if not any(n in fields for n in ("area_m2", "diameter_m", "strapping")):
            problems.append(f"{where}: missing diameter_m (or area_m2 or strapping)")
        if "strapping" in fields:
            _check_pairs(where, "strapping", fields["strapping"], problems, monotonic=True)
    elif family == "pump" and "q_rated_m3h" not in fields:
        for name in ("h0_m", "k_s2_m5"):
            if name not in fields:
                problems.append(f"{where}: missing {name}")
    elif family == "valve":
        if "kv_m3h_bar" not in fields:
            problems.append(f"{where}: missing kv_m3h_bar")
        ch = fields.get("characteristic", "linear")
        if ch not in CHARACTERISTICS:
            problems.append(f"{where}: characteristic must be one of {', '.join(CHARACTERISTICS)}, got {ch!r}")
    elif family == "exchanger" and "scalar" in fields:
        if not isinstance(fields["scalar"], str) or not fields["scalar"]:
            problems.append(f"{where}: scalar must be a name")
        if "target" not in fields:
            problems.append(f"{where}: missing target")
        elif not _num(fields["target"]) and not (isinstance(fields["target"], dict)
                                                 and isinstance(fields["target"].get("from_utility"), str)):
            problems.append(f"{where}: target must be a number or {{\"from_utility\": run id}}")
    elif family == "instrument":
        if ("eng_lo" in fields) != ("eng_hi" in fields):
            problems.append(f"{where}: eng_lo and eng_hi go together")
        elif _num(fields.get("eng_lo")) and _num(fields.get("eng_hi")) and fields["eng_hi"] <= fields["eng_lo"]:
            problems.append(f"{where}: eng_hi must be above eng_lo")
    if "curve" in fields:
        _check_pairs(where, "curve", fields["curve"], problems, monotonic=False)


def load_params(data: Any, topology: Any = None) -> Tuple[Optional[Params], List[str]]:
    """Parse a parameter sidecar (PRD 0019): returns ``(Params | None, problems)``.

    Every problem is collected (unknown node id, missing field, non-finite or negative size); ``Params`` is ``None``
    when there is any. ``topology`` (a ``pid_graph.Topology``) enables the id checks; without it ids are not checked
    and the family is inferred from the fields.
    """
    problems: List[str] = []
    if not isinstance(data, dict):
        return None, ["params: expected a JSON object"]
    if data.get("schema") != SCHEMA:
        problems.append(f"params: schema must be {SCHEMA!r}, got {data.get('schema')!r}")
    fluid = {"density_kg_m3": 1000.0, "cp_j_kgk": 4180.0}
    raw_fluid = data.get("fluid", {})
    if not isinstance(raw_fluid, dict):
        problems.append("fluid: expected an object")
    else:
        for name in ("density_kg_m3", "cp_j_kgk"):
            if name in raw_fluid:
                if not _num(raw_fluid[name]) or raw_fluid[name] <= 0:
                    problems.append(f"fluid.{name}: must be a positive finite number, got {raw_fluid[name]!r}")
                else:
                    fluid[name] = float(raw_fluid[name])
    items: Dict[str, Dict[str, Any]] = {}
    run_ids: set = set()
    loop_ids: set = set()
    if topology is not None:
        items = {i["id"]: i for i in topology.items}
        run_ids = {r["id"] for r in topology.runs}
        loop_ids = {lp["id"] for lp in topology.loops}
    sections: Dict[str, Dict[str, Any]] = {}
    for section in ("nodes", "boundaries", "loops"):
        raw = data.get(section, {})
        if not isinstance(raw, dict):
            problems.append(f"{section}: expected an object")
            raw = {}
        sections[section] = raw
    for key in sorted(sections["nodes"]):
        fields = sections["nodes"][key]
        if not isinstance(fields, dict):
            problems.append(f"nodes.{key}: expected an object")
            continue
        node = items.get(key)
        if topology is not None and node is None and key not in run_ids:
            gn = topology.graph.node(key) if topology.graph is not None else None
            if gn is None:
                problems.append(f"nodes.{key}: unknown node id")
                continue
            node = {"type": gn.get("type"), "kind": gn.get("kind")}
        _check_node(key, fields, _family_of(key, node, fields), problems)
    for key in sorted(sections["boundaries"]):
        fields = sections["boundaries"][key]
        if not isinstance(fields, dict):
            problems.append(f"boundaries.{key}: expected an object")
            continue
        if topology is not None and not (key in items and items[key].get("type") == "Boundary"):
            problems.append(f"boundaries.{key}: unknown boundary id")
            continue
        _check_fields(f"boundaries.{key}", fields, _BOUNDARY_FIELDS, problems)
        sc = fields.get("scalars", {})
        if not isinstance(sc, dict) or any(not _num(v) for v in sc.values()):
            problems.append(f"boundaries.{key}: scalars must map names to finite numbers")
    for key in sorted(sections["loops"]):
        fields = sections["loops"][key]
        if not isinstance(fields, dict):
            problems.append(f"loops.{key}: expected an object")
        elif topology is not None and key not in loop_ids:
            problems.append(f"loops.{key}: unknown loop id")
        else:
            _check_fields(f"loops.{key}", fields, _LOOP_FIELDS, problems)
    if problems:
        return None, problems
    return Params(fluid=fluid, nodes=copy.deepcopy(sections["nodes"]),
                  boundaries=copy.deepcopy(sections["boundaries"]), loops=copy.deepcopy(sections["loops"])), []


# ------------------------------------------------------------------ elements


@dataclass
class Tank:
    """Well-mixed tank: ``dV = (sum in - sum out) dt``; level from area or a strapping table; scalars mix."""

    id: str
    area_m2: float
    height_m: float
    volume_m3: float = 0.0
    overflow_frac: float = 1.0
    strapping: Optional[List[List[float]]] = None  # [[level_m, volume_m3], ...]
    scalars: Dict[str, float] = field(default_factory=dict)

    def volume_at(self, level_m: float) -> float:
        """Volume (m3) at a level (m)."""
        if self.strapping:
            return interp_curve(self.strapping, level_m)
        return self.area_m2 * clamp(level_m, 0.0, self.height_m)

    def level_from_volume(self, volume_m3: float) -> float:
        """Level (m) at a volume (m3): linear in area, or piecewise linear through the strapping table."""
        if self.strapping:
            return interp_curve([[v, lv] for lv, v in self.strapping], volume_m3)
        return volume_m3 / self.area_m2

    @property
    def vmax_m3(self) -> float:
        """Volume at the top of the vessel."""
        return self.volume_at(self.height_m)

    @property
    def level_m(self) -> float:
        """Current level (m)."""
        return self.level_from_volume(self.volume_m3)

    @property
    def overflowing(self) -> bool:
        """True at or above the overflow level."""
        return self.volume_m3 >= self.volume_at(self.height_m * self.overflow_frac) - EPS

    @property
    def dry(self) -> bool:
        """True when empty."""
        return self.volume_m3 <= EPS

    def step(self, dt: float, q_in: float, q_out: float, scalar_in: Optional[Dict[str, float]] = None) -> None:
        """Advance ``dt`` s: flows in m3/s; ``scalar_in`` is ``{name: sum(q_in * c_in)}`` (well mixed)."""
        v0 = self.volume_m3
        v1 = clamp(v0 + (q_in - q_out) * dt, 0.0, self.vmax_m3)
        for name in sorted(scalar_in or {}):
            s = (scalar_in or {})[name]
            c = self.scalars.get(name, 0.0)
            if q_in > EPS and v1 > EPS:  # exact for constant V and inflow: c' = (S/q_in - c) q_in / V
                c = c + (s / q_in - c) * (1.0 - math.exp(-q_in * dt / max(0.5 * (v0 + v1), EPS)))
            elif q_in > EPS:
                c = s / q_in
            self.scalars[name] = c
        self.volume_m3 = v1


@dataclass
class CentrifugalPump:
    """Centrifugal pump: ``H = s^2 h0 - k Q^2`` (affinity laws ``Q ~ s``, ``H ~ s^2``); off gives no flow."""

    id: str
    h0_m: float
    k_s2_m5: float
    speed_frac: float = 1.0
    running: bool = True

    def head(self, q_m3s: float, speed_frac: Optional[float] = None) -> float:
        """Head (m) at flow ``q`` (m3/s); negative past the end of the curve."""
        s = self.speed_frac if speed_frac is None else speed_frac
        return s * s * self.h0_m - self.k_s2_m5 * q_m3s * q_m3s

    @property
    def active(self) -> bool:
        """True when running with a positive speed."""
        return self.running and self.speed_frac > 0.0


@dataclass
class PDPump:
    """Positive displacement pump: ``Q = s q_rated`` while running and the run is open."""

    id: str
    q_rated_m3s: float
    speed_frac: float = 1.0
    running: bool = True

    def flow(self) -> float:
        """Delivered flow (m3/s)."""
        return self.speed_frac * self.q_rated_m3s if self.running else 0.0

    @property
    def active(self) -> bool:
        """True when running with a positive speed."""
        return self.running and self.speed_frac > 0.0


@dataclass
class Valve:
    """Valve: ``Q[m3/h] = Kv f(x) sqrt(dP[bar] / SG)``, a stroke rate limit; closed (x = 0) gives no flow."""

    id: str
    kv_m3h_bar: float
    characteristic: str = "linear"
    rangeability: float = DEFAULT_RANGEABILITY
    stroke_s: float = 0.0
    opening: float = 1.0  # actual position
    command: float = 1.0  # commanded position

    def f(self, x: Optional[float] = None) -> float:
        """Flow fraction at opening ``x`` (0..1). Equal percentage is the modified ``(R^x - 1) / (R - 1)``."""
        x = clamp(self.opening if x is None else x, 0.0, 1.0)
        if self.characteristic == "equal_percentage":
            r = max(self.rangeability, 1.0 + 1e-9)
            return (r ** x - 1.0) / (r - 1.0)
        if self.characteristic == "quick_opening":
            return math.sqrt(x)
        return x

    def inverse(self, fraction: float) -> float:
        """Opening (0..1) that gives flow fraction ``fraction`` (bisection, deterministic)."""
        lo, hi = 0.0, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if self.f(mid) < fraction:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    def head_loss(self, q_m3s: float, x: Optional[float] = None) -> float:
        """Head loss (m) at flow ``q`` (m3/s); ``inf`` when closed and flowing."""
        cv = self.kv_m3h_bar * self.f(x)
        if cv <= EPS:
            return math.inf if abs(q_m3s) > 0 else 0.0
        return VALVE_HEAD_FACTOR * (abs(q_m3s) * 3600.0 / cv) ** 2

    @property
    def closed(self) -> bool:
        """True when the valve passes no flow."""
        return self.kv_m3h_bar * self.f() <= EPS

    def step(self, dt: float) -> None:
        """Move the opening toward the command no faster than one full stroke per ``stroke_s``."""
        self.command = clamp(self.command, 0.0, 1.0)
        if self.stroke_s <= 0:
            self.opening = self.command
            return
        move = dt / self.stroke_s
        self.opening = clamp(self.opening + clamp(self.command - self.opening, -move, move), 0.0, 1.0)


class Lag:
    """First-order lag with dead time (a delay line of ``dead_s``, then ``tau_s``) and an optional static ``curve``.

    The curve (piecewise linear) is applied to the input before the delay. The first call starts at the input
    (steady) unless ``y0`` is given.
    """

    def __init__(self, tau_s: float = 0.0, dead_s: float = 0.0, curve: Optional[List[List[float]]] = None,
                 y0: Optional[float] = None, dt_s: float = DEFAULT_DT_S) -> None:
        self.tau_s = float(tau_s)
        self.dead_s = float(dead_s)
        self.curve = curve
        self.dt_s = float(dt_s)
        self.y: Optional[float] = y0
        self._n = int(round(self.dead_s / self.dt_s)) if self.dt_s > 0 else 0
        self._buf: Optional[Deque[float]] = deque([y0] * self._n) if y0 is not None else None

    def step(self, u: float, dt: Optional[float] = None) -> float:
        """Advance one sample with input ``u``; returns the output."""
        dt = self.dt_s if dt is None else dt
        x = interp_curve(self.curve, u) if self.curve else u
        if self.y is None:
            self.y = x
        if self._buf is None:
            self._buf = deque([self.y] * self._n)
        if self._n > 0:
            self._buf.append(x)
            x = self._buf.popleft()
        if self.tau_s <= 0:
            self.y = x
        else:
            self.y = self.y + (x - self.y) * (1.0 - math.exp(-dt / self.tau_s))
        return self.y


@dataclass
class Transmitter:
    """Clamp to ``[eng_lo, eng_hi]`` and report percent of span."""

    id: str
    eng_lo: float
    eng_hi: float

    def value(self, x: float) -> float:
        """Engineering value clamped to the range."""
        return clamp(x, self.eng_lo, self.eng_hi)

    def pct(self, x: float) -> float:
        """Percent of span (0..100) of the clamped value."""
        return 100.0 * (self.value(x) - self.eng_lo) / (self.eng_hi - self.eng_lo)


@dataclass
class PI:
    """Velocity-form PI, output clamped to 0..100 % (anti-windup: the clamped value is the next state).

    ``du = kc ((e - e_prev) + dt / ti e)`` with ``e = sp - pv`` (reverse acting) or ``pv - sp`` (direct acting).
    Used by the offline closed-loop checks only; the real controller is the PLC.
    """

    kc: float
    ti_s: float
    dt_s: float = DEFAULT_DT_S
    action: str = "reverse"
    out: float = 0.0
    out_lo: float = 0.0
    out_hi: float = 100.0
    _e_prev: Optional[float] = None

    def step(self, sp: float, pv: float) -> float:
        """One controller sample; returns the new output (percent)."""
        e = (sp - pv) if self.action == "reverse" else (pv - sp)
        e_prev = e if self._e_prev is None else self._e_prev
        ti = self.ti_s if self.ti_s > 0 else math.inf
        self.out = clamp(self.out + self.kc * ((e - e_prev) + self.dt_s / ti * e), self.out_lo, self.out_hi)
        self._e_prev = e
        return self.out


# ------------------------------------------------------------------ network: chains and hydraulics

Pump = Any  # CentrifugalPump | PDPump
MAX_Q_M3S = 1.0  # bisection upper bound: far beyond any flow this model describes


@dataclass
class Chain:
    """A flow path from a tank, source boundary or junction to a tank, sink boundary or junction."""

    id: str
    start: str
    end: str
    runs: List[str]
    nodes: List[str]  # pass-through items between start and end, in flow order


def _role(item: Dict[str, Any], junctions: Iterable[str] = ()) -> str:
    if item["id"] in junctions:
        return "junction"
    if item.get("type") == "Boundary":
        return "source" if item.get("direction") == "source" else "sink"
    if item.get("kind") == "tank":
        return "tank"
    return "pass"


class Network:
    """Chains of a topology plus the elements and hydraulics shared by the dynamic model and the solver."""

    def __init__(self, topology: Any, params: Params, junctions: Iterable[str] = ()) -> None:
        self.topology = topology
        self.params = params.copy()  # events may change boundaries: never touch the caller's sidecar
        self.junctions = list(junctions)
        self.items: Dict[str, Dict[str, Any]] = {i["id"]: i for i in topology.items}
        self.runs: Dict[str, Dict[str, Any]] = {r["id"]: r for r in topology.runs}
        self.roles = {i: _role(it, self.junctions) for i, it in self.items.items()}
        self.unresolved: List[str] = []
        self.unresolved_nodes: List[Tuple[str, str]] = []
        self.run_k: Dict[str, float] = {}
        self.run_static: Dict[str, float] = {}
        for rid in sorted(self.runs):
            rp = params.nodes.get(rid, {})
            self.run_k[rid] = float(rp["loss_k_s2_m5"]) if "loss_k_s2_m5" in rp \
                else pipe_loss_k(self.runs[rid].get("size_in"))
            self.run_static[rid] = float(rp.get("static_m", 0.0))
        self.tanks: Dict[str, Tank] = {}
        self.pumps: Dict[str, Pump] = {}
        self.valves: Dict[str, Valve] = {}
        self._build_elements()
        self.chains: List[Chain] = []
        self._build_chains()

    def note(self, node: str, text: str) -> None:
        """Record a network the solver cannot resolve at ``node`` (once)."""
        message = f"{node}: {text}"
        if message not in self.unresolved:
            self.unresolved.append(message)
            self.unresolved_nodes.append((node, message))

    # -- elements
    def _build_elements(self) -> None:
        for iid in self.topology.flow_order:
            item, fields = self.items[iid], self.params.nodes.get(iid, {})
            kind = item.get("kind") or ""
            if kind == "tank":
                if not fields:
                    self.note(iid, f"no tank parameters in the sidecar")
                    continue
                strap = [[float(a), float(b)] for a, b in fields["strapping"]] if "strapping" in fields else None
                height = float(fields["height_m"]) if "height_m" in fields else strap[-1][0]
                area = float(fields["area_m2"]) if "area_m2" in fields else (
                    math.pi * float(fields["diameter_m"]) ** 2 / 4.0 if "diameter_m" in fields else 1.0)
                tank = Tank(iid, area, height, overflow_frac=float(fields.get("overflow_frac", 1.0)), strapping=strap)
                tank.volume_m3 = tank.volume_at(float(fields.get("level0_frac", 0.5)) * height)
                self.tanks[iid] = tank
            elif "pump" in kind:
                speed = float(fields.get("speed0_frac", 1.0))
                if "q_rated_m3h" in fields:
                    self.pumps[iid] = PDPump(iid, float(fields["q_rated_m3h"]) / 3600.0, speed_frac=speed)
                elif "h0_m" in fields and "k_s2_m5" in fields:
                    self.pumps[iid] = CentrifugalPump(iid, float(fields["h0_m"]), float(fields["k_s2_m5"]),
                                                      speed_frac=speed)
                else:
                    self.note(iid, f"no pump parameters in the sidecar")
            elif kind.endswith("valve") and "kv_m3h_bar" in fields:
                x0 = float(fields.get("opening0_frac", 1.0))
                self.valves[iid] = Valve(iid, float(fields["kv_m3h_bar"]), fields.get("characteristic", "linear"),
                                         float(fields.get("rangeability", DEFAULT_RANGEABILITY)),
                                         float(fields.get("stroke_s", 0.0)), opening=x0, command=x0)

    def boundary(self, node_id: str) -> Dict[str, Any]:
        """Boundary parameters: ``q_m3h`` (or ``None``), ``head_m`` and ``scalars``."""
        b = self.params.boundaries.get(node_id, {})
        return {"q_m3h": b.get("q_m3h"), "head_m": float(b.get("head_m", 0.0)),
                "scalars": dict(b.get("scalars", {}))}

    # -- chains
    def _utility_pairing(self, node: str, ins: List[str], outs: List[str]) -> Optional[Dict[str, str]]:
        fields = self.params.nodes.get(node, {})
        tgt = fields.get("target")
        util_in = tgt.get("from_utility") if isinstance(tgt, dict) else fields.get("utility_in")
        if util_in not in ins:
            return None
        util_out = fields.get("utility_out")
        if util_out not in outs:
            sinks = [o for o in outs if self.roles.get(self.runs[o]["to"] or "") == "sink"]
            util_out = sinks[0] if len(sinks) == 1 else None
        if util_out is None:
            return None
        return {util_in: util_out, **{i: o for i in ins if i != util_in for o in outs if o != util_out}}

    def _build_chains(self) -> None:
        topo = self.topology
        out_runs: Dict[str, List[str]] = {}
        in_runs: Dict[str, List[str]] = {}
        for r in sorted(topo.runs, key=lambda r: r["id"]):
            if r["from"] is not None:
                out_runs.setdefault(r["from"], []).append(r["id"])
            if r["to"] is not None:
                in_runs.setdefault(r["to"], []).append(r["id"])
        for node in topo.flow_order:
            if self.roles[node] != "pass":
                continue
            ins, outs = in_runs.get(node, []), out_runs.get(node, [])
            if len(outs) > 1 and not (self.items[node].get("kind") == "heat_exchanger" and len(ins) == len(outs)):
                self.note(node, f"split into {len(outs)} branches has no rule")
            if len(ins) > 1 and len(outs) == 1:
                self.note(node, f"{len(ins)} flows merge here and there is no rule for the join")
        counter: Dict[str, int] = {}
        for start in topo.flow_order:
            if self.roles[start] not in ("tank", "source", "junction"):
                continue
            for first in out_runs.get(start, []):
                runs, nodes, cur = [first], [], first
                while True:
                    nxt = self.runs[cur]["to"]
                    if nxt is None:
                        self.note(cur, f"the run ends open")
                        break
                    role = self.roles[nxt]
                    if role in ("tank", "sink", "junction"):
                        n = counter[start] = counter.get(start, 0) + 1
                        self.chains.append(Chain(f"CHAIN:{start}>{nxt}#{n}", start, nxt, runs, nodes))
                        break
                    if role == "source" or nxt in nodes:
                        self.note(nxt, f"the flow loops back or enters a source")
                        break
                    nodes.append(nxt)
                    ins, outs = in_runs.get(nxt, []), out_runs.get(nxt, [])
                    if not outs:
                        self.note(nxt, f"no outlet run")
                        break
                    if len(ins) == 2 and len(outs) == 2 and self.items[nxt].get("kind") == "heat_exchanger":
                        pairing = self._utility_pairing(nxt, ins, outs)
                        if pairing is None:
                            self.note(nxt, f"cannot tell the utility side from the process side")
                            break
                        cur = pairing[cur]
                    elif len(outs) > 1 or len(ins) > 1:
                        break  # reported above, once
                    else:
                        cur = outs[0]
                    runs.append(cur)

    def chains_into(self, node: str) -> List[Chain]:
        """Chains that end at ``node``."""
        return [c for c in self.chains if c.end == node]

    def chains_from(self, node: str) -> List[Chain]:
        """Chains that start at ``node``."""
        return [c for c in self.chains if c.start == node]

    # -- hydraulics
    def usable(self, chain: Chain) -> bool:
        """False when a tank or pump on the chain has no parameters (the chain then carries nothing)."""
        for end in (chain.start, chain.end):
            if self.roles.get(end) == "tank" and end not in self.tanks:
                return False
        return all(not ("pump" in (self.items[n].get("kind") or "")) or n in self.pumps for n in chain.nodes)

    def k_total(self, chain: Chain) -> float:
        """Sum of line loss coefficients along the chain (s2/m5)."""
        return sum(self.run_k[r] for r in chain.runs)

    def static_total(self, chain: Chain) -> float:
        """Sum of static heads (m) along the chain."""
        return sum(self.run_static[r] for r in chain.runs)

    def end_head(self, node: str, level_of: Optional[Dict[str, float]] = None) -> float:
        """Head (m) at a chain end: tank level, or the sink boundary head."""
        if self.roles.get(node) == "tank" and node in self.tanks:
            return level_of[node] if level_of and node in level_of else self.tanks[node].level_m
        if self.roles.get(node) in ("sink", "source"):
            return self.boundary(node)["head_m"]
        return float(self.params.nodes.get(node, {}).get("head_m", 0.0))  # a junction discharges at this head

    def heads(self, chain: Chain, level_of: Optional[Dict[str, float]] = None) -> Tuple[float, float]:
        """Head (m) at the start and at the end of a chain."""
        return self.end_head(chain.start, level_of), self.end_head(chain.end, level_of)

    def blocked(self, chain: Chain) -> bool:
        """True when a closed valve or a stopped pump is in the chain (no flow)."""
        for n in chain.nodes:
            v, p = self.valves.get(n), self.pumps.get(n)
            if (v is not None and v.closed) or (p is not None and not p.active):
                return True
        return not self.usable(chain)

    def residual(self, chain: Chain, q: float, h_start: float, h_end: float, skip: Optional[str] = None) -> float:
        """Head balance at flow ``q`` (m3/s): available minus required (m); decreasing in ``q``. ``skip`` leaves one
        valve or pump out (the solver sizes it from what is left)."""
        h = h_start - h_end - self.static_total(chain) - self.k_total(chain) * q * q
        for n in chain.nodes:
            if n == skip:
                continue
            if n in self.valves:
                h -= self.valves[n].head_loss(q)
            elif isinstance(self.pumps.get(n), CentrifugalPump):
                h += self.pumps[n].head(q)
        return h

    def pd_flow(self, chain: Chain) -> Optional[float]:
        """Flow forced by a positive displacement pump on the chain, else ``None``."""
        flows = [self.pumps[n].flow() for n in chain.nodes if isinstance(self.pumps.get(n), PDPump)]
        return min(flows) if flows else None

    def solve_flow(self, chain: Chain, level_of: Optional[Dict[str, float]] = None) -> float:
        """Flow (m3/s) of one chain: zero when blocked, forced by a PD pump or a fixed source flow, else bisection."""
        if self.blocked(chain):
            return 0.0
        pd = self.pd_flow(chain)
        if pd is not None:
            return pd
        if self.roles.get(chain.start) == "source" and self.boundary(chain.start)["q_m3h"] is not None:
            return float(self.boundary(chain.start)["q_m3h"]) / 3600.0
        h_start, h_end = self.heads(chain, level_of)
        if self.residual(chain, 0.0, h_start, h_end) <= 0.0:
            return 0.0
        lo, hi = 0.0, 1e-4
        while self.residual(chain, hi, h_start, h_end) > 0.0 and hi < MAX_Q_M3S:
            lo, hi = hi, hi * 2.0
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            if self.residual(chain, mid, h_start, h_end) > 0.0:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)


# ------------------------------------------------------------------ dynamic model


@dataclass
class LoopSpec:
    """A control loop of the topology as the model sees it."""

    id: str
    variable: str
    sensor: str
    final: str
    kind: str  # "integrating" for level loops, else "self_regulating"
    sp: Optional[float] = None


@dataclass
class _Sensor:
    id: str
    variable: str
    how: str  # tank_level | chain_flow | chain_scalar | tank_scalar
    target: str  # tank id or chain id
    index: int = 0
    lag: Lag = field(default_factory=Lag)
    transmitter: Optional[Transmitter] = None
    value: float = 0.0
    pct: float = 0.0


@dataclass
class _Exchanger:
    id: str
    scalar: str
    target: Any
    util_run: Optional[str]
    lag: Lag
    effectiveness: float = 1.0
    q_design_m3s: Optional[float] = None


class ProcessModel:
    """Reference dynamic model of a topology. Build with :meth:`from_topology`; drive it with :func:`run`.

    Each step: events, controllers, valve strokes, then the flow of every chain by bisection on Q (a closed valve or
    stopped pump gives zero), then sensors are read and recorded, then tanks, scalars and lags are integrated.
    Networks the solver cannot resolve (a split or join with no rule, an open run) are listed in ``unresolved``.
    """

    def __init__(self, network: Network, dt_s: float = DEFAULT_DT_S) -> None:
        self.net = network
        self.dt_s = float(dt_s)
        self.t_s = 0.0
        self.chain_q: Dict[str, float] = {c.id: 0.0 for c in network.chains}
        self.run_q: Dict[str, float] = {}
        self.sources: Dict[str, Dict[str, Any]] = {i: network.boundary(i) for i in sorted(network.items)
                                                   if network.roles[i] in ("source", "sink")}
        self.sensors: Dict[str, _Sensor] = {}
        self.exchangers: Dict[str, _Exchanger] = {}
        self.loops: Dict[str, LoopSpec] = {}
        self.controllers: Dict[str, Dict[str, Any]] = {}
        self.notes: List[str] = []
        self._stale = True
        self.scalar_names: List[str] = []
        self._profile: Dict[str, Dict[str, List[float]]] = {}
        self._build_exchangers()
        self._build_sensors()
        self._build_loops()
        self._init_state()

    # -- construction
    @classmethod
    def from_topology(cls, topology: Any, params: Params, dt_s: float = DEFAULT_DT_S) -> "ProcessModel":
        """One element per process item; networks that cannot be resolved are listed in ``unresolved``."""
        return cls(Network(topology, params), dt_s)

    @property
    def tanks(self) -> Dict[str, Tank]:
        """Tank elements by node id."""
        return self.net.tanks

    @property
    def pumps(self) -> Dict[str, Pump]:
        """Pump elements by node id."""
        return self.net.pumps

    @property
    def valves(self) -> Dict[str, Valve]:
        """Valve elements by node id."""
        return self.net.valves

    @property
    def unresolved(self) -> List[str]:
        """Networks the model cannot resolve."""
        return self.net.unresolved

    def _build_exchangers(self) -> None:
        names = {n for b in self.sources.values() for n in b["scalars"]}
        for iid in sorted(self.net.items):
            f = self.net.params.nodes.get(iid, {})
            if self.net.items[iid].get("kind") != "heat_exchanger" or "scalar" not in f:
                continue
            tgt = f["target"]
            qd = f.get("utility_q_design_m3h")
            self.exchangers[iid] = _Exchanger(
                iid, f["scalar"], tgt, tgt.get("from_utility") if isinstance(tgt, dict) else None,
                Lag(float(f.get("tau_s", 0.0)), float(f.get("dead_s", 0.0)), dt_s=self.dt_s),
                float(f.get("effectiveness", 1.0)), float(qd) / 3600.0 if qd else None)
            names.add(f["scalar"])
        self.scalar_names = sorted(names)

    def _build_sensors(self) -> None:
        graph = self.net.topology.graph
        loop_sensors = {s for lp in self.net.topology.loops if lp.get("loop_type") == "control"
                        for s in lp.get("sensors", [])}
        attach = {a["id"]: a for a in self.net.topology.attachments if a["kind"] == "instrument"}
        where = {n: (c.id, j) for c in reversed(self.net.chains) for j, n in enumerate(c.nodes)}
        for iid in sorted(self.net.items) + sorted(a for a in attach if a not in self.net.items):
            node = self.net.items.get(iid) or {"id": iid, "type": "Instrument"}
            if node.get("type") != "Instrument" and iid not in attach:
                continue
            if iid not in self.net.params.nodes and iid not in loop_sensors:
                continue
            gnode = graph.node(iid) if graph is not None else None
            variable = ((gnode or {}).get("attributes") or {}).get("variable") or "unknown"
            a = attach.get(iid)
            sensor: Optional[_Sensor] = None
            if a is not None and a["target_kind"] == "item" and a["target"] in self.net.tanks:
                sensor = _Sensor(iid, variable, "tank_level" if variable == "level" else "tank_scalar", a["target"])
            elif iid in where and variable == "flow":
                sensor = _Sensor(iid, variable, "chain_flow", where[iid][0])
            elif iid in where and variable != "unknown":
                sensor = _Sensor(iid, variable, "chain_scalar", where[iid][0], index=where[iid][1] + 1)
            if sensor is None or (sensor.how in ("tank_scalar", "chain_scalar") and variable not in self.scalar_names):
                self.notes.append(f"{iid}: {variable} measurement is not modelled")
                continue
            f = self.net.params.nodes.get(iid, {})
            sensor.lag = Lag(float(f.get("tau_s", 0.0)), float(f.get("dead_s", 0.0)), f.get("curve"), dt_s=self.dt_s)
            if "eng_lo" in f:
                sensor.transmitter = Transmitter(iid, float(f["eng_lo"]), float(f["eng_hi"]))
            self.sensors[iid] = sensor

    def _build_loops(self) -> None:
        for lp in self.net.topology.loops:
            if lp.get("loop_type") != "control" or not lp.get("sensors") or not lp.get("final_elements"):
                continue
            sensor, final = lp["sensors"][0], lp["final_elements"][0]
            if sensor not in self.sensors or final not in self.valves and final not in self.pumps:
                self.notes.append(f"{lp['id']}: sensor or final element is not modelled")
                continue
            variable = lp.get("variable") or "unknown"
            sp = self.net.params.loops.get(lp["id"], {}).get("sp")
            self.loops[lp["id"]] = LoopSpec(lp["id"], variable, sensor, final,
                                            "integrating" if variable == "level" else "self_regulating",
                                            None if sp is None else float(sp))

    def _init_state(self) -> None:
        self._evaluate()
        for _ in range(2):  # two passes in flow order settle the scalars of chained tanks
            self._profiles()
            self._init_tank_scalars()
        self._profiles()
        self._update_sensors()
        self._stale = False

    # -- flows and scalars
    def _evaluate(self) -> None:
        net = self.net
        for c in net.chains:
            self.chain_q[c.id] = net.solve_flow(c)
        for tid in net.topology.flow_order:  # an empty tank cannot give more than it receives plus what it holds
            tank = net.tanks.get(tid)
            if tank is None:
                continue
            q_in = sum(self.chain_q[c.id] for c in net.chains_into(tid))
            outs = net.chains_from(tid)
            q_out = sum(self.chain_q[c.id] for c in outs)
            if q_out > 0.0 and tank.volume_m3 + (q_in - q_out) * self.dt_s < 0.0:
                allowed = max(0.0, q_in + tank.volume_m3 / self.dt_s)
                for c in outs:
                    self.chain_q[c.id] *= allowed / q_out
        self.run_q = {r: 0.0 for r in sorted(net.runs)}
        for c in net.chains:
            for r in c.runs:
                self.run_q[r] = self.chain_q[c.id]
        self._profiles()

    def _profiles(self) -> None:
        for name in self.scalar_names:
            self._profile[name] = {c.id: self._chain_scalars(c, name) for c in self.net.chains}

    def _start_scalar(self, chain: Chain, name: str) -> Optional[float]:
        if chain.start in self.net.tanks:
            return self.net.tanks[chain.start].scalars.get(name)
        return self.sources.get(chain.start, {}).get("scalars", {}).get(name)

    def _chain_scalars(self, chain: Chain, name: str) -> List[float]:
        """Scalar value at the start and after each pass-through node (``nan`` where it is unknown)."""
        v = self._start_scalar(chain, name)
        out = [math.nan if v is None else v]
        for n in chain.nodes:
            ex = self.exchangers.get(n)
            if ex is not None and ex.scalar == name and not (ex.util_run in chain.runs):
                v = ex.lag.y if ex.lag.y is not None else self._exchanger_target(ex, chain, out[-1])
            out.append(math.nan if v is None else v)
        return out

    def _utility_chain(self, ex: _Exchanger) -> Optional[Chain]:
        return next((c for c in self.net.chains if ex.util_run in c.runs), None)

    def _exchanger_target(self, ex: _Exchanger, chain: Chain, t_in: float) -> float:
        if not isinstance(ex.target, dict):
            return float(ex.target)
        uc = self._utility_chain(ex)
        if uc is None or math.isnan(t_in):
            return t_in
        t_util = self._start_scalar(uc, ex.scalar)
        if t_util is None:
            return t_in
        eff = ex.effectiveness
        if ex.q_design_m3s:
            eff *= min(1.0, self.chain_q[uc.id] / ex.q_design_m3s)
        return t_in + eff * (t_util - t_in)

    def _init_tank_scalars(self) -> None:
        for tid in self.net.topology.flow_order:
            tank = self.net.tanks.get(tid)
            if tank is None:
                continue
            for name in self.scalar_names:
                num = den = 0.0
                for c in self.net.chains_into(tid):
                    v = self._chain_scalars(c, name)[-1]
                    q = self.chain_q[c.id]
                    if q > 0.0 and not math.isnan(v):
                        num, den = num + q * v, den + q
                if den > 0.0:
                    tank.scalars[name] = num / den

    def _raw(self, s: _Sensor) -> float:
        if s.how == "tank_level":
            return self.net.tanks[s.target].level_m
        if s.how == "tank_scalar":
            return self.net.tanks[s.target].scalars.get(s.variable, 0.0)
        chain = next(c for c in self.net.chains if c.id == s.target)
        if s.how == "chain_flow":
            return self.chain_q[chain.id] * 3600.0
        v = self._profile[s.variable][chain.id][s.index]
        return 0.0 if math.isnan(v) else v

    def _update_sensors(self) -> None:
        for s in self.sensors.values():
            y = s.lag.step(self._raw(s), self.dt_s)
            s.value = s.transmitter.value(y) if s.transmitter else y
            s.pct = s.transmitter.pct(y) if s.transmitter else 0.0

    # -- control and events
    def attach_pi(self, loop_id: str, pi: PI, sp: Optional[float] = None) -> None:
        """Close a loop with a reference :class:`PI` (offline checks only); starts bumpless at the current output."""
        spec = self.loops[loop_id]
        el = self.valves.get(spec.final) or self.pumps[spec.final]
        pi.out = (el.opening if isinstance(el, Valve) else el.speed_frac) * 100.0
        pi._e_prev = None
        pi.dt_s = self.dt_s
        self.controllers[loop_id] = {"pi": pi, "sp": spec.sp if sp is None else float(sp)}

    def apply_event(self, node_id: str, field_name: str, value: Any) -> None:
        """Apply one scripted change (pump ``running`` / ``speed_frac``, valve ``opening_frac``, boundary ``q_m3h``
        / ``head_m``, loop ``sp``); raises ``ValueError`` for an unknown node or field."""
        net = self.net
        if node_id in net.pumps and field_name == "running":
            net.pumps[node_id].running = bool(value)
        elif node_id in net.pumps and field_name == "speed_frac":
            net.pumps[node_id].speed_frac = max(0.0, float(value))
        elif node_id in net.valves and field_name == "opening_frac":
            net.valves[node_id].command = clamp(float(value), 0.0, 1.0)
        elif node_id in self.sources and (field_name == "head_m" and value is not None
                                          or field_name == "q_m3h"):
            self.sources[node_id][field_name] = None if value is None else float(value)
            self.net.params.boundaries.setdefault(node_id, {})[field_name] = self.sources[node_id][field_name]
        elif node_id in self.loops and field_name == "sp":
            self.loops[node_id].sp = float(value)
            if node_id in self.controllers:
                self.controllers[node_id]["sp"] = float(value)
        else:
            raise ValueError(f"event {node_id}.{field_name}: no such node or field")
        self._stale = True

    def _control(self) -> None:
        for lid in sorted(self.controllers):
            c, spec = self.controllers[lid], self.loops[lid]
            if c["sp"] is None:
                continue
            out = c["pi"].step(c["sp"], self.sensors[spec.sensor].value)
            if spec.final in self.valves:
                self.valves[spec.final].command = out / 100.0
            else:
                self.pumps[spec.final].speed_frac = out / 100.0

    # -- stepping
    def snapshot(self) -> Dict[str, float]:
        """Current value of every signal, keyed ``<node_id>.<signal>`` (units in the signal name)."""
        net, s = self.net, {}
        for tid in sorted(net.tanks):
            t = net.tanks[tid]
            s[f"{tid}.level_m"], s[f"{tid}.volume_m3"] = t.level_m, t.volume_m3
            s[f"{tid}.overflowing"], s[f"{tid}.dry"] = float(t.overflowing), float(t.dry)
            for name in sorted(t.scalars):
                s[f"{tid}.{name}"] = t.scalars[name]
        for vid in sorted(net.valves):
            s[f"{vid}.opening_frac"] = net.valves[vid].opening
        for pid in sorted(net.pumps):
            p = net.pumps[pid]
            c = next((c for c in net.chains if pid in c.nodes), None)
            q = self.chain_q[c.id] if c is not None else 0.0
            s[f"{pid}.speed_frac"], s[f"{pid}.running"] = p.speed_frac, float(p.running)
            s[f"{pid}.flow_m3h"] = q * 3600.0
            s[f"{pid}.head_m"] = p.head(q) if isinstance(p, CentrifugalPump) and q > 0 else 0.0
        for rid in sorted(self.run_q):
            s[f"{rid}.flow_m3h"] = self.run_q[rid] * 3600.0
        for iid in sorted(self.sensors):
            s[f"{iid}.value"], s[f"{iid}.pct"] = self.sensors[iid].value, self.sensors[iid].pct
        for lid in sorted(self.controllers):
            c = self.controllers[lid]
            s[f"{lid}.sp"], s[f"{lid}.pv"] = c["sp"], self.sensors[self.loops[lid].sensor].value
            s[f"{lid}.out"] = c["pi"].out
        return s

    def prepare(self) -> None:
        """Flows and sensors for the current time (before sampling); skipped when nothing changed since."""
        if self._stale:
            self._evaluate()
            self._update_sensors()
            self._stale = False

    def advance(self) -> None:
        """Controllers, valve strokes, then integrate tanks, scalars and exchanger lags by one step."""
        net, dt = self.net, self.dt_s
        self._control()
        for v in net.valves.values():
            v.step(dt)
        for ex in self.exchangers.values():
            for c in net.chains:
                if ex.id in c.nodes and ex.util_run not in c.runs and self.chain_q[c.id] > 0.0:
                    j = c.nodes.index(ex.id)
                    t_in = self._profile[ex.scalar][c.id][j]
                    if not math.isnan(t_in):
                        ex.lag.step(self._exchanger_target(ex, c, t_in), dt)
        updates = {}
        for tid, tank in net.tanks.items():
            q_in = sum(self.chain_q[c.id] for c in net.chains_into(tid))
            q_out = sum(self.chain_q[c.id] for c in net.chains_from(tid))
            sc = {name: sum(self.chain_q[c.id] * self._profile[name][c.id][-1] for c in net.chains_into(tid)
                            if not math.isnan(self._profile[name][c.id][-1])) for name in self.scalar_names}
            updates[tid] = (q_in, q_out, sc)
        for tid in sorted(updates):
            q_in, q_out, sc = updates[tid]
            net.tanks[tid].step(dt, q_in, q_out, sc)
        self.t_s += dt
        self._stale = True


def run(model: ProcessModel, seconds: float, events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, List[float]]:
    """Run ``seconds`` of model time with scripted ``events`` (``{t_s, node_id, field, value}``, ``t_s`` from the
    start of this call). Returns a column-per-signal series ``{"t_s": [...], "<node_id>.<signal>": [...]}`` with a
    sample at every step including ``t_s = 0``. Raises ``ValueError`` for an event naming no node or field."""
    probe = copy.deepcopy(model) if events else None
    pending = sorted(enumerate(events or []), key=lambda p: (float(p[1]["t_s"]), p[0]))
    for _i, ev in pending:  # validate everything first, on a copy, so a bad event changes nothing
        probe.apply_event(ev["node_id"], ev["field"], ev["value"])
    steps = int(round(seconds / model.dt_s))
    series: Dict[str, List[float]] = {"t_s": []}
    t0 = model.t_s
    k = 0
    for step in range(steps + 1):
        t_rel = step * model.dt_s
        while k < len(pending) and float(pending[k][1]["t_s"]) <= t_rel + 1e-9:
            ev = pending[k][1]
            model.apply_event(ev["node_id"], ev["field"], ev["value"])
            k += 1
        model.prepare()
        series["t_s"].append(round(model.t_s - t0, 9))
        for key, val in model.snapshot().items():
            series.setdefault(key, []).append(val)
        if step < steps:
            model.advance()
    return series
