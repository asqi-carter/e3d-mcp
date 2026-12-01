"""Parts-list schema for ``e3d_build``: validation, normalisation and the Python builder :class:`Parts`.

A parts list is a JSON object (metres; x east, y up, z north)::

    {"group": "Cell", "parent": "Scene?", "origin": [x, y, z],
     "materials": {"steel": {"color": [r, g, b], "reflectivity": 0.3, "luminosity": 0, "transparency": 0}},
     "parts": [{"kind": "box", "name": "plinth", "at": [x, y, z], "rot": [pitch, yaw, roll]?,
                "material": "steel"?, "visible": true?, "size": [x, y, z]}, ...]}

Kind fields: ``box`` ``size``; ``cylinder`` ``radius``, ``length``, ``axis`` (``y`` upright, default; ``x``; ``z``);
``sphere`` ``radius``; ``text`` ``text``, ``height``, ``billboard``; ``lamp`` ``radius``, ``length``, ``axis``,
``color`` [r, g, b] (the lit colour) and optional ``dark`` [r, g, b] (default dark grey). A lamp expands to two cylinders:
``<group>__<name>`` (the body, dark material) and ``<group>__<name>_lit`` (slightly larger, lit material with luminosity,
Visible false); ``e3d_build push`` wires them with ``e3db_lamp_wire``. World location = ``origin + at`` (no group
rotation). Part names become ``<group>__<name>``. :func:`validate` collects every problem and writes nothing;
:func:`normalise` turns a valid list into a :class:`Plan` whose parts carry the ``copy_visual`` ``Properties``.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from service import guard
from service.errors import E3DError

KINDS: Tuple[str, ...] = ("box", "cylinder", "sphere", "text", "lamp")
AXES: Tuple[str, ...] = ("y", "x", "z")
#: Largest parts list one call accepts.
MAX_PARTS = 5000
#: Largest absolute coordinate or size accepted (metres).
MAX_ABS = 1.0e6
GROUP_PREFIX_SEP = "__"
#: Suffix of a lamp's lit shell (``<group>__<name>_lit``).
LIT_SUFFIX = "_lit"
#: Default body colour of a lamp (dark grey) and how much larger the lit shell is than the body.
LAMP_DARK_DEFAULT: Tuple[int, int, int] = (40, 40, 40)
LAMP_LIT_SCALE = 1.1
TEMPLATE_PREFIX = "E3D_BuildKit_"

_TOP_FIELDS = frozenset({"group", "parent", "origin", "materials", "parts"})
_COMMON_FIELDS = frozenset({"kind", "name", "at", "rot", "material", "visible"})
_KIND_FIELDS: Dict[str, frozenset] = {
    "box": frozenset({"size"}),
    "cylinder": frozenset({"radius", "length", "axis"}),
    "sphere": frozenset({"radius"}),
    "text": frozenset({"text", "height", "billboard"}),
    "lamp": frozenset({"radius", "length", "axis", "color", "dark"}),
}
_MATERIAL_FIELDS = frozenset({"color", "reflectivity", "luminosity", "transparency"})
_GROUP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*$")
#: Rotation that turns an upright (y) cylinder onto the x or z axis: (pitch, yaw, roll) degrees.
_AXIS_ROT: Dict[str, Tuple[float, float, float]] = {"y": (0.0, 0.0, 0.0), "x": (0.0, 0.0, 90.0), "z": (90.0, 0.0, 0.0)}


@dataclass
class PartPlan:
    """One normalised part: full name, kind, world location, rotation, the ``copy_visual`` Properties and the cylinder axis."""

    name: str
    kind: str
    world: Tuple[float, float, float]
    rot: Tuple[float, float, float]
    properties: Dict[str, Any]
    axis: str = "y"


@dataclass
class LampPlan:
    """One lamp: the body name and the lit shell name (both full ``<group>__...`` names)."""

    name: str
    lit: str


@dataclass
class Plan:
    """A validated parts list ready to push."""

    group: str
    parent: Optional[str]
    origin: Tuple[float, float, float]
    parts: List[PartPlan] = field(default_factory=list)
    lamps: List[LampPlan] = field(default_factory=list)

    def counts(self) -> Dict[str, int]:
        """Authored part count per kind (kinds with none are omitted); a lamp counts once, not as its two cylinders."""
        out: Dict[str, int] = {}
        lit = {lp.lit for lp in self.lamps}
        bodies = {lp.name for lp in self.lamps}
        for p in self.parts:
            if p.name in lit:
                continue
            kind = "lamp" if p.name in bodies else p.kind
            out[kind] = out.get(kind, 0) + 1
        return out

    def bounds(self) -> Dict[str, List[float]]:
        """Axis-aligned ``{min, max}`` of the world extents of every part (conservative for rotated parts)."""
        lo = [math.inf] * 3
        hi = [-math.inf] * 3
        for p in self.parts:
            half = _half_extent(p)
            for i in range(3):
                lo[i] = min(lo[i], p.world[i] - half[i])
                hi[i] = max(hi[i], p.world[i] + half[i])
        return {"min": [round(v, 6) for v in lo], "max": [round(v, 6) for v in hi]}


def _half_extent(p: PartPlan) -> Tuple[float, float, float]:
    """Half size of the part's box in world axes; a rotated part (other than a cylinder laid on x/z) uses its circumscribed sphere."""
    props = p.properties
    if p.kind == "box":
        h = [float(props["Width"]) / 2, float(props["Height"]) / 2, float(props["Depth"]) / 2]
    elif p.kind == "sphere":
        r = float(props["Radius"])
        h = [r, r, r]
    elif p.kind == "cylinder":
        r = float(props["Radius"])
        h = [r, r, r]
        h["xyz".index(p.axis)] = float(props["Length"]) / 2
    else:
        return (0.0, 0.0, 0.0)
    if p.kind != "cylinder" and any(p.rot):
        r = math.sqrt(sum(v * v for v in h))
        h = [r, r, r]
    return (h[0], h[1], h[2])


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) <= MAX_ABS


