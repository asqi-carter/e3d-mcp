"""``e3d_scene``: set what a source creates, the scene background and floor, and a texture on a visual, then read it back.

* ``load_type(creator, template, length?, width?, height?, conveyor?, verify_s=6)`` sets the first item of a load creator to create copies of ``template``. Assigning a
  factory stores a frozen copy (an ``XmlDocumentVisualFactory``) and removes the visual it was built from, and the copy
  only moves when ``IsLoad`` was on. So the service ``copy_visual``-s the template to ``<template>__load`` and calls
  ``e3db_set_load_factory(creator, template, snapshot)``; the template is left alone. The bridge makes the snapshot a
  load itself (``Props.IsLoad``, ``PhysicsEnabled`` and ``Visible`` true, read back) and sets ``IsLoad`` on the new factory.
  A refusal at any step deletes a left-over snapshot. A creator with no items, a visual that is not a load creator, a
  template that is a load in flight or a snapshot that is not a ``PhysicsObject`` is refused by the bridge with
  ``invalid_value`` and a load_type specific hint.
  Size: the bridge sizes the snapshot (given ``length``/``width``/``height`` in metres, else the template's
  own size through one per-primitive map: BoxVisual Width/Depth/Height, CylinderVisual 2*Radius/2*Radius/Length, SphereVisual
  2*Radius on all axes, any other type Length/Width/Height, else world bounds; unreadable and not given is ``invalid_value``;
  a cylinder load must have length == width, a sphere all three equal, a type with no size properties is refused), writes it before the
  factory, reads it back and replies ``load_size {length, width, height, source: given|template}``. ``conveyor`` (a
  visual name) refuses a target width above its Width. Verification (``verify_s``, 0 skips): ``e3db_loads`` census,
  ``e3db_run_for`` ``verify_s/2``, census, run again, census. ``motion {created, moved, max_displacement_m, size_ok,
  verify_s}``: ``moved`` means a new load moved over 0.05 m between the last two censuses, ``size_ok`` means every new
  load is within 5% of the target size. Nothing created, nothing moved or a wrong size is ``unverified`` with
  ``problems``. The reply says that model time advanced (``model_time``, ``note``).
* ``scene(top_color?, bottom_color?, show_floor?)`` writes ``Document.Scene`` (``e3db_scene``). Colours are ``'#RRGGBB'``
  or ``[r, g, b]`` (0-255). At least one value is required; values left out are not touched.
* ``texture(visual, image)`` puts an image on the visual's material (``e3db_apply_texture``). ``image`` is a file in the
  ``textures`` folder of the data folder (``E3D_DATA_DIR``), resolved by :mod:`service.datafiles`; the texture is added
  to the document once (a second call with the same file reuses it).
* ``get`` reads the scene (top and bottom colour, floor) and writes nothing: it calls ``e3db_scene`` with no values.

Every argument is validated before the bridge is called, so a refusal writes nothing. After a write the result is
compared with the bridge's read-back: ``status`` is ``ok`` only when every value matches, else ``unverified`` with the
differences in ``problems``. Each call writes one audit line (names only, never colours).
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from service import core, datafiles, guard
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

SCENE_ACTIONS = ("load_type", "scene", "texture", "get")
LOAD_FACTORY_TOOL = "e3db_set_load_factory"
#: Hint for an ``invalid_value`` refusal of load_type (not the generic invariant-culture hint).
LOAD_TYPE_HINT = ("load_type needs creator = a load creator (a source with Items) and template = a physics visual "
                  "(a box, conveyor or other PhysicsObject) that is not a running load; use e3d_find for the exact names.")
SNAPSHOT_SUFFIX = "__load"
LOADS_TOOL = "e3db_loads"
#: Default model seconds of the load_type movement check (two runs of half each); 0 skips it.
DEFAULT_VERIFY_S = 6.0
#: Most model seconds of the movement check (the run-for tool takes at most 600 per run).
MAX_VERIFY_S = 1200.0
#: The model advances in ticks of 1/32 s; a run that is not a whole number of ticks stalls.
TICK_S = 1.0 / 32.0
#: A new load counts as moved when it is displaced more than this between the last two censuses (metres).
MOVED_MIN_M = 0.05
#: A created load's size must be within this fraction of the target size.
SIZE_TOLERANCE = 0.05
#: Factory types that mean the creator now holds a usable factory (a frozen copy, or a live reference).
LOAD_FACTORY_TYPES = ("XmlDocumentVisualFactory", "VisualFactoryFromVisual")
SCENE_TOOL = "e3db_scene"
TEXTURE_TOOL = "e3db_apply_texture"
TEXTURE_SUBFOLDER = "textures"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp")
#: Argument names that belong to each action; any other given argument is refused.
ACTION_ARGS: Dict[str, frozenset] = {
    "load_type": frozenset({"creator", "template", "length", "width", "height", "conveyor", "verify_s"}),
    "scene": frozenset({"top_color", "bottom_color", "show_floor"}),
    "texture": frozenset({"visual", "image"}),
    "get": frozenset(),
}


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _unexpected(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


def normalise_color(value: Any, name: str) -> str:
    """Return ``value`` as upper-case ``'#RRGGBB'``, or raise ``invalid_value``.

    Accepts ``'#RRGGBB'`` text or a list of three integers 0-255 (booleans are refused).
    """
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 7 and text[0] == "#" and all(c in "0123456789abcdefABCDEF" for c in text[1:]):
            return text.upper()
    elif isinstance(value, (list, tuple)) and len(value) == 3 \
            and all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 255 for c in value):
        return "#{:02X}{:02X}{:02X}".format(*value)
    raise _invalid(f"{name} must be '#RRGGBB' or [r, g, b] with each 0-255 (got {value!r}).",
                   "Example: top_color='#1E90FF' or top_color=[30, 144, 255].")


def _metres(value: Any, name: str) -> float:
    """Return ``value`` as a positive finite number of metres, or raise ``invalid_value``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise _invalid(f"{name} must be a positive number of metres (got {value!r}).",
                       "Example: length=0.4, width=0.3, height=0.2.")
    return float(value)


