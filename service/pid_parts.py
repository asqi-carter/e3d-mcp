"""Parts source interface and the primitive kit for ``e3d_pid`` (PRD 0018, standard library only).

A *parts source* turns one graph node into model parts. It is a :class:`PartsSource` (a ``typing.Protocol``):

* ``name``: the registry name;
* ``classify(node)``: the family of the node, or ``None`` when the source builds nothing for it;
* ``footprint(node)``: ``(w, d, h)`` in metres (x east, z north, y up) of what ``parts`` draws, centred on ``at`` in
  plan with the base at ``at``'s height;
* ``parts(node, name, at)``: a list of ``e3d_build`` part dicts (kinds ``box``, ``cylinder``, ``sphere``, ``text``),
  names relative to the group, the anchor part named exactly ``name`` (the others ``<name>_<role>``). ``at`` is the
  base centre ``(x, y, z)`` of the node; the part locations are absolute (the parts list origin is zero);
* ``port(node, side)``: ``(dx, dy, dz)`` from ``at`` to the pipe connection, ``side`` ``in`` or ``out``;
* ``signal_property(node, signal)``: the custom property name a signal is bound to;
* ``table()``: the mapping table rows ``{node_type, kinds, family, model_part, notes}`` (``e3d_pid check`` returns it).

``PARTS_SOURCES`` maps a registry name to a factory; :func:`get` returns a new source or refuses an unknown name with
``invalid_value`` naming the known ones.

:class:`PrimitiveKit` (``primitive``, the default) draws every family from ``e3d_build`` primitives. Beyond the
protocol it offers ``materials()`` (the fixed palette, merged into the parts list), ``size_source(node)`` (``attributes``
or ``default``) and ``is_placeholder(node)``; callers use :func:`materials_of` and :func:`size_source_of` so a source
without them still works.

An instrument is *in-line* when the node carries a true ``inline`` key or ``attributes.inline`` (the topology knows,
the node does not); logic-only instruments (``attributes.location`` in :data:`LOGIC_LOCATIONS`) and ``ControlLoop``,
``PipeSegment``, ``Plant`` and ``Sheet`` nodes give no parts. Pipes are drawn by the layout, not by a kit.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from service import guard
from service.errors import E3DError

DEFAULT_PARTS_SOURCE = "primitive"

#: The families of the primitive kit, in table order.
FAMILIES: Tuple[str, ...] = ("vessel", "pump", "exchanger", "mounted", "valve", "check", "fitting",
                             "inline_instrument", "instrument", "boundary", "connector", "placeholder")

#: Kit default vessel size (metres) when the node gives none.
DEFAULT_VESSEL_DIAMETER_M = 2.0
DEFAULT_VESSEL_HEIGHT_M = 3.0
#: Height of a vessel from its capacity: this many diameters.
VESSEL_HEIGHT_PER_DIAMETER = 1.5

#: Signal -> provisional custom property name (PRD 0019 creates the properties; the primitive kit does not).
SIGNAL_PROPERTIES: Dict[str, str] = {
    "pv": "PV", "sw": "Sw", "cmd": "Cmd", "out": "Out", "run": "Run", "run_fb": "RunFb", "open_fb": "OpenFb",
    "closed_fb": "ClosedFb", "speed": "Speed",
}

LOGIC_LOCATIONS = frozenset({"dcs", "plc", "scada", "sis", "computer", "main_panel", "behind_panel"})
SIDES = ("in", "out")

VESSEL_KINDS = ("tank", "vessel", "pressure_vessel", "agitated_tank", "reactor", "column", "silo", "bin", "hopper",
                "sump", "clarifier", "thickener", "separator", "scrubber")
PUMP_KINDS = ("pump", "centrifugal_pump", "positive_displacement_pump", "metering_pump", "slurry_pump", "sump_pump",
              "compressor", "blower", "fan")
EXCHANGER_KINDS = ("heat_exchanger", "cooler", "heater", "boiler")
MOUNTED_KINDS = ("agitator", "motor")
VALVE_KINDS = ("pressure_regulator", "relief_valve")
VALVE_SUFFIX = "_valve"
CHECK_KINDS = ("check_valve",)
FITTING_KINDS = ("strainer", "reducer", "sight_glass", "flexible_hose", "expansion_joint", "tee", "steam_trap",
                 "flame_arrestor")
BOUNDARY_KINDS = ("source", "sink")

#: ``attributes.actuator`` values that mean "no actuator": the valve gets a handwheel.
_NO_ACTUATOR = frozenset({"", "none", "manual", "hand", "handwheel", "n/a"})
#: Height of a pipe axis above the base for the in-line families (equals the layout's default pipe elevation).
_PIPE_Y = 1.0
_LABEL_HEIGHT = 0.25
_LABEL_GAP = 0.2

#: Fixed palette: material name -> spec for ``e3d_build`` (``color`` 0..255, the rest 0..1).
PALETTE: Dict[str, Dict[str, Any]] = {
    "pid_vessel": {"color": [150, 160, 172], "reflectivity": 0.4},
    "pid_pump": {"color": [40, 90, 160], "reflectivity": 0.3},
    "pid_exchanger": {"color": [200, 120, 40], "reflectivity": 0.3},
    "pid_mounted": {"color": [110, 110, 125], "reflectivity": 0.3},
    "pid_valve": {"color": [40, 150, 70], "reflectivity": 0.2},
    "pid_check": {"color": [30, 140, 140], "reflectivity": 0.2},
    "pid_fitting": {"color": [130, 130, 130], "reflectivity": 0.2},
    "pid_inline_instrument": {"color": [230, 200, 40], "reflectivity": 0.1},
    "pid_instrument": {"color": [245, 225, 120], "reflectivity": 0.1},
    "pid_boundary": {"color": [120, 70, 170], "reflectivity": 0.1},
    "pid_connector": {"color": [200, 60, 140], "reflectivity": 0.1},
    "pid_placeholder": {"color": [230, 30, 30], "reflectivity": 0.0},
    "pid_label": {"color": [20, 20, 20], "reflectivity": 0.0},
}

_TABLE: Tuple[Dict[str, Any], ...] = (
    {"node_type": "Equipment", "kinds": list(VESSEL_KINDS), "family": "vessel",
     "model_part": "upright shell cylinder, thin top cap, label",
     "notes": "size from attributes.diameter and height ('<n> m'), else attributes.capacity ('<n> m3', height 1.5 "
              "diameters), else the kit default"},
    {"node_type": "Equipment", "kinds": list(PUMP_KINDS), "family": "pump",
     "model_part": "base box, casing cylinder on x, motor cylinder, label", "notes": ""},
    {"node_type": "Equipment", "kinds": list(EXCHANGER_KINDS), "family": "exchanger",
     "model_part": "horizontal shell cylinder on x, two heads, label", "notes": ""},
    {"node_type": "Equipment", "kinds": list(MOUNTED_KINDS), "family": "mounted",
     "model_part": "shaft cylinder and drive box on the parent's top, label",
     "notes": "placed on its parent (PART_OF or attributes.part_of)"},
    {"node_type": "Component", "kinds": ["*" + VALVE_SUFFIX] + list(VALVE_KINDS), "family": "valve",
     "model_part": "body sphere, actuator box when attributes.actuator is set, else handwheel cylinder, label",
     "notes": "check_valve is its own family"},
    {"node_type": "Component", "kinds": list(CHECK_KINDS), "family": "check", "model_part": "body box, label",
     "notes": ""},
    {"node_type": "Component", "kinds": list(FITTING_KINDS), "family": "fitting",
     "model_part": "short cylinder on the pipe axis, label", "notes": ""},
    {"node_type": "Instrument", "kinds": ["*"], "family": "inline_instrument",
     "model_part": "small box on the pipe, label", "notes": "in-line: on a FLOWS_TO chain"},
    {"node_type": "Instrument", "kinds": ["*"], "family": "instrument",
     "model_part": "head box on a stalk beside its attachment, label",
     "notes": "field or local panel; logic-only instruments (dcs, plc, scada, sis, computer, main_panel, "
              "behind_panel) are listed, never built"},
    {"node_type": "Boundary", "kinds": list(BOUNDARY_KINDS), "family": "boundary",
     "model_part": "arrow-head box, label", "notes": ""},
    {"node_type": "OffPageConnector", "kinds": ["*"], "family": "connector", "model_part": "flag box, label",
     "notes": ""},
    {"node_type": "*", "kinds": ["*"], "family": "placeholder",
     "model_part": "0.5 m box in the placeholder colour, label", "notes": "anything else; reported as unmapped"},
)

_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_METRES_RE = re.compile(rf"^\s*({_NUM})\s*m\s*$", re.IGNORECASE)
_CUBIC_RE = re.compile(rf"^\s*({_NUM})\s*m(?:3|³)\s*$", re.IGNORECASE)
_MAX_SIZE = 1.0e5


# ------------------------------------------------------------------ protocol and registry


@runtime_checkable
class PartsSource(Protocol):
    """What ``e3d_pid`` needs from a parts source (see the module docstring for each member)."""

    name: str

    def classify(self, node: Mapping[str, Any]) -> Optional[str]:
        """Return the node's family, or ``None`` when the source gives it no parts."""

    def footprint(self, node: Mapping[str, Any]) -> Tuple[float, float, float]:
        """Return ``(w, d, h)`` in metres of what :meth:`parts` draws for the node."""

    def parts(self, node: Mapping[str, Any], name: str, at: Sequence[float]) -> List[Dict[str, Any]]:
        """Return the ``e3d_build`` parts of the node, the anchor named exactly ``name``, based at ``at``."""

    def port(self, node: Mapping[str, Any], side: str) -> Tuple[float, float, float]:
        """Return ``(dx, dy, dz)`` from ``at`` to the ``in`` or ``out`` pipe connection."""

    def signal_property(self, node: Mapping[str, Any], signal: str) -> str:
        """Return the property name the signal binds to on the node's visual."""

    def table(self) -> List[Dict[str, Any]]:
        """Return the mapping table rows ``{node_type, kinds, family, model_part, notes}``."""


