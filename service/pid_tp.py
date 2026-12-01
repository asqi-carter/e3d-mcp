"""Tanks and Pipes parts source for ``e3d_pid`` (PRD 0020 task A, pure, standard library only).

:class:`TanksAndPipes` (registry name ``tanks_and_pipes``) implements the 0018 :class:`service.pid_parts.PartsSource`
protocol. It maps graph nodes to items of the Emulate3D Tanks and Pipes catalog (``TanksAndPipesCatalog``) and holds
a :class:`service.pid_parts.PrimitiveKit` that serves every node it has no catalog item for (the fallback).

Nothing here calls out to a service or the network: every function is deterministic and returns plain data. Numbers that go to
Tanks and Pipes are SI only (m, m3/s, Pa, fractions 0-1, s); display units (percent, psi, m3/h) never appear in a
write (``SI_UNITS`` lists the units a write may name).

What the layout sees. ``classify``, ``footprint``, ``port`` and ``parts`` of a catalog node come from the primitive
kit (a stand-in the push step drops for catalog nodes), so the layout, the unmapped list and the node table behave as
with ``parts_source="primitive"``. ``parts`` also remembers each node view it was given (by part name), which is how
:meth:`TanksAndPipes.size_writes` and :meth:`TanksAndPipes.duty_writes` know the catalog item of a layout node; call
them on a layout built with this same source instance, or pass ``topology`` explicitly.

Module level (pure, no instance needed): :func:`catalog_item`, :func:`connection_plan`, :func:`allowed_connectors`,
:func:`start_sequence`, :func:`signal_property`, :func:`signal_scale`.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from service import guard, parts as parts_mod, pid_parts
from service.errors import E3DError
from service.process import G

NAME = "tanks_and_pipes"
CATALOG_NAME = "TanksAndPipesCatalog"

TANK = "Tank with Level Sensor"
SQUARE_TANK = "Square Tank"
MIXER = "Mixer with Level Sensor"
FLOW_SOURCE = "Flow Source"
PRESSURE_SOURCE = "Pressure Source"
CENTRIFUGAL_VFD = "Centrifugal Pump - Variable Speed Motor"
CENTRIFUGAL_MAINTAINED = "Centrifugal Pump - Maintained Motor"
PD_VFD = "Positive Displacement Pump - Variable Speed Motor"
PD_MAINTAINED = "Positive Displacement Pump - Maintained Motor"
CONTROL_VALVE = "Control Valve"
ONE_WAY_VALVE = "One Way Valve"
VALVE = "Valve"
DEFAULT_OPEN_VALVE = "Default Open Valve"
FLOW_METER = "Flow Meter"

#: Every catalog item this source places, in table order.
CATALOG_ITEMS: Tuple[str, ...] = (
    TANK, SQUARE_TANK, MIXER, FLOW_SOURCE, PRESSURE_SOURCE, CENTRIFUGAL_VFD, CENTRIFUGAL_MAINTAINED, PD_VFD,
    PD_MAINTAINED, CONTROL_VALVE, ONE_WAY_VALVE, VALVE, DEFAULT_OPEN_VALVE, FLOW_METER)
CONNECTABLE_ITEMS = frozenset({TANK, SQUARE_TANK, MIXER, FLOW_SOURCE, PRESSURE_SOURCE})
INLINE_ITEMS = frozenset({CENTRIFUGAL_VFD, CENTRIFUGAL_MAINTAINED, PD_VFD, PD_MAINTAINED, CONTROL_VALVE,
                          ONE_WAY_VALVE, VALVE, DEFAULT_OPEN_VALVE, FLOW_METER})
_CENTRIFUGAL_ITEMS = frozenset({CENTRIFUGAL_VFD, CENTRIFUGAL_MAINTAINED})
_PD_ITEMS = frozenset({PD_VFD, PD_MAINTAINED})
_ROUND_TANK_ITEMS = frozenset({TANK, MIXER})
_VALVE_ITEMS = frozenset({CONTROL_VALVE, ONE_WAY_VALVE, VALVE, DEFAULT_OPEN_VALVE})

FALLBACK = "fallback"

#: Units a write to Tanks and Pipes may name (SI only).
SI_UNITS = frozenset({"m", "m3/s", "Pa", "fraction", "s"})

#: Kinds that become a Square Tank / a Mixer / a Tank (all round vessel kinds of the 0018 kit not listed here).
_SQUARE_KINDS = frozenset({"reactor", "basin", "pit", "channel"})
_MIXER_KINDS = frozenset({"agitated_tank", "mixer"})
_VESSEL_LIKE = frozenset(pid_parts.VESSEL_KINDS) | _SQUARE_KINDS | _MIXER_KINDS
_RECT_SHAPES = frozenset({"rectangular", "rectangle", "rect", "square", "box"})
_CENTRIFUGAL_KINDS = frozenset({"pump", "centrifugal_pump", "slurry_pump", "sump_pump"})
_PD_KINDS = frozenset({"positive_displacement_pump", "metering_pump", "progressive_cavity_pump"})
_VFD_WORDS = ("vfd", "vsd", "variable_speed", "variable_frequency", "frequency_drive", "inverter")

#: Kit stand-in kind of the kinds the 0018 kit does not know.
_KIT_KIND = {"basin": "tank", "pit": "tank", "channel": "tank", "mixer": "agitated_tank",
             "progressive_cavity_pump": "positive_displacement_pump"}

#: Default size (m) of the Square Tank that stands in for a sink.
SINK_WIDTH_M = 20.0
SINK_DEPTH_M = 20.0
SINK_HEIGHT_M = 2.5
#: Relative tolerance between ``area_m2`` and ``width_m * depth_m``.
AREA_TOLERANCE = 0.01
#: Default mount fraction of a pump (nearest its suction).
PUMP_MOUNT_FRACTION = 0.1
PUMP_MOUNT_STEP = 0.05
#: Connector rule: a side connector faces the other part when its normal's dot product with the direction exceeds this.
FACING_DOT = 0.5

_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_M3H_RE = re.compile(rf"^\s*({_NUM})\s*m(?:3|³)\s*/\s*h(?:r)?\s*$", re.IGNORECASE)

#: Sidecar fields that are consumed by another step (solver, duty, start, bind, script layer), so they are not
#: "unmapped" in :meth:`TanksAndPipes.size_writes`.
_ELSEWHERE_PUMP = frozenset({"h0_m", "k_s2_m5", "speed0_frac", "q_design_m3h", "q_rated_m3h"})
_ELSEWHERE_VALVE = frozenset({"kv_m3h_bar", "characteristic", "rangeability", "opening0_frac"})
_ELSEWHERE_METER = frozenset({"tau_s", "dead_s", "eng_lo", "eng_hi", "curve"})
_ELSEWHERE_BOUNDARY = frozenset({"source", "sink", "scalars"})


# ------------------------------------------------------------------ small helpers


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _norm(text: Any) -> str:
    return re.sub(r"[\s\-]+", "_", text.strip().lower()) if isinstance(text, str) else ""


def _attrs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    a = node.get("attributes")
    return a if isinstance(a, Mapping) else {}


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _si(v: float) -> float:
    return round(float(v), 12)


def _fields(params: Any, node_id: str) -> Dict[str, Any]:
    """The sidecar fields of a node: its ``nodes`` entry, overlaid by its ``boundaries`` entry."""
    out: Dict[str, Any] = {}
    if params is None:
        return out
    for section in ("nodes", "boundaries"):
        entry = getattr(params, section, {}).get(node_id)
        if isinstance(entry, Mapping):
            out.update(entry)
    return out


def _density(params: Any) -> float:
    fluid = getattr(params, "fluid", None) or {}
    d = fluid.get("density_kg_m3", 1000.0)
    return float(d) if _num(d) and d > 0 else 1000.0


def _is_inline(node: Mapping[str, Any]) -> bool:
    return node.get("inline") is True or _attrs(node).get("inline") is True


def _vfd(node: Mapping[str, Any]) -> bool:
    driver = _norm(_attrs(node).get("driver"))
    return bool(driver) and any(w in driver for w in _VFD_WORDS)


def _has_actuator(node: Mapping[str, Any]) -> bool:
    act = _attrs(node).get("actuator")
    return isinstance(act, str) and _norm(act) not in pid_parts._NO_ACTUATOR  # noqa: SLF001


def _boundary_direction(node: Mapping[str, Any], fields: Mapping[str, Any]) -> str:
    for v in (_attrs(node).get("direction"), node.get("kind")):
        if _norm(v) in ("source", "sink"):
            return _norm(v)
    if fields.get("source") is True:
        return "source"
    if fields.get("sink") is True:
        return "sink"
    return ""


# ------------------------------------------------------------------ catalog mapping (PRD 0020 item 2)


def catalog_item(node: Mapping[str, Any], params: Any = None) -> Optional[str]:
    """Return the catalog item name of ``node``, or ``None`` when the primitive kit draws it (fallback).

    ``params`` (a ``process.Params``) decides a source boundary: ``Pressure Source`` when its sidecar has ``head_m``
    and no ``q_m3h``, else ``Flow Source``.
    """
    ntype, kind = node.get("type"), pid_parts._kind(node)  # noqa: SLF001
    if ntype == "Equipment":
        if kind in _VESSEL_LIKE:
            rect = _norm(_attrs(node).get("shape")) in _RECT_SHAPES
            if kind in _SQUARE_KINDS or rect:
                return SQUARE_TANK
            return MIXER if kind in _MIXER_KINDS else TANK
        if kind in _CENTRIFUGAL_KINDS:
            return CENTRIFUGAL_VFD if _vfd(node) else CENTRIFUGAL_MAINTAINED
        if kind in _PD_KINDS:
            return PD_VFD if _vfd(node) else PD_MAINTAINED
        return None
    if ntype == "Component":
        if kind == "control_valve":
            return CONTROL_VALVE
        if kind == "check_valve":
            return ONE_WAY_VALVE
        if kind.endswith(pid_parts.VALVE_SUFFIX) and kind != pid_parts.VALVE_SUFFIX:
            return VALVE if _has_actuator(node) else DEFAULT_OPEN_VALVE
        return None
    if ntype == "Instrument":
        if _is_inline(node) and _norm(_attrs(node).get("variable")) == "flow":
            return FLOW_METER
        return None
    if ntype == "Boundary":
        fields = _fields(params, node.get("id", ""))
        direction = _boundary_direction(node, fields)
        if direction == "sink":
            return SQUARE_TANK
        if direction == "source":
            if "q_m3h" not in fields and fields.get("head_m") is not None:
                return PRESSURE_SOURCE
            return FLOW_SOURCE
    return None


def _kit_view(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """The node as the primitive kit should see it (kinds the kit does not know map to their nearest kit kind)."""
    kind = pid_parts._kind(node)  # noqa: SLF001
    if node.get("type") == "Equipment" and kind in _KIT_KIND and catalog_item(node) is not None:
        return {**node, "kind": _KIT_KIND[kind]}
    return node


# ------------------------------------------------------------------ signals (PRD 0020 item 8)

_TANK_SIGNALS = {"pv": "Fill"}
_METER_SIGNALS = {"pv": "Flow"}
_PUMP_SIGNALS = {"run": "Start", "run_fb": "IsRunning", "speed": "Speed"}
_VALVE_SIGNALS = {"cmd": "Energised", "open_fb": "IsOpen", "closed_fb": "IsClosed"}
_CONTROL_VALVE_SIGNALS = {**_VALVE_SIGNALS, "out": "VariableInput"}
_SIGNAL_DIRECTION = {"pv": "to_plc", "sw": "to_plc", "run_fb": "to_plc", "open_fb": "to_plc", "closed_fb": "to_plc",
                     "cmd": "from_plc", "out": "from_plc", "run": "from_plc", "speed": "from_plc"}
_PERCENT_UNITS = frozenset({"%", "percent", "pct", "per_cent"})


def signal_property(node: Mapping[str, Any], signal: str) -> str:
    """Return the property a signal binds to on a catalog part; any other part (and signal) as the primitive kit."""
    item = catalog_item(node)
    table: Mapping[str, str] = {}
    if item in _ROUND_TANK_ITEMS or item == SQUARE_TANK:
        table = _TANK_SIGNALS
    elif item == FLOW_METER:
        table = _METER_SIGNALS
    elif item in _CENTRIFUGAL_ITEMS or item in _PD_ITEMS:
        table = _PUMP_SIGNALS
    elif item == CONTROL_VALVE:
        table = _CONTROL_VALVE_SIGNALS
    elif item == VALVE:
        table = _VALVE_SIGNALS
    if signal in table:
        return table[signal]
    if signal not in pid_parts.SIGNAL_PROPERTIES:
        raise _invalid(f"unknown signal {signal!r}; known signals: {', '.join(pid_parts.SIGNAL_PROPERTIES)}.")
    return pid_parts.SIGNAL_PROPERTIES[signal]


def _is_percent(row: Mapping[str, Any]) -> bool:
    units = _norm(row.get("units"))
    if units in _PERCENT_UNITS:
        return True
    return not units and row.get("eng_lo") == 0 and row.get("eng_hi") == 100 and _num(row.get("eng_lo"))


def _is_m3h(row: Mapping[str, Any]) -> bool:
    return _norm(row.get("units")).replace("³", "3") in ("m3/h", "m3/hr", "m3_h", "m3h")


def _rated_flow_m3s(node: Mapping[str, Any], row: Mapping[str, Any], q_rated_m3s: Optional[float]) -> Optional[float]:
    for v in (q_rated_m3s, row.get("q_rated_m3s")):
        if _num(v) and v > 0:
            return float(v)
    rated = _attrs(node).get("rated_flow")
    m = _M3H_RE.match(rated) if isinstance(rated, str) else None
    if m and float(m.group(1)) > 0:
        return float(m.group(1)) / 3600.0
    return None


#: PRD 0021 (E18): the least ``TargetFlow`` (m3/s) the speed mirror writes; a pump whose ``TargetFlow`` is exactly 0
#: does not start in Tanks and Pipes, so a speed of 0 % still asks for this much.
TARGET_FLOW_FLOOR_M3S = 1e-7


def signal_scale(node: Mapping[str, Any], signal: str, row: Mapping[str, Any],
                 q_rated_m3s: Optional[float] = None) -> Dict[str, Any]:
    """Return how a bind-plan ``row`` (``units``, ``eng_lo``, ``eng_hi``) is scaled to the native property.

    Result: ``{scale, offset, mirror, native_unit, property, native_property, direction, copy}``. ``scale`` is the
    factor applied to the value as it moves in ``direction`` (``to_plc`` or ``from_plc``): ``Fill`` and
    ``VariableInput`` are natively 0-1, so a percent row gives 100 towards the PLC and 0.01 from it; ``Flow`` is m3/s,
    so a row in m3/h gives 3600 and 1/3600; a ``speed`` row in percent gives ``TargetFlow = Speed * 0.01 *
    q_rated_m3s + offset`` (``offset`` is ``TARGET_FLOW_FLOOR_M3S``, PRD 0021; the rated flow comes from ``q_rated_m3s``, ``row['q_rated_m3s']`` or the node's
    ``attributes.rated_flow``; none of them is ``invalid_value``, nothing is guessed). Anything else is scale 1 with no
    mirror. ``mirror`` is the custom property the bind targets (``<Property>_PLC``, or ``Speed``) and ``copy`` the
    ``{from, to}`` the script layer copies, both ``None`` without a mirror.
    """
    prop = signal_property(node, signal)
    direction = _SIGNAL_DIRECTION.get(signal, "to_plc")
    out: Dict[str, Any] = {"scale": 1.0, "offset": 0.0, "mirror": None, "native_unit": _native_unit(prop),
                           "property": prop, "native_property": prop, "direction": direction, "copy": None}
    if signal == "speed" and prop == "Speed":
        if not _is_percent(row):
            return out
        rated = _rated_flow_m3s(node, row, q_rated_m3s)
        if rated is None:
            raise _invalid(f"the speed mirror of {node.get('id', '?')!r} needs the rated flow (q_rated_m3s or "
                           "attributes.rated_flow in m3/h).")
        out.update(scale=_si(0.01 * rated), offset=TARGET_FLOW_FLOOR_M3S, mirror="Speed", native_unit="m3/s", native_property="TargetFlow",
                   copy={"from": "Speed", "to": "TargetFlow"})
        return out
    factor = 1.0
    if prop in ("Fill", "VariableInput") and _is_percent(row):
        factor = 100.0 if direction == "to_plc" else 0.01
    elif prop == "Flow" and _is_m3h(row):
        factor = 3600.0 if direction == "to_plc" else 1.0 / 3600.0
    if factor != 1.0:
        mirror = f"{prop}_PLC"
        out.update(scale=factor, mirror=mirror,
                   copy={"from": prop, "to": mirror} if direction == "to_plc" else {"from": mirror, "to": prop})
    return out


def _native_unit(prop: str) -> str:
    if prop in ("Fill", "VariableInput"):
        return "fraction"
    if prop in ("Flow", "TargetFlow"):
        return "m3/s"
    return ""


# ------------------------------------------------------------------ connector rules (PRD 0020 item 6)


def _vec(v: Any) -> Optional[Tuple[float, float, float]]:
    if isinstance(v, (list, tuple)) and len(v) == 3 and all(_num(x) for x in v):
        return (float(v[0]), float(v[1]), float(v[2]))
    return None


def _unit(v: Tuple[float, float, float]) -> Optional[Tuple[float, float, float]]:
    n = math.sqrt(sum(c * c for c in v))
    return None if n < 1e-12 else (v[0] / n, v[1] / n, v[2] / n)


def _dot(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _side(conn: Mapping[str, Any]) -> str:
    """``top``, ``bottom`` or ``side`` of a connector: by name, else by the vertical component of its normal."""
    name = _norm(conn.get("name"))
    if name in ("top", "bottom"):
        return name
    if name in ("north", "south", "east", "west"):
        return "side"
    n = _vec(conn.get("world_normal"))
    u = _unit(n) if n else None
    if u and u[1] > 0.9:
        return "top"
    if u and u[1] < -0.9:
        return "bottom"
    return "side"


def allowed_connectors(role: str, part_center: Sequence[float], connectors: Sequence[Mapping[str, Any]],
                       other_center: Sequence[float], part: str = "") -> List[str]:
    """Return the connector names a pipe may use on one part (PRD 0020 connector rules).

    ``role`` is ``outlet`` (``Bottom`` first, then the side connectors facing the other part, nearest first; never
    ``Top``) or ``inlet`` (``Top`` first, then the sides facing the other part, nearest first; ``Bottom`` last and
    only when the other part is below). A side faces the other part when the dot product of its unit normal and the
    unit direction to the other part exceeds 0.5. Connected connectors are removed; ties are broken by name. An
    empty result is ``invalid_value`` naming ``part``. ``connectors`` is the ``e3db_tp conns`` shape.
    """
    if role not in ("outlet", "inlet"):
        raise _invalid(f"role must be 'outlet' or 'inlet', got {role!r}.")
    here, there = _vec(part_center), _vec(other_center)
    if here is None or there is None:
        raise _invalid(f"part_center and other_center must be three finite numbers, got {part_center!r}, "
                       f"{other_center!r}.")
    where = part or f"the part at {list(here)}"
    direction = _unit((there[0] - here[0], there[1] - here[1], there[2] - here[2]))
    free = [c for c in connectors if isinstance(c, Mapping) and isinstance(c.get("name"), str)
            and not c.get("connected_to")]

    def facing(c: Mapping[str, Any]) -> bool:
        n = _vec(c.get("world_normal"))
        u = _unit(n) if n else None
        return bool(u and direction and _dot(u, direction) > FACING_DOT)

    def distance(c: Mapping[str, Any]) -> Tuple[float, str]:
        centre = _vec(c.get("world_center")) or here
        return (round(math.dist(centre, there), 9), c["name"])

    sides = sorted((c for c in free if _side(c) == "side" and facing(c)), key=distance)
    tops = sorted((c["name"] for c in free if _side(c) == "top"))
    bottoms = sorted((c["name"] for c in free if _side(c) == "bottom"))
    names: List[str] = []
    if role == "outlet":
        names = bottoms + [c["name"] for c in sides]
    else:
        below = bool(direction and direction[1] < -FACING_DOT)
        names = tops + [c["name"] for c in sides] + (bottoms if below else [])
    if not names:
        raise _invalid(f"no free connector on {where} may be used as {role}: every connector facing the other part "
                       f"is connected or none exists.", hint="Free a connector or move the part.")
    return names


# ------------------------------------------------------------------ connection plan (PRD 0020 item 5)


def _mount_fractions(is_pump: Sequence[bool]) -> List[float]:
    """Fractions in ``(0, 1)`` for the inline parts of one connection, given in flow order.

    Without a pump the parts are spread evenly (``i / (n + 1)``). A pump takes the lowest slot nearest its suction
    (``PUMP_MOUNT_FRACTION``, then ``PUMP_MOUNT_STEP`` further for each further pump) and the others are spread
    evenly in flow order over what remains above the highest pump fraction.
    """
    pumps = [i for i, p in enumerate(is_pump) if p]
    others = [i for i, p in enumerate(is_pump) if not p]
    out = [0.0] * len(is_pump)
    low = 0.0
    for j, i in enumerate(pumps):
        out[i] = PUMP_MOUNT_FRACTION + j * PUMP_MOUNT_STEP
        low = out[i]
    for j, i in enumerate(others):
        out[i] = low + (1.0 - low) * (j + 1) / (len(others) + 1)
    return [round(f, 6) for f in out]


def connection_plan(topology: Any, layout: Any, params: Any = None) -> Dict[str, Any]:
    """Return ``{connections, unconnectable}`` for the runs of ``topology``.

    A connection joins two connectable parts (tanks, mixers, sources, sinks); the inline parts between them (pumps,
    valves, flow meters), in flow order, become its ``mounts`` ``[{node_id, visual, fraction}]``. Primitive-fallback
    fittings, in-line instruments and off-page connectors in between are passed over (``passed_over``). A chain that
    cannot be resolved to two connectable parts (it ends open, ends at a fallback part, branches or merges at an
    inline part) is listed in ``unconnectable`` with a sentence; nothing is guessed. Every run is in exactly one
    connection or one ``unconnectable`` entry. Each connection has ``from``, ``to`` (layout visual names),
    ``from_id``, ``to_id``, ``role`` (``{from: outlet, to: inlet}``), ``run_ids``, ``off_page``, ``mounts``.
    """
    graph = getattr(topology, "graph", None)
    if graph is None:
        raise _invalid("the topology carries no graph; build it with pid_graph.topology(graph).")
    inline_instruments = {i["id"] for i in topology.items if i.get("type") == "Instrument"}
    roles: Dict[str, str] = {}
    items: Dict[str, Optional[str]] = {}
    visuals: Dict[str, str] = {}

    def info(nid: str) -> str:
        if nid in roles:
            return roles[nid]
        node = dict(graph.node(nid) or {})
        if nid in inline_instruments:
            node["inline"] = True
        item = catalog_item(node, params)
        items[nid] = item
        if item in CONNECTABLE_ITEMS:
            roles[nid] = "connect"
        elif item in INLINE_ITEMS:
            roles[nid] = "mount"
        elif node.get("type") in ("Component", "Instrument", "OffPageConnector"):
            roles[nid] = "pass"
        else:
            roles[nid] = "end"
        entry = getattr(layout, "nodes", {}).get(nid)
        if not isinstance(entry, Mapping) or not entry.get("visual"):
            raise _invalid(f"node {nid!r} is not in the layout.")
        visuals[nid] = entry["visual"]
        return roles[nid]

    runs = list(topology.runs)
    outs: Dict[str, List[Dict[str, Any]]] = {}
    ins: Dict[str, int] = {}
    for r in runs:
        if r.get("from") is not None:
            outs.setdefault(r["from"], []).append(r)
        if r.get("to") is not None:
            ins[r["to"]] = ins.get(r["to"], 0) + 1

    connections: List[Dict[str, Any]] = []
    unconnectable: List[Dict[str, Any]] = []
    claimed: set = set()

    def fail(walked: List[Dict[str, Any]], reason: str) -> None:
        unconnectable.append({"run_ids": [r["id"] for r in walked], "from": walked[0].get("from"),
                              "to": walked[-1].get("to"), "reason": reason})

    for start in topology.flow_order:
        if graph.node(start) is None or info(start) != "connect":
            continue
        for first in outs.get(start, []):
            walked, mounted, passed, seen = [first], [], [], {start}
            cur, reason, end = first, "", None
            while True:
                tgt = cur.get("to")
                if tgt is None:
                    reason = f"the chain from {start} ends open (no part at its end)"
                    break
                kind = info(tgt)
                if kind == "connect":
                    end = tgt
                    break
                if kind == "end":
                    reason = (f"the chain from {start} ends at {tgt}, which has no connectors "
                              "(drawn by the primitive kit)")
                    break
                if tgt in seen:
                    reason = f"the chain from {start} loops back to {tgt}"
                    break
                seen.add(tgt)
                nexts = outs.get(tgt, [])
                if ins.get(tgt, 0) > 1:
                    reason = f"the chain from {start} merges with another at in-line part {tgt}"
                    break
                if len(nexts) != 1:
                    reason = (f"in-line part {tgt} feeds {len(nexts)} runs; a part is mounted on one pipe"
                              if nexts else f"the chain from {start} ends at in-line part {tgt} with no onward run")
                    break
                (mounted if kind == "mount" else passed).append(tgt)
                cur = nexts[0]
                walked.append(cur)
            claimed.update(r["id"] for r in walked)
            if end is None:
                fail(walked, reason)
                continue
            fractions = _mount_fractions([items[n] in _CENTRIFUGAL_ITEMS or items[n] in _PD_ITEMS for n in mounted])
            connections.append({
                "from": visuals[start], "to": visuals[end], "from_id": start, "to_id": end,
                "role": {"from": "outlet", "to": "inlet"}, "run_ids": [r["id"] for r in walked],
                "off_page": any(r.get("off_page") for r in walked),
                "mounts": [{"node_id": n, "visual": visuals[n], "fraction": f} for n, f in zip(mounted, fractions)],
                "passed_over": passed})

    # runs no connection reached, grouped into chains
    left = [r for r in runs if r["id"] not in claimed]
    left_ids = {r["id"] for r in left}
    grouped: set = set()

    def starts_chain(r: Dict[str, Any]) -> bool:
        a = r.get("from")
        if a is None or info(a) in ("connect", "end") or ins.get(a, 0) != 1:
            return True
        return not any(x["to"] == a and x["id"] in left_ids for x in runs)

    for r in left:
        if r["id"] in grouped or not starts_chain(r):
            continue
        chain = [r]
        grouped.add(r["id"])
        while chain[-1].get("to") is not None and info(chain[-1]["to"]) in ("pass", "mount"):
            nxt = [x for x in outs.get(chain[-1]["to"], []) if x["id"] in left_ids and x["id"] not in grouped]
            if len(nxt) != 1 or ins.get(chain[-1]["to"], 0) != 1:
                break
            chain.append(nxt[0])
            grouped.add(nxt[0]["id"])
        fail(chain, _leftover_reason(chain, info))
    for r in left:
        if r["id"] not in grouped:
            grouped.add(r["id"])
            fail([r], _leftover_reason([r], info))
    return {"connections": connections, "unconnectable": unconnectable}


def _leftover_reason(chain: List[Dict[str, Any]], info: Any) -> str:
    a, b = chain[0].get("from"), chain[-1].get("to")
    parts: List[str] = []
    if a is None:
        parts.append("it starts open (no part at its start)")
    elif info(a) == "end":
        parts.append(f"it starts at {a}, which has no connectors (drawn by the primitive kit)")
    elif info(a) in ("pass", "mount"):
        parts.append(f"it starts at in-line part {a}, which no connection feeds")
    if b is None:
        parts.append("it ends open")
    elif info(b) == "end":
        parts.append(f"it ends at {b}, which has no connectors (drawn by the primitive kit)")
    return "no connection: " + ("; ".join(parts) if parts else "it joins no two connectable parts")


# ------------------------------------------------------------------ start sequence (PRD 0020 item 7)


def _tp_kind(native_type: Any) -> str:
    """Classify a Tanks and Pipes native type name: ``control_valve``, ``valve`` (auto), ``pump``, ``source`` or ``""``."""
    t = re.sub(r"[^a-z0-9]", "", str(native_type).rsplit(".", 1)[-1].lower())
    if "controlvalve" in t:
        return "control_valve"
    if "valve" in t:
        return "" if any(w in t for w in ("oneway", "check", "defaultopen", "manual")) else "valve"
    if "pump" in t:
        return "pump"
    if "source" in t:
        return "source"
    return ""


def _visual_of(name: str) -> str:
    sep = parts_mod.GROUP_PREFIX_SEP
    return name.split(sep, 1)[1] if sep in name else name


def start_sequence(layout: Any, params: Any, solution: Any, tp_list: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return the start steps for the parts in ``tp_list`` (the ``e3db_tp list`` reply), in this order.

    ``reset`` (``e3db_reset_safe``); ``energise`` every auto valve with ``Energised = true`` (the isolation valves the
    connects add and every ``Valve`` part), except valves whose sidecar ``opening0_frac`` is 0; ``open`` every control
    valve with ``VariableInput = opening0_frac`` (0-1, ``modify_visual``); ``activate`` every source with
    ``Active = true``, except sources whose sidecar ``q_m3h`` is 0 (listed in ``skipped``, PRD 0021); ``start`` every pump with a nonzero solved duty flow with ``Start = true``. A step is
    ``{step, tool, writes, skipped}``; a write is ``{visual, properties}`` (numbers add ``units``). The native types
    are matched by name (``ControlValve``, ``...Valve``, ``...Pump``, ``...Source``; ``OneWay``, ``Check``,
    ``DefaultOpen`` and ``Manual`` valves are not auto); entries are visited sorted by name.
    """
    by_visual = {e["visual"]: nid for nid, e in getattr(layout, "nodes", {}).items() if isinstance(e, Mapping)}
    pumps = getattr(solution, "pumps", None) or {}
    steps: Dict[str, Dict[str, Any]] = {
        "reset": {"step": "reset", "tool": "e3db_reset_safe", "writes": [], "skipped": []},
        "energise": {"step": "energise", "tool": "e3db_set_many", "writes": [], "skipped": []},
        "open": {"step": "open", "tool": "modify_visual", "writes": [], "skipped": []},
        "activate": {"step": "activate", "tool": "e3db_set_many", "writes": [], "skipped": []},
        "start": {"step": "start", "tool": "e3db_set_many", "writes": [], "skipped": []},
    }
    entries = sorted((e for e in tp_list if isinstance(e, Mapping) and isinstance(e.get("name"), str)),
                     key=lambda e: e["name"])
    for e in entries:
        name = e["name"]
        kind = _tp_kind(e.get("native_type"))
        nid = by_visual.get(_visual_of(name))
        opening = _fields(params, nid).get("opening0_frac") if nid else None
        if kind == "valve":
            if nid and _num(opening) and opening == 0:
                steps["energise"]["skipped"].append({"visual": name, "reason": "sidecar opening0_frac is 0 (closed)"})
            else:
                steps["energise"]["writes"].append({"visual": name, "properties": {"Energised": True}})
        elif kind == "control_valve":
            if _num(opening):
                steps["open"]["writes"].append({"visual": name, "properties": {"VariableInput": _si(opening)},
                                                "units": {"VariableInput": "fraction"}})
            else:
                steps["open"]["skipped"].append({"visual": name, "reason": "no opening0_frac in the sidecar"})
        elif kind == "source":
            q = _fields(params, nid).get("q_m3h") if nid else None
            if _num(q) and q == 0:
                # PRD 0021 (E17): the live model refuses Active on a Flow Source whose Flow is 0.
                steps["activate"]["skipped"].append({"visual": name, "reason": "sidecar q_m3h is 0: a Tanks and Pipes "
                                                     "Flow Source refuses Active while its Flow is 0"})
            else:
                steps["activate"]["writes"].append({"visual": name, "properties": {"Active": True}})
        elif kind == "pump":
            duty = pumps.get(nid, {}).get("q_m3h") if nid else None
            if _num(duty) and duty > 0:
                steps["start"]["writes"].append({"visual": name, "properties": {"Start": True}})
            else:
                steps["start"]["skipped"].append({"visual": name, "reason": "no nonzero duty flow in the solution"})
    return [steps[k] for k in ("reset", "energise", "open", "activate", "start")]