def _vec3(value: Any, where: str, problems: List[str]) -> Optional[Tuple[float, float, float]]:
    """Return ``value`` as three finite floats, or record a problem and return None."""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        problems.append(f"{where} must be a list of three numbers.")
        return None
    bad = [i for i, v in enumerate(value) if not _finite(v)]
    if bad:
        problems.append(f"{where} must hold finite numbers (|v| <= {MAX_ABS:g}); item(s) {', '.join(map(str, bad))} are not.")
        return None
    return (float(value[0]), float(value[1]), float(value[2]))


def _positive(value: Any, where: str, problems: List[str]) -> Optional[float]:
    if not _finite(value):
        problems.append(f"{where} must be a finite number.")
        return None
    if value <= 0:
        problems.append(f"{where} must be greater than 0.")
        return None
    return float(value)


def _unit(value: Any, where: str, problems: List[str]) -> Optional[float]:
    if not _finite(value) or not 0 <= value <= 1:
        problems.append(f"{where} must be a number in 0..1.")
        return None
    return float(value)


def _unknown(obj: Mapping[str, Any], allowed: frozenset, where: str, problems: List[str]) -> None:
    for key in obj:
        if key not in allowed:
            problems.append(f"{where} has unknown field {key!r}; allowed: {', '.join(sorted(allowed))}.")