def _invalid(message: str, hint: str = "", did_you_mean: Any = None) -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value",
                    did_you_mean=did_you_mean)


def get(name: Any) -> PartsSource:
    """Return a new parts source by registry name; an unknown name is ``invalid_value`` naming the known ones."""
    known = sorted(PARTS_SOURCES)
    if not isinstance(name, str) or name not in PARTS_SOURCES:
        raise _invalid(f"unknown parts source {name!r}; known parts sources: {', '.join(known)}.",
                       hint=f"Use one of: {', '.join(known)} (the default is {DEFAULT_PARTS_SOURCE!r}).",
                       did_you_mean=known)
    return PARTS_SOURCES[name]()


def materials_of(source: Any) -> Dict[str, Dict[str, Any]]:
    """Return the source's palette (``materials()``), or ``{}`` when it has none."""
    fn = getattr(source, "materials", None)
    return dict(fn()) if callable(fn) else {}


def size_source_of(source: Any, node: Mapping[str, Any]) -> str:
    """Return ``attributes`` or ``default`` for how the node was sized (``default`` when the source cannot say)."""
    fn = getattr(source, "size_source", None)
    return fn(node) if callable(fn) else "default"


# ------------------------------------------------------------------ helpers


def _attrs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    a = node.get("attributes")
    return a if isinstance(a, Mapping) else {}