def _verify_s(value: Any) -> float:
    """Return the movement-check time: ``DEFAULT_VERIFY_S`` when None, 0 to skip, else a time whose half is a whole number of ticks."""
    if value is None:
        return DEFAULT_VERIFY_S
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 0 <= value <= MAX_VERIFY_S:
        raise _invalid(f"verify_s must be 0 (skip) or a number of model seconds up to {MAX_VERIFY_S:g} (got {value!r}).",
                       "verify_s=6 (the default) runs 3 model-s twice; verify_s=0 skips the movement check.")
    ticks = value / 2 / TICK_S
    if value > 0 and abs(ticks - round(ticks)) > 1e-6:
        raise _invalid(f"verify_s/2 = {value / 2:g} s is not a whole number of 1/32 s ticks (the model stalls on any other step).",
                       "Use a verify_s whose half is a multiple of 0.03125 s, for example 2, 4, 6 or 8; 0 skips the check.")
    return float(value)


def _name_arg(value: Any, name: str, action: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{name} is required for {action} and must be a visual name.",
                       "Use the exact visual name from e3d_find.")
    return value.strip()


def validate(config: Config, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the arguments of ``action`` and return the bridge arguments; raise ``invalid_value`` on any problem.

    Nothing is sent to the bridge here. An argument that does not belong to ``action`` is refused, ``texture`` resolves
    ``image`` inside the ``textures`` folder (absolute paths, ``..`` and a missing file are refused), and ``scene``
    needs at least one value. ``get`` takes no arguments.
    """
    if action not in SCENE_ACTIONS:
        raise E3DError("invalid_value", f"Unknown action {action!r}. {guard.NOTHING_WRITTEN}",
                       hint=f"action is one of: {', '.join(SCENE_ACTIONS)}.", docs_anchor="invalid_value",
                       did_you_mean=list(SCENE_ACTIONS))
    stray = sorted(k for k, v in args.items() if v is not None and k not in ACTION_ARGS[action])
    if stray:
        raise _invalid(f"{action} does not take {', '.join(stray)}.",
                       f"{action} takes: {', '.join(sorted(ACTION_ARGS[action])) or 'no arguments'}.")
    if action == "load_type":
        out_lt: Dict[str, Any] = {"creator": _name_arg(args.get("creator"), "creator", action),
                                  "template": _name_arg(args.get("template"), "template", action)}
        for dim in ("length", "width", "height"):
            if args.get(dim) is not None:
                out_lt[dim] = _metres(args[dim], dim)
        if args.get("conveyor") is not None:
            out_lt["conveyor"] = _name_arg(args["conveyor"], "conveyor", action)
        out_lt["verify_s"] = _verify_s(args.get("verify_s"))
        return out_lt
    if action == "texture":
        visual = _name_arg(args.get("visual"), "visual", action)
        image = args.get("image")
        if not isinstance(image, str) or not image.strip():
            raise _invalid("image is required for texture: a file name in the textures folder.",
                           "Example: image='logo.png' reads textures/logo.png in the data folder.")
        if not image.lower().endswith(IMAGE_EXTENSIONS):
            raise _invalid(f"image must be one of {', '.join(IMAGE_EXTENSIONS)}.")
        path = datafiles.resolve(config, TEXTURE_SUBFOLDER, image)
        return {"visual": visual, "imagePath": str(path)}
    if action == "scene":
        out: Dict[str, Any] = {}
        if args.get("top_color") is not None:
            out["topColor"] = normalise_color(args["top_color"], "top_color")
        if args.get("bottom_color") is not None:
            out["bottomColor"] = normalise_color(args["bottom_color"], "bottom_color")
        if args.get("show_floor") is not None:
            if not isinstance(args["show_floor"], bool):
                raise _invalid("show_floor must be true or false.")
            out["showFloor"] = args["show_floor"]
        if not out:
            raise _invalid("scene needs at least one of top_color, bottom_color, show_floor.",
                           "Use action='get' to read the scene.")
        return out
    return {}


def _dict(payload: Any, tool: str) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise _unexpected(tool)
    return payload


def _verdict(action: str, evidence: Dict[str, Any], problems: List[str]) -> Dict[str, Any]:
    """Return the result: ``ok`` when no problem was found, else ``unverified`` listing ``problems``."""
    out: Dict[str, Any] = {"status": "unverified" if problems else "ok", "action": action, **evidence}
    if problems:
        out["problems"] = problems
    return out


def _step(up: Upstream, tool: str, args: Dict[str, Any], what: str) -> Any:
    """Call a built-in upstream tool once; a failure raises the typed error. Returns the reply value."""
    res = up.call(tool, args)
    if not res.ok:
        raise core.bridge_error(res.error_message or f"{tool} failed ({what})", upstream=up)
    return res.value


def _find(up: Upstream, name: str) -> Optional[Dict[str, Any]]:
    """The ``find_visual`` reply for ``name`` (``{Name, Id, WorldLocation, ...}``), or None when there is no such visual."""
    res = up.call("find_visual", {"idOrName": name})
    if not res.ok or not isinstance(res.value, dict) or not res.value.get("Id"):
        return None
    return res.value


def _drop_snapshot(up: Upstream, snapshot: str) -> None:
    """Best effort: delete the snapshot copy if it is still in the model. Never raises (the caller is already failing)."""
    try:
        if _find(up, snapshot) is not None:
            up.call("delete_visual", {"visualName": snapshot})
    except Exception:  # noqa: BLE001 - cleanup must not hide the original refusal
        pass


def _make_snapshot(up: Upstream, template: str, snapshot: str) -> None:
    """Copy ``template`` to ``snapshot`` with ``copy_visual`` only; the bridge makes the copy a load."""
    source = _find(up, template)
    if source is None:
        raise E3DError("unknown_argument", f"Visual '{template}' not found. {guard.NOTHING_WRITTEN}",
                       hint="Use e3d_find to get the exact visual name.", docs_anchor="unknown_argument")
    modifier: Dict[str, Any] = {"Name": snapshot}
    if source.get("WorldLocation"):
        modifier["WorldLocation"] = source["WorldLocation"]
    _step(up, "copy_visual", {"copyVisuals": [{"Name": source.get("Name", template), "Id": source["Id"],
                                               "CopyModifier": modifier}]}, f"copy {template}")
    if _find(up, snapshot) is None:
        raise E3DError("app_not_responding", f"The snapshot '{snapshot}' was not found after it was copied.",
                       hint=core._HINTS["app_not_responding"], docs_anchor="app_not_responding")


class _NoAudit:
    """Audit sink for the verification runs: the one ``e3d_scene`` audit line covers them."""

    def record(self, *args: Any, **kwargs: Any) -> None:
        """Discard the line."""


_NO_AUDIT = _NoAudit()
_VEC = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def _location(value: Any) -> Optional[Tuple[float, float, float]]:
    """Parse a bridge location (``'(x,y,z)'`` or ``[x, y, z]``) into three floats, or None."""
    if isinstance(value, str):
        nums = _VEC.findall(value)
    elif isinstance(value, (list, tuple)):
        nums = list(value)
    else:
        return None
    try:
        x, y, z = (float(n) for n in nums)
    except (TypeError, ValueError):
        return None
    return (x, y, z)


def _size_tuple(value: Any) -> Optional[Tuple[float, float, float]]:
    """``{length, width, height}`` as a tuple, or None when any is missing or not a number."""
    if not isinstance(value, dict):
        return None
    try:
        return (float(value["length"]), float(value["width"]), float(value["height"]))
    except (KeyError, TypeError, ValueError):
        return None


def _census(up: Upstream) -> Dict[str, Dict[str, Any]]:
    """``e3db_loads`` as ``{name: {location, size}}``; a reply that is not a list of objects is ``bridge_outdated``."""
    payload = core._call_bridge(up, LOADS_TOOL, {}, "loads")
    if isinstance(payload, dict) and isinstance(payload.get("loads"), list):
        payload = payload["loads"]
    if not isinstance(payload, list) or not all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in payload):
        raise _unexpected(LOADS_TOOL)
    return {x["name"]: {"location": _location(x.get("location")), "size": _size_tuple(x.get("size"))} for x in payload}


def _run_half(up: Upstream, seconds: float, times: List[float], problems: List[str]) -> None:
    """Advance the model ``seconds`` with the run-for tool; record its start and end time, and a problem if it fell short."""
    res = core.run_sim(up, _NO_AUDIT, "for", seconds=seconds)  # type: ignore[arg-type]
    for key in ("t0", "t1"):
        if isinstance(res.get(key), (int, float)):
            times.append(float(res[key]))
    if not res.get("verified"):
        problems.append(f"the model did not reach the end of a {seconds:g} s run (t1={res.get('t1')!r})")


def _verify_motion(up: Upstream, verify_s: float, target: Optional[Tuple[float, float, float]]) -> Dict[str, Any]:
    """Census, run ``verify_s/2``, census, run again, census; return ``{motion, problems, model_time}``.

    ``created`` counts loads that appeared after the first census; ``moved`` counts those of them that sit more than
    ``MOVED_MIN_M`` from where the second census saw them; ``size_ok`` is true when every created load is within
    ``SIZE_TOLERANCE`` of ``target``. A bridge error part-way is reported as a problem, not raised: the factory is already set.
    """
    motion: Dict[str, Any] = {"created": None, "moved": None, "max_displacement_m": None, "size_ok": None, "verify_s": verify_s}
    problems: List[str] = []
    times: List[float] = []
    censuses: List[Dict[str, Dict[str, Any]]] = []
    try:
        censuses.append(_census(up))
        _run_half(up, verify_s / 2, times, problems)
        censuses.append(_census(up))
        _run_half(up, verify_s / 2, times, problems)
        censuses.append(_census(up))
    except E3DError as exc:
        problems.append(f"the movement check stopped early: {exc.code}: {exc.message}")
    model_time: Dict[str, Any] = {"advanced": bool(times), "t0": times[0] if times else None, "t1": times[-1] if times else None}
    if len(censuses) < 3:
        return {"motion": motion, "problems": problems, "model_time": model_time}
    before, mid, last = censuses
    created = {n: v for n, v in {**mid, **last}.items() if n not in before}
    max_disp = 0.0
    moved = 0
    for name in created:
        a, b = (mid.get(name) or {}).get("location"), (last.get(name) or {}).get("location")
        if a is None or b is None:
            continue
        d = math.dist(a, b)
        max_disp = max(max_disp, d)
        if d > MOVED_MIN_M:
            moved += 1
    sizes_ok = bool(created) and target is not None and all(
        v["size"] is not None and all(abs(got - want) <= SIZE_TOLERANCE * want for got, want in zip(v["size"], target))
        for v in created.values())
    motion.update(created=len(created), moved=moved, max_displacement_m=round(max_disp, 4), size_ok=sizes_ok)
    if not created:
        problems.append(f"no load was created in {verify_s:g} model seconds (the source may be off, blocked or out of loads)")
    else:
        if not moved:
            problems.append(f"no new load moved more than {MOVED_MIN_M:g} m between the last two censuses "
                            f"(max displacement {max_disp:.3f} m); is the load on a running conveyor?")
        if not sizes_ok:
            want = "an unknown size" if target is None else "x".join(f"{x:g}" for x in target)
            got = "; ".join(f"{n}: {'x'.join(f'{x:g}' for x in v['size']) if v['size'] else 'unreadable'}" for n, v in created.items())
            problems.append(f"a created load is not within {SIZE_TOLERANCE:.0%} of the target size {want} m ({got})")
    return {"motion": motion, "problems": problems, "model_time": model_time}


def _load_type(up: Upstream, args: Dict[str, Any]) -> Dict[str, Any]:
    verify_s = args["verify_s"]
    args = {k: v for k, v in args.items() if k != "verify_s"}
    snapshot = f"{args['template']}{SNAPSHOT_SUFFIX}"
    if _find(up, snapshot) is not None:  # not ours: refuse without deleting it
        raise _invalid(f"'{snapshot}' already exists (a left-over snapshot).",
                       f"Delete '{snapshot}' from the model, then call load_type again.")
    try:
        _make_snapshot(up, args["template"], snapshot)
        payload = _dict(core._call_bridge(up, LOAD_FACTORY_TOOL, {**args, "snapshot": snapshot}, args["creator"]),
                        LOAD_FACTORY_TOOL)
    except E3DError as exc:
        _drop_snapshot(up, snapshot)
        if exc.code == "invalid_value":
            exc.hint = LOAD_TYPE_HINT
        raise
    problems: List[str] = []
    if payload.get("factory_type") not in LOAD_FACTORY_TYPES:
        problems.append(f"the read-back factory is {payload.get('factory_type')!r}, "
                        f"not one of {', '.join(LOAD_FACTORY_TYPES)}")
    if payload.get("template_exists") is not True:
        problems.append(f"the template {args['template']!r} is no longer in the model")
    target = _size_tuple(payload.get("load_size"))
    if target is None:
        problems.append("the bridge reply has no load_size, so the load size was not read back")
    evidence = {k: payload.get(k) for k in ("creator", "template", "snapshot", "items", "before", "factory",
                                            "factory_type", "from_visual", "template_exists", "snapshot_consumed",
                                            "snapshot_is_load", "factory_is_load", "load_size")}
    evidence["snapshot"] = payload.get("snapshot") or snapshot
    if verify_s > 0:
        checked = _verify_motion(up, verify_s, target)
        problems.extend(checked["problems"])
        evidence["motion"] = checked["motion"]
        evidence["model_time"] = checked["model_time"]
        t = checked["model_time"]
        evidence["note"] = (f"Model time advanced from {t['t0']:g} to {t['t1']:g} s while the load movement was checked "
                            f"(verify_s={verify_s:g}); the model was not reset." if t["advanced"] else
                            "The movement check stopped before model time advanced.")
    else:
        evidence["motion"] = {"created": None, "moved": None, "max_displacement_m": None, "size_ok": None, "verify_s": 0.0}
        evidence["model_time"] = {"advanced": False, "t0": None, "t1": None}
        evidence["note"] = "verify_s=0: the movement check was skipped; model time did not advance."
    return _verdict("load_type", evidence, problems)


def _scene_evidence(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"top_color": payload.get("top_color"), "bottom_color": payload.get("bottom_color"),
            "show_floor": payload.get("show_floor")}


def _scene(up: Upstream, args: Dict[str, Any]) -> Dict[str, Any]:
    payload = _dict(core._call_bridge(up, SCENE_TOOL, args, "Scene"), SCENE_TOOL)
    problems: List[str] = []
    for arg, key in (("topColor", "top_color"), ("bottomColor", "bottom_color"), ("showFloor", "show_floor")):
        if arg not in args:
            continue
        got = payload.get(key)
        same = str(got).upper() == str(args[arg]).upper() if isinstance(args[arg], str) else got is args[arg]
        if not same:
            problems.append(f"{key}: wrote {args[arg]!r} but read back {got!r}")
    return _verdict("scene", _scene_evidence(payload), problems)


def _get(up: Upstream) -> Dict[str, Any]:
    payload = _dict(core._call_bridge(up, SCENE_TOOL, {}, "Scene"), SCENE_TOOL)
    return {"status": "ok", "action": "get", **_scene_evidence(payload)}


def _texture(up: Upstream, args: Dict[str, Any]) -> Dict[str, Any]:
    payload = _dict(core._call_bridge(up, TEXTURE_TOOL, args, args["visual"]), TEXTURE_TOOL)
    problems: List[str] = []
    if not payload.get("texture") or payload.get("applied") != payload.get("texture"):
        problems.append(f"the material reads back texture {payload.get('applied')!r}, expected {payload.get('texture')!r}")
    evidence = {k: payload.get(k) for k in ("visual", "texture", "added", "textures", "applied", "width", "height")}
    return _verdict("texture", evidence, problems)


def run_scene(
    up: Upstream,
    audit: AuditLog,
    config: Config,
    action: str,
    creator: Optional[str] = None,
    template: Optional[str] = None,
    top_color: Any = None,
    bottom_color: Any = None,
    show_floor: Optional[bool] = None,
    visual: Optional[str] = None,
    image: Optional[str] = None,
    length: Optional[float] = None,
    width: Optional[float] = None,
    height: Optional[float] = None,
    conveyor: Optional[str] = None,
    verify_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Run an ``e3d_scene`` action through the guard, the bridge and one audit line.

    Returns ``{status, action, ...evidence}``: ``load_type`` gives ``{creator, template, snapshot, items, before, factory,
    factory_type, from_visual, template_exists, snapshot_consumed, snapshot_is_load, factory_is_load, load_size,
    motion {created, moved, max_displacement_m, size_ok, verify_s}, model_time, note}`` (``verify_s`` defaults to 6, 0 skips
    the movement check, and a check runs the model, so model time advances), ``scene`` and ``get`` give ``{top_color, bottom_color, show_floor}``, ``texture`` gives
    ``{visual, texture, added, textures, applied, width, height}``. ``status`` is ``unverified`` (with ``problems``) when
    the read-back differs from the request. Refusals are typed :class:`E3DError`: ``invalid_value`` (bad action,
    argument, colour, image path, a creator with no items), ``unknown_argument`` (unknown argument name or visual), and
    the bridge errors. Every call writes one audit line; ``get`` is recorded as a read.
    """
    started = time.monotonic()
    outcome, code = "error", None
    given = {"creator": creator, "template": template, "top_color": top_color, "bottom_color": bottom_color,
             "show_floor": show_floor, "visual": visual, "image": image, "length": length, "width": width,
             "height": height, "conveyor": conveyor, "verify_s": verify_s}
    names = creator if action == "load_type" else visual if action == "texture" else action
    target = f"{action}:{names}" if isinstance(names, str) and names and names != action else str(action)
    try:
        guard.check_mutation("e3d_scene", {"action": action, **given})
        args = validate(config, action, given)
        if action == "load_type":
            result = _load_type(up, args)
        elif action == "scene":
            result = _scene(up, args)
        elif action == "texture":
            result = _texture(up, args)
        else:
            result = _get(up)
        outcome = "read" if action == "get" else result["status"]
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_scene", target, outcome, code=code, ms=(time.monotonic() - started) * 1000)