def _check_material(name: str, spec: Any, problems: List[str]) -> Optional[Dict[str, Any]]:
    """Return the ``Properties.Material`` object for one palette entry, or None (problems recorded)."""
    where = f"materials[{name!r}]"
    if not isinstance(spec, Mapping):
        problems.append(f"{where} must be an object.")
        return None
    _unknown(spec, _MATERIAL_FIELDS, where, problems)
    n0 = len(problems)
    color = spec.get("color")
    rgb: Optional[Tuple[int, int, int]] = None
    if not isinstance(color, (list, tuple)) or len(color) != 3:
        problems.append(f"{where}.color must be [r, g, b] with each 0..255.")
    elif not all(_finite(c) and float(c).is_integer() and 0 <= c <= 255 for c in color):
        problems.append(f"{where}.color must be [r, g, b] with each a whole number 0..255.")
    else:
        rgb = (int(color[0]), int(color[1]), int(color[2]))
    vals = {k: _unit(spec.get(k, 0), f"{where}.{k}", problems) for k in ("reflectivity", "luminosity", "transparency")}
    if len(problems) > n0 or rgb is None:
        return None
    return {
        "Color": {"A": 255, "R": rgb[0], "G": rgb[1], "B": rgb[2]},
        "Reflectivity": vals["reflectivity"],
        "Luminosity": vals["luminosity"],
        "Transparency": vals["transparency"],
    }


def _lamp_material(rgb: Tuple[int, int, int], luminosity: float) -> Dict[str, Any]:
    """The ``Properties.Material`` object of one lamp cylinder."""
    return {"Color": {"A": 255, "R": rgb[0], "G": rgb[1], "B": rgb[2]}, "Reflectivity": 0.0,
            "Luminosity": luminosity, "Transparency": 0.0}


def _rgb(value: Any, where: str, problems: List[str]) -> Optional[Tuple[int, int, int]]:
    """Return ``value`` as [r, g, b] whole numbers 0..255, or record a problem and return None."""
    if not isinstance(value, (list, tuple)) or len(value) != 3 \
            or not all(_finite(c) and float(c).is_integer() and 0 <= c <= 255 for c in value):
        problems.append(f"{where} must be [r, g, b] with each a whole number 0..255.")
        return None
    return (int(value[0]), int(value[1]), int(value[2]))


def _kind_properties(kind: str, part: Mapping[str, Any], where: str, problems: List[str]) -> Tuple[Dict[str, Any], str]:
    """Return the kind's ``Properties`` entries and the cylinder axis (``y`` otherwise)."""
    props: Dict[str, Any] = {}
    axis = "y"
    allowed = _COMMON_FIELDS | _KIND_FIELDS.get(kind, frozenset())
    if kind == "lamp":
        allowed = allowed - {"material"}  # a lamp's materials come from color and dark
    _unknown(part, allowed, where, problems)
    if kind == "box":
        if "size" not in part:
            problems.append(f"{where} (box) needs size [x, y, z].")
        else:
            raw = _vec3(part["size"], f"{where}.size", problems)
            if raw is not None:
                if min(raw) <= 0:
                    problems.append(f"{where}.size must be greater than 0 on every axis.")
                else:
                    props.update({"Width": raw[0], "Height": raw[1], "Depth": raw[2]})
    elif kind in ("cylinder", "lamp"):
        for key in ("radius", "length"):
            if key not in part:
                problems.append(f"{where} ({kind}) needs {key}.")
            else:
                v = _positive(part[key], f"{where}.{key}", problems)
                if v is not None:
                    props["Radius" if key == "radius" else "Length"] = v
        axis = part.get("axis", "y")
        if axis not in AXES:
            problems.append(f"{where}.axis must be one of {', '.join(AXES)}.")
            axis = "y"
        if kind == "lamp":
            if "color" not in part:
                problems.append(f"{where} (lamp) needs color [r, g, b] (the lit colour).")
            else:
                _rgb(part["color"], f"{where}.color", problems)
            if "dark" in part:
                _rgb(part["dark"], f"{where}.dark", problems)
    elif kind == "sphere":
        if "radius" not in part:
            problems.append(f"{where} (sphere) needs radius.")
        else:
            v = _positive(part["radius"], f"{where}.radius", problems)
            if v is not None:
                props["Radius"] = v
    elif kind == "text":
        text = part.get("text")
        if not isinstance(text, str) or not text:
            problems.append(f"{where} (text) needs a non-empty text string.")
        else:
            props["Text"] = text
        if "height" not in part:
            problems.append(f"{where} (text) needs height (the line height, metres).")
        else:
            v = _positive(part["height"], f"{where}.height", problems)
            if v is not None:
                props["LineHeight"] = v
        if "billboard" in part:
            if not isinstance(part["billboard"], bool):
                problems.append(f"{where}.billboard must be true or false.")
            else:
                props["Billboard"] = part["billboard"]
    return props, axis