def _norm(text: Any) -> str:
    return re.sub(r"[\s\-]+", "_", text.strip().lower()) if isinstance(text, str) else ""


def _kind(node: Mapping[str, Any]) -> str:
    return _norm(node.get("kind"))


def _is_inline(node: Mapping[str, Any]) -> bool:
    return node.get("inline") is True or _attrs(node).get("inline") is True


def _logic_only(node: Mapping[str, Any]) -> bool:
    return _norm(_attrs(node).get("location")) in LOGIC_LOCATIONS


def _number(match: Optional["re.Match[str]"]) -> Optional[float]:
    if match is None:
        return None
    v = float(match.group(1))
    return v if math.isfinite(v) and 0 < v <= _MAX_SIZE else None


def _vessel_size(node: Mapping[str, Any]) -> Tuple[float, float, str]:
    """Return ``(diameter, height, size_source)`` of a vessel (metres)."""
    a = _attrs(node)
    dia = _number(_METRES_RE.match(a["diameter"])) if isinstance(a.get("diameter"), str) else None
    hgt = _number(_METRES_RE.match(a["height"])) if isinstance(a.get("height"), str) else None
    if dia is not None and hgt is not None:
        return dia, hgt, "attributes"
    if dia is not None:
        return dia, dia * VESSEL_HEIGHT_PER_DIAMETER, "attributes"
    if hgt is not None:
        return hgt / VESSEL_HEIGHT_PER_DIAMETER, hgt, "attributes"
    cap = _number(_CUBIC_RE.match(a["capacity"])) if isinstance(a.get("capacity"), str) else None
    if cap is not None:
        # V = pi/4 d^2 h with h = 1.5 d  ->  d = (8 V / (3 pi))^(1/3)
        d = (8.0 * cap / (3.0 * math.pi)) ** (1.0 / 3.0)
        return d, d * VESSEL_HEIGHT_PER_DIAMETER, "attributes"
    return DEFAULT_VESSEL_DIAMETER_M, DEFAULT_VESSEL_HEIGHT_M, "default"