# ------------------------------------------------------------------ table (PRD 0020 item 9)


def _row(node_type: str, kinds: Sequence[str], family: str, item: str, notes: str = "") -> Dict[str, Any]:
    return {"node_type": node_type, "kinds": list(kinds), "family": family, "model_part": item, "notes": notes}


_ROUND_KINDS = tuple(k for k in pid_parts.VESSEL_KINDS if k not in _SQUARE_KINDS and k not in _MIXER_KINDS)

_TABLE: Tuple[Dict[str, Any], ...] = (
    _row("Equipment", _ROUND_KINDS, "vessel", TANK, "round; attributes.shape rectangular gives a Square Tank"),
    _row("Equipment", ("reactor", "basin", "pit", "channel", "*(attributes.shape rectangular)"), "vessel",
         SQUARE_TANK, "rectangular reactors and basins"),
    _row("Equipment", ("agitated_tank", "mixer"), "vessel", MIXER, "T&P mixers are round only"),
    _row("Boundary", ("source",), "boundary", FLOW_SOURCE, "sidecar q_m3h, or no head_m"),
    _row("Boundary", ("source",), "boundary", PRESSURE_SOURCE, "sidecar head_m and no q_m3h"),
    _row("Boundary", ("sink",), "boundary", SQUARE_TANK,
         "a large tank stands in for the sink (T&P has no sink part)"),
    _row("Equipment", tuple(sorted(_CENTRIFUGAL_KINDS)), "pump", CENTRIFUGAL_VFD, "inline; attributes.driver VFD"),
    _row("Equipment", tuple(sorted(_CENTRIFUGAL_KINDS)), "pump", CENTRIFUGAL_MAINTAINED, "inline; other drivers"),
    _row("Equipment", tuple(sorted(_PD_KINDS)), "pump", PD_VFD, "inline; attributes.driver VFD"),
    _row("Equipment", tuple(sorted(_PD_KINDS)), "pump", PD_MAINTAINED, "inline; other drivers"),
    _row("Component", ("control_valve",), "valve", CONTROL_VALVE, "inline"),
    _row("Component", ("check_valve",), "check", ONE_WAY_VALVE, "inline"),
    _row("Component", ("*_valve",), "valve", VALVE, "inline; with attributes.actuator"),
    _row("Component", ("*_valve",), "valve", DEFAULT_OPEN_VALVE, "inline; without an actuator"),
    _row("Instrument", ("*",), "inline_instrument", FLOW_METER, "inline; attributes.variable flow"),
    _row("*", ("*",), FALLBACK, "primitive kit",
         "agitators, exchangers, fittings, field instruments, connectors and unknown kinds: listed as fallback"),
)