def validate(data: Any) -> List[str]:
    """Return every problem found in the parts list ``data`` (an empty list means it is valid).

    Nothing is written and nothing is raised; see :func:`normalise` for the typed refusal.
    """
    return _build(data)[1]


def _build(data: Any) -> Tuple[Optional[Plan], List[str]]:
    problems: List[str] = []
    if not isinstance(data, Mapping):
        return None, ["the parts list must be a JSON object {group, origin, materials, parts}."]
    _unknown(data, _TOP_FIELDS, "the parts list", problems)
    group = data.get("group")
    if not isinstance(group, str) or not _GROUP_RE.match(group):
        problems.append("group must be a name of letters, digits and '_' starting with a letter.")
        group = None
    elif GROUP_PREFIX_SEP in group or group.startswith(TEMPLATE_PREFIX):
        problems.append(f"group must not contain '{GROUP_PREFIX_SEP}' or start with {TEMPLATE_PREFIX}.")
        group = None
    parent = data.get("parent")
    if parent is not None and (not isinstance(parent, str) or not parent.strip()):
        problems.append("parent must be the name of an existing visual.")
        parent = None
    origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    if "origin" in data:
        o = _vec3(data["origin"], "origin", problems)
        origin = o if o is not None else origin
    materials: Dict[str, Dict[str, Any]] = {}
    raw_materials = data.get("materials", {})
    if not isinstance(raw_materials, Mapping):
        problems.append("materials must be an object of name -> {color, reflectivity, luminosity, transparency}.")
        raw_materials = {}
    for mname, spec in raw_materials.items():
        if not isinstance(mname, str) or not mname:
            problems.append("material names must be non-empty strings.")
            continue
        mat = _check_material(mname, spec, problems)
        if mat is not None:
            materials[mname] = mat
    raw_parts = data.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        problems.append("parts must be a non-empty list.")
        raw_parts = []
    elif len(raw_parts) > MAX_PARTS:
        problems.append(f"parts holds {len(raw_parts)} items; at most {MAX_PARTS} per list.")
        raw_parts = []
    plan = Plan(group=group or "", parent=parent, origin=origin)
    seen: Dict[str, int] = {}
    for i, part in enumerate(raw_parts):
        where = f"parts[{i}]"
        if not isinstance(part, Mapping):
            problems.append(f"{where} must be an object.")
            continue
        name = part.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            problems.append(f"{where}.name must be letters, digits, '_' or '-' (starting with a letter or digit).")
            name = None
        else:
            where = f"parts[{i}] {name!r}"
            if name in seen:
                problems.append(f"{where}: duplicate name (also parts[{seen[name]}]).")
            else:
                seen[name] = i
            if part.get("kind") == "lamp":
                lit_name = name + LIT_SUFFIX
                if lit_name in seen:
                    problems.append(f"{where}: its lit shell {lit_name!r} collides with parts[{seen[lit_name]}].")
                else:
                    seen[lit_name] = i
        kind = part.get("kind")
        if kind not in KINDS:
            problems.append(f"{where}.kind {kind!r} is not one of {', '.join(KINDS)}.")
            continue
        n0 = len(problems)
        at = _vec3(part["at"], f"{where}.at", problems) if "at" in part else None
        if "at" not in part:
            problems.append(f"{where} needs at [x, y, z].")
        rot: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        if "rot" in part:
            r = _vec3(part["rot"], f"{where}.rot", problems)
            rot = r if r is not None else rot
        props, axis = _kind_properties(kind, part, where, problems)
        if axis != "y" and "rot" in part and any(rot):
            problems.append(f"{where}: rot cannot be combined with axis {axis!r}; use axis 'y' and rotate the part.")
        if axis != "y":
            rot = _AXIS_ROT[axis]
        if "visible" in part:
            if not isinstance(part["visible"], bool):
                problems.append(f"{where}.visible must be true or false.")
            else:
                props["Visible"] = part["visible"]
        mat_name = part.get("material")
        if mat_name is not None:
            if not isinstance(mat_name, str) or mat_name not in raw_materials:
                problems.append(f"{where}.material {mat_name!r} is not in materials ({', '.join(sorted(map(str, raw_materials))) or 'none defined'}).")
            elif mat_name in materials:
                props["Material"] = copy.deepcopy(materials[mat_name])
        props["PhysicsEnabled"] = False
        if len(problems) == n0 and name is not None and at is not None and group is not None:
            world = tuple(round(origin[k] + at[k], 6) for k in range(3))
            full = f"{group}{GROUP_PREFIX_SEP}{name}"
            if kind == "lamp":
                _expand_lamp(plan, full, world, rot, props, axis, part)  # type: ignore[arg-type]
                continue
            plan.parts.append(PartPlan(
                name=full, kind=kind, world=world,  # type: ignore[arg-type]
                rot=rot, properties=props, axis=axis))
    return (plan if not problems else None), problems