def _has_actuator(node: Mapping[str, Any]) -> bool:
    act = _attrs(node).get("actuator")
    return isinstance(act, str) and act.strip().lower() not in _NO_ACTUATOR


def _label_text(node: Mapping[str, Any], name: str) -> str:
    for v in (node.get("label"), node.get("tag"), node.get("id"), name):
        if isinstance(v, str) and v.strip():
            return v
    return name


def _at(at: Any) -> Tuple[float, float, float]:
    ok = isinstance(at, (list, tuple)) and len(at) == 3 and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in at)
    if not ok:
        raise _invalid(f"at must be three finite numbers [x, y, z], got {at!r}.")
    return (float(at[0]), float(at[1]), float(at[2]))


def _r(v: float) -> float:
    return round(v, 6)


def _box(name: str, at: Tuple[float, float, float], dx: float, dy: float, dz: float, size: Tuple[float, float, float],
         material: str, rot: Optional[Tuple[float, float, float]] = None) -> Dict[str, Any]:
    p: Dict[str, Any] = {"kind": "box", "name": name, "at": [_r(at[0] + dx), _r(at[1] + dy), _r(at[2] + dz)],
                         "size": [_r(s) for s in size], "material": material}
    if rot is not None:
        p["rot"] = list(rot)
    return p


def _cyl(name: str, at: Tuple[float, float, float], dx: float, dy: float, dz: float, radius: float, length: float,
         axis: str, material: str) -> Dict[str, Any]:
    return {"kind": "cylinder", "name": name, "at": [_r(at[0] + dx), _r(at[1] + dy), _r(at[2] + dz)],
            "radius": _r(radius), "length": _r(length), "axis": axis, "material": material}


def _sphere(name: str, at: Tuple[float, float, float], dx: float, dy: float, dz: float, radius: float,
            material: str) -> Dict[str, Any]:
    return {"kind": "sphere", "name": name, "at": [_r(at[0] + dx), _r(at[1] + dy), _r(at[2] + dz)],
            "radius": _r(radius), "material": material}


def _label(node: Mapping[str, Any], name: str, at: Tuple[float, float, float], top: float) -> Dict[str, Any]:
    return {"kind": "text", "name": f"{name}_label", "at": [_r(at[0]), _r(at[1] + top + _LABEL_GAP), _r(at[2])],
            "text": _label_text(node, name), "height": _LABEL_HEIGHT, "billboard": True, "material": "pid_label"}


# ------------------------------------------------------------------ the primitive kit