# ------------------------------------------------------------------ the source


class TanksAndPipes:
    """The Tanks and Pipes parts source (see the module docstring); the primitive kit is its fallback."""

    name = NAME
    catalog_name = CATALOG_NAME

    def __init__(self) -> None:
        self._kit = pid_parts.PrimitiveKit()
        self._views: Dict[str, Mapping[str, Any]] = {}

    # -- catalog

    def catalog_item(self, node: Mapping[str, Any], params: Any = None) -> Optional[str]:
        """Return the catalog item of ``node`` (``None``: the primitive kit draws it); see :func:`catalog_item`."""
        return catalog_item(node, params)

    def connectable(self, node: Mapping[str, Any], params: Any = None) -> bool:
        """True when the part has connectors (tanks, mixers, sources, sinks)."""
        return catalog_item(node, params) in CONNECTABLE_ITEMS

    def inline(self, node: Mapping[str, Any]) -> bool:
        """True when the part is mounted on a pipe (pumps, valves, flow meters)."""
        return catalog_item(node) in INLINE_ITEMS

    def catalog(self, topology: Any, params: Any = None) -> Dict[str, str]:
        """Return ``{node_id: catalog item or 'fallback'}`` for the process items of ``topology``."""
        inline_instruments = {i["id"] for i in topology.items if i.get("type") == "Instrument"}
        out: Dict[str, str] = {}
        for item in topology.items:
            node = dict(topology.graph.node(item["id"]) or {})
            if item["id"] in inline_instruments:
                node["inline"] = True
            out[item["id"]] = catalog_item(node, params) or FALLBACK
        return out

    def materials(self) -> Dict[str, Dict[str, Any]]:
        """Return the palette (the primitive kit's)."""
        return self._kit.materials()

    # -- PartsSource protocol (catalog nodes use the kit's stand-in)

    def classify(self, node: Mapping[str, Any]) -> Optional[str]:
        """Return the family of ``node`` (the primitive kit's)."""
        return self._kit.classify(_kit_view(node))

    def is_placeholder(self, node: Mapping[str, Any]) -> bool:
        """True when neither the catalog nor the kit has a real part for the node."""
        return self._kit.is_placeholder(_kit_view(node))

    def size_source(self, node: Mapping[str, Any]) -> str:
        """``attributes`` or ``default`` as the primitive kit reports it."""
        return self._kit.size_source(_kit_view(node))

    def footprint(self, node: Mapping[str, Any]) -> Tuple[float, float, float]:
        """Return ``(w, d, h)`` of the stand-in (the primitive kit's)."""
        return self._kit.footprint(_kit_view(node))

    def port(self, node: Mapping[str, Any], side: str) -> Tuple[float, float, float]:
        """Return the pipe connection offset (the primitive kit's)."""
        return self._kit.port(_kit_view(node), side)

    def parts(self, node: Mapping[str, Any], name: str, at: Sequence[float]) -> List[Dict[str, Any]]:
        """Return the stand-in parts (the primitive kit's) and remember the node view under ``name``."""
        self._views[name] = dict(node)
        return self._kit.parts(_kit_view(node), name, at)

    def signal_property(self, node: Mapping[str, Any], signal: str) -> str:
        """Return the property ``signal`` binds to (see the module-level :func:`signal_property`)."""
        return signal_property(node, signal)

    def signal_scale(self, node: Mapping[str, Any], signal: str, row: Mapping[str, Any],
                     q_rated_m3s: Optional[float] = None) -> Dict[str, Any]:
        """See :func:`signal_scale`."""
        return signal_scale(node, signal, row, q_rated_m3s)

    def table(self) -> List[Dict[str, Any]]:
        """Return the mapping table rows; ``model_part`` is the catalog item."""
        return [{**row, "kinds": list(row["kinds"])} for row in _TABLE]

    # -- plan pieces

    def connection_plan(self, topology: Any, layout: Any, params: Any = None) -> Dict[str, Any]:
        """See :func:`connection_plan`."""
        return connection_plan(topology, layout, params)

    def allowed_connectors(self, role: str, part_center: Sequence[float], connectors: Sequence[Mapping[str, Any]],
                           other_center: Sequence[float], part: str = "") -> List[str]:
        """See :func:`allowed_connectors`."""
        return allowed_connectors(role, part_center, connectors, other_center, part)

    def start_sequence(self, layout: Any, params: Any, solution: Any,
                       tp_list: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """See :func:`start_sequence`."""
        return start_sequence(layout, params, solution, tp_list)

    def _node_views(self, layout: Any, topology: Any = None) -> Tuple[Dict[str, Mapping[str, Any]], List[str]]:
        views: Dict[str, Mapping[str, Any]] = {}
        problems: List[str] = []
        inline_instruments = ({i["id"] for i in topology.items if i.get("type") == "Instrument"}
                              if topology is not None else set())
        for nid, entry in layout.nodes.items():
            view: Optional[Mapping[str, Any]] = None
            if topology is not None and getattr(topology, "graph", None) is not None:
                gn = topology.graph.node(nid)
                if gn is not None:
                    view = {**gn, "inline": True} if nid in inline_instruments else gn
            if view is None:
                view = self._views.get(entry.get("visual"))
            if view is None:
                problems.append(f"{nid}: no node view for visual {entry.get('visual')!r}; build the layout with "
                                "this parts source or pass topology.")
            else:
                views[nid] = view
        return views, problems

    # -- sizes (PRD 0020 item 3)

    def size_writes(self, layout: Any, params: Any, group: str, topology: Any = None) -> Dict[str, Any]:
        """Return ``{writes, unmapped_fields, problems, notes}`` sizing the catalog parts of ``layout`` in SI.

        ``writes`` is a list of ``{visual, properties, units}`` (``visual`` is ``<group>__<visual>``) for one
        ``modify_visual`` call: round tanks ``TankRadius`` (m), ``TankHeight`` (m), ``InitialFill`` (0-1); mixers
        ``MixerRadius`` (m), ``MixerHeight`` (m), ``InitialFill`` (PRD 0021);
        Square Tanks ``TankWidth``, ``TankDepth``, ``TankHeight`` (``area_m2`` of a tank without ``width_m`` and
        ``depth_m`` becomes a square, said in ``notes``; an ``area_m2`` that differs from ``width_m * depth_m`` by
        more than 1 % is a problem); a sink 20 x 20 x 2.5 m unless the sidecar sizes it; Flow Source ``Flow`` =
        ``q_m3h / 3600`` (m3/s); Pressure Source ``Pressure`` = ``density * g * head_m`` (Pa); Control Valve
        ``OpeningTime`` = ``ClosingTime`` = ``stroke_s`` (s). A sidecar field with no mapping is listed in
        ``unmapped_fields`` (``{node_id, visual, field}``), never guessed. ``notes`` is ``{node_id, visual, note}``.
        """
        views, problems = self._node_views(layout, topology)
        writes: List[Dict[str, Any]] = []
        unmapped: List[Dict[str, Any]] = []
        notes: List[Dict[str, Any]] = []
        density = _density(params)
        for nid, entry in layout.nodes.items():
            view = views.get(nid)
            if view is None:
                continue
            item = catalog_item(view, params)
            if item is None:
                continue
            fields = _fields(params, nid)
            visual = f"{group}{parts_mod.GROUP_PREFIX_SEP}{entry['visual']}"
            sink = view.get("type") == "Boundary"
            props: Dict[str, float] = {}
            units: Dict[str, str] = {}
            used = set(_ELSEWHERE_BOUNDARY if view.get("type") == "Boundary" else ())
            bad: List[str] = []

            def note(text: str, nid: str = nid, visual: str = entry["visual"]) -> None:
                notes.append({"node_id": nid, "visual": visual, "note": text})

            def put(prop: str, value: float, unit: str) -> None:
                props[prop] = _si(value)
                units[prop] = unit

            def positive(field: str) -> Optional[float]:
                v = fields.get(field)
                used.add(field)
                if v is None:
                    return None
                if not _num(v) or v <= 0:
                    bad.append(f"{nid}: {field} must be a finite number above 0, got {v!r}")
                    return None
                return float(v)

            if item in _ROUND_TANK_ITEMS or item == SQUARE_TANK:
                height = positive("height_m")
                fill = fields.get("level0_frac")
                used.add("level0_frac")
                if fill is not None and (not _num(fill) or not 0 <= fill <= 1):
                    bad.append(f"{nid}: level0_frac must be a fraction 0-1, got {fill!r}")
                    fill = None
                if item in _ROUND_TANK_ITEMS:
                    # PRD 0021 (E2): the Mixer with Level Sensor names its size MixerRadius / MixerHeight.
                    r_prop, h_prop = ("MixerRadius", "MixerHeight") if item == MIXER else ("TankRadius", "TankHeight")
                    dia, area = positive("diameter_m"), positive("area_m2")
                    if dia is None and area is not None:
                        dia = math.sqrt(4.0 * area / math.pi)
                        note(f"{r_prop} from area_m2 as a circle")
                    if dia is not None:
                        put(r_prop, dia / 2.0, "m")
                    if height is not None:
                        put(h_prop, height, "m")
                    if (dia is None or height is None) and any(f in fields for f in ("diameter_m", "area_m2",
                                                                                       "height_m", "strapping")):
                        bad.append(f"{nid}: a round tank needs diameter_m (or area_m2) and height_m in the sidecar")
                    if not fields:
                        note("no sidecar entry: Tanks and Pipes defaults")
                else:
                    width, depth, area = positive("width_m"), positive("depth_m"), positive("area_m2")
                    dia = positive("diameter_m") if sink or not (width and depth) else None
                    if (width is None) != (depth is None):
                        bad.append(f"{nid}: width_m and depth_m go together")
                        width = depth = None
                    elif width and depth and area is not None and abs(area - width * depth) > AREA_TOLERANCE * width * depth:
                        bad.append(f"{nid}: area_m2 {area} differs from width_m * depth_m {width * depth:g} by more "
                                   "than 1 %")
                        width = depth = None
                    elif width is None and area is None and dia is not None:
                        area = math.pi * dia * dia / 4.0
                        note("TankWidth and TankDepth from diameter_m as a square of equal area")
                    if width is None and area is not None and not bad:
                        width = depth = math.sqrt(area)
                        note("TankWidth and TankDepth from area_m2 as a square")
                    if sink:
                        if width is None and not any(f in fields for f in ("width_m", "depth_m", "area_m2", "diameter_m")):
                            width, depth = SINK_WIDTH_M, SINK_DEPTH_M
                            note("sink tank default size 20 x 20 m")
                        if height is None and "height_m" not in fields:
                            height = SINK_HEIGHT_M
                            note("sink tank default height 2.5 m")
                        if fields.get("head_m") == 0:
                            used.add("head_m")
                    if width is not None and depth is not None:
                        put("TankWidth", width, "m")
                        put("TankDepth", depth, "m")
                    if height is not None:
                        put("TankHeight", height, "m")
                    if not bad and (width is None or height is None) and fields and not sink:
                        bad.append(f"{nid}: a Square Tank needs width_m and depth_m (or area_m2) and height_m")
                    if not fields and not sink:
                        note("no sidecar entry: Tanks and Pipes defaults")
                if fill is not None:
                    put("InitialFill", fill, "fraction")
            elif item == FLOW_SOURCE:
                q = fields.get("q_m3h")
                used.add("q_m3h")
                if q is not None:
                    if _num(q) and q >= 0:
                        put("Flow", q / 3600.0, "m3/s")
                    else:
                        bad.append(f"{nid}: q_m3h must be a finite number of at least 0, got {q!r}")
            elif item == PRESSURE_SOURCE:
                head = fields.get("head_m")
                used.add("head_m")
                if _num(head):
                    put("Pressure", density * G * head, "Pa")
                else:
                    bad.append(f"{nid}: head_m must be a finite number, got {head!r}")
            elif item == CONTROL_VALVE:
                stroke = fields.get("stroke_s")
                used.update(_ELSEWHERE_VALVE | {"stroke_s"})
                if stroke is not None:
                    if _num(stroke) and stroke >= 0:
                        put("OpeningTime", stroke, "s")
                        put("ClosingTime", stroke, "s")
                    else:
                        bad.append(f"{nid}: stroke_s must be a finite number of at least 0, got {stroke!r}")
            elif item in _VALVE_ITEMS:
                used.update(_ELSEWHERE_VALVE)
            elif item in _CENTRIFUGAL_ITEMS or item in _PD_ITEMS:
                used.update(_ELSEWHERE_PUMP)
            elif item == FLOW_METER:
                used.update(_ELSEWHERE_METER)
            problems.extend(bad)
            if not bad and props:
                writes.append({"visual": visual, "properties": props, "units": units})
            unmapped.extend({"node_id": nid, "visual": entry["visual"], "field": f}
                            for f in sorted(fields) if f not in used)
        return {"writes": writes, "unmapped_fields": unmapped, "problems": problems, "notes": notes}

    # -- duty (PRD 0020 item 4)

    def duty_writes(self, solution: Any, layout: Any, params: Any, group: str, topology: Any = None) -> Dict[str, Any]:
        """Return ``{writes, skipped}`` setting the pump duty from ``solution.pumps`` in SI.

        A centrifugal pump gets ``TargetFlow = q_m3h / 3600`` (m3/s) and ``TargetPressure = density * g * head_m``
        (Pa); a positive displacement pump ``TargetFlow`` only. A pump with zero duty flow, or that is not a catalog
        pump of the layout, is in ``skipped`` (``{node_id, reason}``).
        """
        views, _ = self._node_views(layout, topology)
        density = _density(params)
        writes: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        pumps = getattr(solution, "pumps", None) or {}
        order = [n for n in layout.nodes if n in pumps] + sorted(n for n in pumps if n not in layout.nodes)
        for nid in order:
            duty = pumps[nid]
            entry = layout.nodes.get(nid)
            item = catalog_item(views[nid], params) if nid in views else None
            if entry is None:
                skipped.append({"node_id": nid, "reason": "not in the layout"})
            elif item not in _CENTRIFUGAL_ITEMS and item not in _PD_ITEMS:
                skipped.append({"node_id": nid, "reason": "not a Tanks and Pipes pump (primitive fallback)"})
            elif not _num(duty.get("q_m3h")) or duty["q_m3h"] <= 0:
                skipped.append({"node_id": nid, "reason": "zero duty flow"})
            else:
                props = {"TargetFlow": _si(duty["q_m3h"] / 3600.0)}
                units = {"TargetFlow": "m3/s"}
                if item in _CENTRIFUGAL_ITEMS and _num(duty.get("head_m")):
                    props["TargetPressure"] = _si(density * G * duty["head_m"])
                    units["TargetPressure"] = "Pa"
                writes.append({"visual": f"{group}{parts_mod.GROUP_PREFIX_SEP}{entry['visual']}",
                               "properties": props, "units": units})
        return {"writes": writes, "skipped": skipped}