def _expand_lamp(plan: Plan, full: str, world: Tuple[float, float, float], rot: Tuple[float, float, float],
                 props: Dict[str, Any], axis: str, part: Mapping[str, Any]) -> None:
    """Append the two cylinders of a lamp to ``plan``: the dark body and the larger, luminous, hidden ``_lit`` shell."""
    lit_rgb = tuple(int(c) for c in part["color"])
    dark_rgb = tuple(int(c) for c in part["dark"]) if "dark" in part else LAMP_DARK_DEFAULT
    body = dict(props)
    body["Material"] = _lamp_material(dark_rgb, 0.0)  # type: ignore[arg-type]
    shell = dict(props)
    shell["Radius"] = round(float(props["Radius"]) * LAMP_LIT_SCALE, 6)
    shell["Length"] = round(float(props["Length"]) * LAMP_LIT_SCALE, 6)
    shell["Material"] = _lamp_material(lit_rgb, 1.0)  # type: ignore[arg-type]
    shell["Visible"] = False
    plan.parts.append(PartPlan(name=full, kind="cylinder", world=world, rot=rot, properties=body, axis=axis))
    plan.parts.append(PartPlan(name=full + LIT_SUFFIX, kind="cylinder", world=world, rot=rot, properties=shell, axis=axis))
    plan.lamps.append(LampPlan(name=full, lit=full + LIT_SUFFIX))


def normalise(data: Any) -> Plan:
    """Validate ``data`` and return the :class:`Plan`; raise ``invalid_value`` listing every problem.

    The refusal happens before anything is written; ``error.state['problems']`` holds the list.
    """
    plan, problems = _build(data)
    if problems or plan is None:
        raise refusal(problems)
    return plan


def refusal(problems: Sequence[str]) -> E3DError:
    """The ``invalid_value`` error for a list of parts-list problems."""
    shown = list(problems[:20])
    more = f" (and {len(problems) - 20} more)" if len(problems) > 20 else ""
    return E3DError(
        "invalid_value",
        f"The parts list has {len(problems)} problem(s): " + " ".join(f"[{i + 1}] {p}" for i, p in enumerate(shown))
        + more + f" {guard.NOTHING_WRITTEN}",
        hint="Fix the listed fields and run e3d_build(action='check') until problems is empty.",
        docs_anchor="invalid_value",
        state={"problems": list(problems)},
    )