class PrimitiveKit:
    """The default parts source: every family drawn from ``e3d_build`` primitives (see the module docstring)."""

    name = "primitive"

    # -- classification

    def classify(self, node: Mapping[str, Any]) -> Optional[str]:
        """Return the family of ``node`` (``placeholder`` for an unmapped one), or ``None`` for no kit parts."""
        ntype = node.get("type")
        if ntype in ("ControlLoop", "PipeSegment", "Plant", "Sheet"):
            return None
        kind = _kind(node)
        if ntype == "Equipment":
            for family, kinds in (("vessel", VESSEL_KINDS), ("pump", PUMP_KINDS), ("exchanger", EXCHANGER_KINDS),
                                  ("mounted", MOUNTED_KINDS)):
                if kind in kinds:
                    return family
            return "placeholder"
        if ntype == "Component":
            if kind in CHECK_KINDS:
                return "check"
            if kind in VALVE_KINDS or (kind.endswith(VALVE_SUFFIX) and kind != VALVE_SUFFIX):
                return "valve"
            return "fitting" if kind in FITTING_KINDS else "placeholder"
        if ntype == "Instrument":
            if _is_inline(node):
                return "inline_instrument"
            return None if _logic_only(node) else "instrument"
        if ntype == "Boundary":
            return "boundary"
        if ntype == "OffPageConnector":
            return "connector"
        return "placeholder"

    def is_placeholder(self, node: Mapping[str, Any]) -> bool:
        """True when the node has no real part in this kit (it is drawn as a placeholder and reported as unmapped)."""
        return self.classify(node) == "placeholder"

    def size_source(self, node: Mapping[str, Any]) -> str:
        """``attributes`` when a vessel was sized from its attributes, else ``default``."""
        return _vessel_size(node)[2] if self.classify(node) == "vessel" else "default"

    def materials(self) -> Dict[str, Dict[str, Any]]:
        """Return a copy of the fixed palette (material name -> ``e3d_build`` material spec)."""
        return {k: {"color": list(v["color"]), "reflectivity": v["reflectivity"]} for k, v in PALETTE.items()}

    # -- geometry

    def footprint(self, node: Mapping[str, Any]) -> Tuple[float, float, float]:
        """Return ``(w, d, h)`` in metres, label excluded; ``(0, 0, 0)`` when the kit draws nothing."""
        family = self.classify(node)
        if family is None:
            return (0.0, 0.0, 0.0)
        if family == "vessel":
            d, h, _ = _vessel_size(node)
            return (_r(d), _r(d), _r(h + 0.05))
        return _FIXED_FOOTPRINT[family] if family != "valve" else (0.6, 0.5, 1.6 if _has_actuator(node) else 1.45)

    def port(self, node: Mapping[str, Any], side: str) -> Tuple[float, float, float]:
        """Return ``(dx, dy, dz)`` from ``at`` to the ``in`` (west) or ``out`` (east) pipe connection."""
        if side not in SIDES:
            raise _invalid(f"port side must be 'in' or 'out', got {side!r}.")
        family = self.classify(node)
        sign = -1.0 if side == "in" else 1.0
        if family is None or family in ("mounted", "instrument"):
            return (0.0, 0.0, 0.0)
        w = self.footprint(node)[0]
        if family == "vessel":
            _, h, _ = _vessel_size(node)
            return (_r(sign * w / 2), _r(0.75 * h if side == "in" else 0.25 * h), 0.0)
        if family == "pump":
            return (_r(sign * w / 2), 0.4, 0.0)
        if family == "placeholder":
            return (_r(sign * w / 2), 0.25, 0.0)
        return (_r(sign * w / 2), _PIPE_Y, 0.0)

    def signal_property(self, node: Mapping[str, Any], signal: str) -> str:
        """Return the provisional custom property name of ``signal`` (the kit does not create it)."""
        if signal not in SIGNAL_PROPERTIES:
            raise _invalid(f"unknown signal {signal!r}; known signals: {', '.join(SIGNAL_PROPERTIES)}.")
        return SIGNAL_PROPERTIES[signal]

    def table(self) -> List[Dict[str, Any]]:
        """Return the mapping table rows (a copy)."""
        return [{**row, "kinds": list(row["kinds"])} for row in _TABLE]

    # -- parts

    def parts(self, node: Mapping[str, Any], name: str, at: Sequence[float]) -> List[Dict[str, Any]]:
        """Return the ``e3d_build`` parts of ``node`` based at ``at``; ``[]`` for a node the kit draws nothing for."""
        pos = _at(at)
        family = self.classify(node)
        if family is None:
            return []
        out = _BUILDERS[family](self, node, name, pos)
        out.append(_label(node, name, pos, self.footprint(node)[2]))
        return out


def _vessel(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    d, h, _ = _vessel_size(node)
    m = "pid_vessel"
    return [_cyl(name, at, 0, h / 2, 0, d / 2, h, "y", m),
            _cyl(f"{name}_cap", at, 0, h + 0.025, 0, d / 2 * 1.02, 0.05, "y", m)]


def _pump(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    m = "pid_pump"
    return [_box(name, at, 0, 0.075, 0, (1.4, 0.15, 0.6), m),
            _cyl(f"{name}_casing", at, -0.3, 0.4, 0, 0.25, 0.5, "x", m),
            _cyl(f"{name}_motor", at, 0.3, 0.35, 0, 0.2, 0.6, "x", m)]


def _exchanger(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    m = "pid_exchanger"
    return [_cyl(name, at, 0, _PIPE_Y, 0, 0.4, 2.0, "x", m),
            _cyl(f"{name}_head_in", at, -1.05, _PIPE_Y, 0, 0.45, 0.1, "x", m),
            _cyl(f"{name}_head_out", at, 1.05, _PIPE_Y, 0, 0.45, 0.1, "x", m)]


def _mounted(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    m = "pid_mounted"
    return [_cyl(name, at, 0, 0.5, 0, 0.05, 1.0, "y", m),
            _box(f"{name}_drive", at, 0, 1.15, 0, (0.4, 0.3, 0.4), m)]


def _valve(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    m = "pid_valve"
    out = [_sphere(name, at, 0, _PIPE_Y, 0, 0.15, m)]
    if _has_actuator(node):
        out.append(_box(f"{name}_actuator", at, 0, _PIPE_Y + 0.3, 0, (0.25, 0.3, 0.25), m))
    else:
        out.append(_cyl(f"{name}_handwheel", at, 0, _PIPE_Y + 0.25, 0, 0.12, 0.03, "y", m))
    return out


def _check(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_box(name, at, 0, _PIPE_Y, 0, (0.3, 0.25, 0.25), "pid_check")]


def _fitting(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_cyl(name, at, 0, _PIPE_Y, 0, 0.12, 0.3, "x", "pid_fitting")]


def _inline_instrument(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_box(name, at, 0, _PIPE_Y, 0, (0.2, 0.2, 0.2), "pid_inline_instrument")]


def _instrument(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    m = "pid_instrument"
    return [_cyl(name, at, 0, 0.3, 0, 0.02, 0.6, "y", m),
            _box(f"{name}_head", at, 0, 0.7, 0, (0.25, 0.2, 0.25), m)]


def _boundary(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_box(name, at, 0, _PIPE_Y, 0, (0.4, 0.4, 0.4), "pid_boundary", rot=(0.0, 45.0, 0.0))]


def _connector(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_box(name, at, 0, _PIPE_Y, 0, (0.5, 0.3, 0.05), "pid_connector")]


def _placeholder(kit: PrimitiveKit, node: Mapping[str, Any], name: str, at: Tuple[float, float, float]) -> List[Dict[str, Any]]:
    return [_box(name, at, 0, 0.25, 0, (0.5, 0.5, 0.5), "pid_placeholder")]


_BUILDERS: Dict[str, Callable[..., List[Dict[str, Any]]]] = {
    "vessel": _vessel, "pump": _pump, "exchanger": _exchanger, "mounted": _mounted, "valve": _valve, "check": _check,
    "fitting": _fitting, "inline_instrument": _inline_instrument, "instrument": _instrument, "boundary": _boundary,
    "connector": _connector, "placeholder": _placeholder,
}

#: ``(w, d, h)`` of the families whose size does not depend on the node (vessel and valve are computed).
_FIXED_FOOTPRINT: Dict[str, Tuple[float, float, float]] = {
    "pump": (1.4, 0.6, 0.65), "exchanger": (2.2, 0.9, 1.45), "mounted": (0.4, 0.4, 1.3),
    "check": (0.3, 0.25, 1.125), "fitting": (0.3, 0.24, 1.12), "inline_instrument": (0.2, 0.2, 1.1),
    "instrument": (0.25, 0.25, 0.8), "boundary": (0.6, 0.6, 1.2), "connector": (0.5, 0.3, 1.15),
    "placeholder": (0.5, 0.5, 0.5),
}

def _tanks_and_pipes() -> PartsSource:
    """Lazy factory of the Tanks and Pipes source (PRD 0020): imports inside the call, so there is no import cycle."""
    from service import pid_tp

    return pid_tp.TanksAndPipes()


#: Registry: name -> factory returning a new :class:`PartsSource`.
PARTS_SOURCES: Dict[str, Callable[[], PartsSource]] = {"primitive": PrimitiveKit, "tanks_and_pipes": _tanks_and_pipes}