class Parts:
    """Small builder for authors of parts lists; :meth:`to_dict` gives the JSON object ``e3d_build`` takes.

    ``Parts('Cell', origin=(0, 0, 0)).material('steel', (90, 90, 100)).box('plinth', at=(0, 0.05, 0), size=(2, 0.1, 1),
    material='steel').to_dict()``. Every method returns the builder. Nothing is validated until the list is checked.
    """

    def __init__(self, group: str, origin: Sequence[float] = (0, 0, 0), parent: Optional[str] = None) -> None:
        self.group = group
        self.origin = list(origin)
        self.parent = parent
        self._materials: Dict[str, Dict[str, Any]] = {}
        self._parts: List[Dict[str, Any]] = []

    def material(self, name: str, color: Sequence[int], reflectivity: float = 0.0, luminosity: float = 0.0,
                 transparency: float = 0.0) -> "Parts":
        """Define palette entry ``name`` (color is [r, g, b] 0..255; the other three are 0..1)."""
        self._materials[name] = {"color": list(color), "reflectivity": reflectivity, "luminosity": luminosity,
                                 "transparency": transparency}
        return self

    def _add(self, kind: str, name: str, at: Sequence[float], rot: Optional[Sequence[float]],
             material: Optional[str], visible: Optional[bool], **fields: Any) -> "Parts":
        part: Dict[str, Any] = {"kind": kind, "name": name, "at": list(at)}
        if rot is not None:
            part["rot"] = list(rot)
        if material is not None:
            part["material"] = material
        if visible is not None:
            part["visible"] = visible
        for key, value in fields.items():
            if value is not None:
                part[key] = list(value) if isinstance(value, tuple) else value
        self._parts.append(part)
        return self

    def box(self, name: str, at: Sequence[float], size: Sequence[float], rot: Optional[Sequence[float]] = None,
            material: Optional[str] = None, visible: Optional[bool] = None) -> "Parts":
        """Add a box of ``size`` [x, y, z] (Width, Height, Depth) centred at ``at``."""
        return self._add("box", name, at, rot, material, visible, size=list(size))

    def cylinder(self, name: str, at: Sequence[float], radius: float, length: float, axis: Optional[str] = None,
                 rot: Optional[Sequence[float]] = None, material: Optional[str] = None,
                 visible: Optional[bool] = None) -> "Parts":
        """Add a cylinder; ``axis`` is 'y' (upright, default), 'x' or 'z'."""
        return self._add("cylinder", name, at, rot, material, visible, radius=radius, length=length, axis=axis)

    def sphere(self, name: str, at: Sequence[float], radius: float, rot: Optional[Sequence[float]] = None,
               material: Optional[str] = None, visible: Optional[bool] = None) -> "Parts":
        """Add a sphere of ``radius`` centred at ``at``."""
        return self._add("sphere", name, at, rot, material, visible, radius=radius)

    def text(self, name: str, at: Sequence[float], text: str, height: float, billboard: Optional[bool] = None,
             rot: Optional[Sequence[float]] = None, material: Optional[str] = None,
             visible: Optional[bool] = None) -> "Parts":
        """Add a text label (``height`` is the line height; ``billboard`` makes it face the camera)."""
        return self._add("text", name, at, rot, material, visible, text=text, height=height, billboard=billboard)

    def lamp(self, name: str, at: Sequence[float], radius: float, length: float, color: Sequence[int],
             axis: Optional[str] = None, dark: Optional[Sequence[int]] = None, rot: Optional[Sequence[float]] = None,
             visible: Optional[bool] = None) -> "Parts":
        """Add a lamp: a dark body ``<group>__<name>`` plus a larger hidden lit shell ``<group>__<name>_lit``.

        ``color`` is the lit [r, g, b] 0..255; ``dark`` (default dark grey) is the body colour. Push wires the pair with
        ``e3db_lamp_wire``; bind ``<group>__<name>.Lit`` with ``e3d_tags bind``.
        """
        return self._add("lamp", name, at, rot, None, visible, radius=radius, length=length, axis=axis,
                         color=list(color), dark=list(dark) if dark is not None else None)

    def to_dict(self) -> Dict[str, Any]:
        """Return the parts list as a plain JSON-ready dict (a deep copy; later builder calls do not change it)."""
        out: Dict[str, Any] = {"group": self.group}
        if self.parent is not None:
            out["parent"] = self.parent
        out["origin"] = list(self.origin)
        out["materials"] = copy.deepcopy(self._materials)
        out["parts"] = copy.deepcopy(self._parts)
        return out
