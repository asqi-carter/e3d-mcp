"""``e3d_build``: build a group of primitives in the open model from a parts list, in batches, and verify it.

Method: one hidden template per primitive (``E3D_BuildKit_<Kind>``, made once per document from the built-in
``_e3d_Basics`` catalog and moved below the floor, because new catalog items land on top of an existing item).
``push`` deletes the group, recreates the container as a copy of the ``Visual`` template, then creates every part with
``copy_visual`` in batches of sixty (``Name``, ``WorldLocation``, ``WorldRotationDegrees``, ``ParentId``,
``Properties``). A census (``e3db_group_census``) before and after is the evidence: ``status`` is ``ok`` only when every
part sits under the group within one millimetre of its requested world location and nothing named ``<group>__*``
is left elsewhere (an orphan).

A ``lamp`` part expands to two cylinders (body and hidden lit shell). After the census verifies them, ``push`` calls
``e3db_lamp_wire`` once per lamp (adds the ``Lit`` custom property and the hook that sets the shell's ``Visible``); a wire
failure makes the status ``partial``.

Actions: ``check`` (validate only), ``push``, ``census`` (read-only) and ``remove``.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from service import core, datafiles, guard, parts as parts_mod
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

BUILD_ACTIONS = ("check", "push", "census", "remove")
CENSUS_TOOL = "e3db_group_census"
LAMP_WIRE_TOOL = "e3db_lamp_wire"
LAMP_PROPERTY = "Lit"
CATALOG = "_e3d_Basics"
#: Template kind -> catalog item name. ``Visual`` is the group container.
TEMPLATE_ITEMS: Dict[str, str] = {
    "Box": "BoxVisual", "Cylinder": "CylinderVisual", "Sphere": "SphereVisual", "Text": "TextVisual", "Visual": "Visual",
}
#: Where the templates are parked (below the floor, out of sight).
TEMPLATE_LOCATION = (0.0, -100.0, 0.0)
BATCH_SIZE = 60
#: A part is in place when each axis of its world location is within one millimetre.
TOLERANCE_M = 0.001
#: Wall seconds for one upstream call in a push.
CALL_TIMEOUT_S = 120.0
MAX_FILE_BYTES = 5 * 1024 * 1024

_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_VEC = re.compile(rf"^\s*\(?\s*({_NUM})\s*,\s*({_NUM})\s*,\s*({_NUM})\s*\)?\s*$")


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _unexpected(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


def _fmt(v: float) -> str:
    text = f"{v:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def fmt_vec(v: Tuple[float, float, float]) -> str:
    """Render a vector as the invariant-culture ``(x,y,z)`` text the upstream tools take."""
    return f"({_fmt(v[0])},{_fmt(v[1])},{_fmt(v[2])})"


def parse_vec(text: Any) -> Optional[Tuple[float, float, float]]:
    """Parse ``(x, y, z)`` text into floats, or None."""
    m = _VEC.match(text) if isinstance(text, str) else None
    return (float(m[1]), float(m[2]), float(m[3])) if m else None


def template_name(kind: str) -> str:
    """Template visual name for a kind (``Box`` -> ``E3D_BuildKit_Box``)."""
    return f"{parts_mod.TEMPLATE_PREFIX}{kind}"


# ---- input ----

def _load_parts(config: Config, parts: Any, parts_file: Any) -> Any:
    """Return the parts object from ``parts`` or ``parts_file`` (exactly one), or raise ``invalid_value``."""
    if (parts is None) == (parts_file is None):
        raise _invalid("give exactly one of parts (the object inline) or parts_file (a file in the parts folder).",
                       "Example: parts_file='demo_cell' reads parts/demo_cell.json in the data folder.")
    if parts is not None:
        return parts
    if not isinstance(parts_file, str) or not parts_file.strip():
        raise _invalid("parts_file must be the name of a file in the parts folder.")
    name = parts_file if parts_file.lower().endswith(".json") else parts_file + ".json"
    path = datafiles.resolve(config, "parts", name)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise _invalid(f"{name!r} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _invalid(f"{name!r} is not readable JSON ({exc}).") from None


def _with_group(data: Any, group: Optional[str]) -> Any:
    """Return ``data`` with its ``group`` replaced by ``group`` when one is given."""
    if group is not None and isinstance(data, Mapping):
        return {**data, "group": group}
    return data


def _group_arg(group: Any, action: str) -> str:
    if not isinstance(group, str) or not group.strip():
        raise _invalid(f"group is required for {action}.", "Pass the group name, e.g. group='Cell'.")
    if not parts_mod._GROUP_RE.match(group) or parts_mod.GROUP_PREFIX_SEP in group \
            or group.startswith(parts_mod.TEMPLATE_PREFIX):
        raise _invalid(f"group {group!r} is not a valid build group name.",
                       "Letters, digits and '_', starting with a letter; no '__'; never an E3D_BuildKit_ name.")
    return group


# ---- upstream helpers ----

def _call(up: Upstream, tool: str, args: Dict[str, Any], what: str, timeout_s: float = CALL_TIMEOUT_S) -> Any:
    """Call an upstream tool; a failure raises the typed error. Returns ``res.value``."""
    res = up.call(tool, args, timeout_s=timeout_s)
    if not res.ok:
        raise core.bridge_error(res.error_message or f"{tool} failed ({what})", upstream=up)
    return res.value


def _enumerate(up: Upstream) -> List[Dict[str, Any]]:
    value = _call(up, "enumerate_document", {}, "enumerate")
    if not isinstance(value, list):
        raise _unexpected("enumerate_document")
    return [v for v in value if isinstance(v, dict)]


def census(up: Upstream, group: str) -> Dict[str, Any]:
    """Read ``e3db_group_census`` for ``group``: ``{group, exists, id, children, foreign, orphans}``."""
    payload = core._call_bridge(up, CENSUS_TOOL, {"group": group}, group)
    if not isinstance(payload, dict) or not isinstance(payload.get("children"), list) \
            or not isinstance(payload.get("foreign"), list) or not isinstance(payload.get("orphans"), list):
        raise _unexpected(CENSUS_TOOL)
    return payload


def _find_id(up: Upstream, name: str) -> Optional[str]:
    """Id of the visual called ``name`` (``find_visual``), or None when it does not exist."""
    res = up.call("find_visual", {"idOrName": name}, timeout_s=CALL_TIMEOUT_S)
    if not res.ok or not isinstance(res.value, dict) or not res.value.get("Id"):
        return None
    return str(res.value["Id"])


def ensure_templates(up: Upstream, kinds: List[str]) -> Dict[str, Dict[str, str]]:
    """Find or create the hidden templates for ``kinds``; return ``{kind: {name, id}}``.

    A missing template is added from the ``_e3d_Basics`` catalog (the new visual is the one whose Id was not in the
    document before the call), renamed ``E3D_BuildKit_<Kind>`` and moved below the floor with ``modify_visual``.
    """
    known = _enumerate(up)
    out: Dict[str, Dict[str, str]] = {}
    for kind in kinds:
        name = template_name(kind)
        found = next((v for v in known if v.get("Name") == name), None)
        if found is None:
            before = {v.get("Id") for v in known}
            _call(up, "add_catalog_item", {"items": [{"CatalogName": CATALOG, "CatalogItemName": TEMPLATE_ITEMS[kind],
                                                      "Count": 1}]}, f"create template {name}")
            known = _enumerate(up)
            fresh = [v for v in known if v.get("Id") not in before]
            if len(fresh) != 1:
                raise E3DError("app_not_responding",
                               f"Adding catalog item {TEMPLATE_ITEMS[kind]} for {name} created {len(fresh)} visuals, expected 1.",
                               hint="Check the model for stray visuals and that the _e3d_Basics catalog is loaded.",
                               docs_anchor="app_not_responding")
            _call(up, "modify_visual", {"visualInfos": [{"Id": fresh[0]["Id"], "Name": name,
                                                         "WorldLocation": fmt_vec(TEMPLATE_LOCATION)}]},
                  f"park template {name}")
            known = _enumerate(up)
            found = next((v for v in known if v.get("Id") == fresh[0]["Id"]), None)
            if found is None or found.get("Name") != name:
                raise E3DError("app_not_responding", f"Template {name} was not renamed.",
                               hint=core._HINTS["app_not_responding"], docs_anchor="app_not_responding")
        out[kind] = {"name": name, "id": str(found.get("Id"))}
    return out


def _delete_group(up: Upstream, group: str, state: Dict[str, Any]) -> int:
    """Delete the group and anything named ``<group>__*`` that survived it; return the delete calls made."""
    calls = 0
    if state.get("exists"):
        _call(up, "delete_visual", {"visualName": group}, f"delete {group}")
        calls += 1
        state = census(up, group)
    for name in list(state.get("orphans") or []):
        _call(up, "delete_visual", {"visualName": name}, f"delete {name}")
        calls += 1
    return calls


# ---- push ----

def _verify(plan: parts_mod.Plan, after: Mapping[str, Any]) -> Tuple[List[str], List[Dict[str, Any]], List[str]]:
    """Compare the census with the plan: ``(missing, misplaced, orphans)``."""
    seen: Dict[str, Any] = {}
    for child in after.get("children") or []:
        if isinstance(child, dict):
            seen[str(child.get("name"))] = child.get("location")
    missing: List[str] = []
    misplaced: List[Dict[str, Any]] = []
    for p in plan.parts:
        if p.name not in seen:
            missing.append(p.name)
            continue
        got = parse_vec(seen[p.name])
        if got is None or any(abs(got[i] - p.world[i]) > TOLERANCE_M + 1e-9 for i in range(3)):
            misplaced.append({"name": p.name, "expected": list(p.world), "observed": seen[p.name]})
    return missing, misplaced, [str(o) for o in after.get("orphans") or []]


def _part_item(p: parts_mod.PartPlan, templates: Mapping[str, Mapping[str, str]], container_id: str) -> Dict[str, Any]:
    tpl = templates[p.kind.capitalize()]
    return {
        "Name": tpl["name"], "Id": tpl["id"],
        "CopyModifier": {
            "Name": p.name, "WorldLocation": fmt_vec(p.world), "WorldRotationDegrees": fmt_vec(p.rot),
            "ParentId": container_id, "Properties": p.properties,
        },
    }


def _wire_lamps(up: Upstream, plan: parts_mod.Plan, build_ok: bool) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Wire every lamp with ``e3db_lamp_wire``; return ``(lamps, errors)``.

    Each entry is ``{name, lit, property, hook, verified}`` (plus ``error`` when it failed or was skipped). Nothing is
    wired when the primitives did not verify: the bridge would refuse a visual that is missing.
    """
    lamps: List[Dict[str, Any]] = []
    errors: List[str] = []
    for lp in plan.lamps:
        entry: Dict[str, Any] = {"name": lp.name, "lit": lp.lit, "property": LAMP_PROPERTY, "hook": None, "verified": False}
        if not build_ok:
            entry["error"] = "not wired: the primitives were not verified."
        else:
            try:
                payload = core._call_bridge(up, LAMP_WIRE_TOOL, {"visual": lp.name, "lit": lp.lit}, lp.name)
                if not isinstance(payload, dict):
                    raise _unexpected(LAMP_WIRE_TOOL)
                entry["hook"] = payload.get("hook")
                entry["verified"] = bool(payload.get("hook")) and payload.get("property") == LAMP_PROPERTY \
                    and payload.get("visual") == lp.name and payload.get("lit") == lp.lit
                if not entry["verified"]:
                    entry["error"] = f"{LAMP_WIRE_TOOL} reply does not confirm the wire: {json.dumps(payload)[:300]}"
            except E3DError as exc:
                entry["error"] = exc.message
        if entry.get("error") and build_ok:
            errors.append(f"lamp {lp.name}: {entry['error']}"[:500])
        lamps.append(entry)
    return lamps, errors


def push(up: Upstream, plan: parts_mod.Plan, replace: bool) -> Dict[str, Any]:
    """Build ``plan`` in the open model and verify it; see the module docstring for the steps."""
    started = time.monotonic()
    group = plan.group
    parent_id: Optional[str] = None
    if plan.parent:
        parent_id = _find_id(up, plan.parent)
        if parent_id is None:
            raise _invalid(f"parent {plan.parent!r} was not found in the model.", "Use e3d_find to get the exact visual name.")
    before = census(up, group)
    foreign = [str(f) for f in before["foreign"]]
    if before.get("exists") and foreign and not replace:
        raise E3DError(
            "invalid_value",
            f"Group {group!r} has {len(foreign)} child(ren) this tool did not create (not named {group}__*): "
            f"{', '.join(foreign[:10])}{' ...' if len(foreign) > 10 else ''}. Pushing would delete them. {guard.NOTHING_WRITTEN}",
            hint="Pick another group name, or pass replace=True to delete the group with everything in it.",
            docs_anchor="invalid_value", state={"foreign": foreign})
    kinds = sorted({p.kind.capitalize() for p in plan.parts} | {"Visual"})
    templates = ensure_templates(up, kinds)
    if _delete_group(up, group, before):
        leftover = census(up, group)
        if leftover.get("exists") or leftover.get("orphans"):
            raise E3DError("app_not_responding",
                           f"Group {group!r} is still in the model after delete_visual ({len(leftover.get('orphans') or [])} "
                           f"stray part(s)). Nothing was built.",
                           hint="Run e3d_build(action='census', group=...) and remove the leftovers by hand.",
                           docs_anchor="app_not_responding")
    container: Dict[str, Any] = {"Name": templates["Visual"]["name"], "Id": templates["Visual"]["id"],
                                 "CopyModifier": {"Name": group, "WorldLocation": fmt_vec(plan.origin)}}
    if parent_id:
        container["CopyModifier"]["ParentId"] = parent_id
    _call(up, "copy_visual", {"copyVisuals": [container]}, f"create container {group}")
    container_id = _find_id(up, group)
    if container_id is None:
        raise E3DError("app_not_responding", f"Container {group!r} was not found after it was copied.",
                       hint=core._HINTS["app_not_responding"], docs_anchor="app_not_responding")
    batches = 0
    errors: List[str] = []
    for start in range(0, len(plan.parts), BATCH_SIZE):
        items = [_part_item(p, templates, container_id) for p in plan.parts[start:start + BATCH_SIZE]]
        res = up.call("copy_visual", {"copyVisuals": items}, timeout_s=CALL_TIMEOUT_S)
        batches += 1
        if not res.ok:
            errors.append(f"batch {batches}: {res.error_message}"[:500])
            break  # batches are not atomic; stop, then report what the census finds
    after = census(up, group)
    missing, misplaced, orphans = _verify(plan, after)
    ok = not missing and not misplaced and not orphans and not errors
    lamps, lamp_errors = _wire_lamps(up, plan, ok) if plan.lamps else ([], [])
    status = "ok" if ok else "unverified"
    if ok and lamp_errors:
        status = "partial"
    out: Dict[str, Any] = {
        "status": status, "group": group, "parts": len(plan.parts), "batches": batches,
        "wall_ms": round((time.monotonic() - started) * 1000, 1),
        "missing": missing, "misplaced": misplaced, "orphans": orphans,
    }
    if plan.lamps:
        out["lamps"] = lamps
    if errors or lamp_errors:
        out["errors"] = errors + lamp_errors
    return out


def remove(up: Upstream, group: str, replace: bool = False) -> Dict[str, Any]:
    """Delete ``group`` (and stray ``<group>__*`` visuals) unless it has foreign children; verify it is gone."""
    started = time.monotonic()
    before = census(up, group)
    foreign = [str(f) for f in before["foreign"]]
    if before.get("exists") and foreign and not replace:
        raise E3DError(
            "invalid_value",
            f"Group {group!r} has {len(foreign)} child(ren) this tool did not create: {', '.join(foreign[:10])}. "
            f"Removing it would delete them. {guard.NOTHING_WRITTEN}",
            hint="Move those children out first, or pass replace=True to delete the group with everything in it.",
            docs_anchor="invalid_value", state={"foreign": foreign})
    deleted = _delete_group(up, group, before)
    after = census(up, group)
    gone = not after.get("exists") and not after.get("orphans")
    return {"status": "ok" if gone else "unverified", "action": "remove", "group": group, "removed": deleted > 0,
            "exists": bool(after.get("exists")), "orphans": [str(o) for o in after.get("orphans") or []],
            "wall_ms": round((time.monotonic() - started) * 1000, 1)}


def check(plan_data: Any) -> Dict[str, Any]:
    """Validate a parts list without touching the model: ``{status, group, parts, counts, bounds, lamps, problems}``."""
    plan, problems = parts_mod._build(plan_data)
    group = plan_data.get("group") if isinstance(plan_data, Mapping) else None
    n = len(plan_data.get("parts", [])) if isinstance(plan_data, Mapping) and isinstance(plan_data.get("parts"), list) else 0
    out: Dict[str, Any] = {"status": "ok" if plan is not None else "invalid", "action": "check", "group": group,
                           "parts": n, "problems": problems}
    out["counts"] = plan.counts() if plan is not None else {}
    out["bounds"] = plan.bounds() if plan is not None else None
    out["lamps"] = [{"name": lp.name, "lit": lp.lit} for lp in plan.lamps] if plan is not None else []
    return out


def run_build(
    up: Upstream,
    audit: AuditLog,
    config: Config,
    action: str,
    parts: Any = None,
    parts_file: Optional[str] = None,
    group: Optional[str] = None,
    replace: bool = False,
) -> Dict[str, Any]:
    """Run an ``e3d_build`` action through the guard, the bridge and one audit line.

    ``check`` validates and returns counts, bounds and problems. ``push`` returns ``{status, group, parts, batches,
    wall_ms, missing, misplaced, orphans}`` (``ok`` only when verified by the census; with lamps also ``lamps``
    ``[{name, lit, property, hook, verified}]``, and ``partial`` when a lamp could not be wired). ``census`` returns the bridge
    census. ``remove`` returns ``{status, action, group, removed, exists, orphans, wall_ms}``. Refusals are typed
    :class:`E3DError` (``invalid_value`` with the list of problems in ``state``, ``unknown_argument``); a refused call
    writes nothing. ``group`` overrides the group of a parts list for check and push.
    """
    started = time.monotonic()
    outcome, code = "error", None
    target = str(group) if isinstance(group, str) and group else str(parts_file or action)
    try:
        guard.check_mutation("e3d_build", {"action": action, "parts": parts, "parts_file": parts_file,
                                           "group": group, "replace": replace})
        if action not in BUILD_ACTIONS:
            raise _invalid(f"Unknown action {action!r}.", f"action is one of: {', '.join(BUILD_ACTIONS)}.")
        if not isinstance(replace, bool):
            raise _invalid("replace must be true or false.")
        if action in ("check", "push"):
            data = _with_group(_load_parts(config, parts, parts_file), group)
            if isinstance(data, Mapping) and isinstance(data.get("group"), str):
                target = data["group"]
            if action == "check":
                result = check(data)
            else:
                result = push(up, parts_mod.normalise(data), replace)
        else:
            if group is None and (parts is not None or parts_file is not None):
                data = _load_parts(config, parts, parts_file)
                group = data.get("group") if isinstance(data, Mapping) else None
            name = _group_arg(group, action)
            target = name
            if action == "census":
                payload = census(up, name)
                result = {"status": "ok", "action": "census", **{k: payload.get(k) for k in
                                                                  ("group", "exists", "id", "children", "foreign", "orphans")}}
            else:
                result = remove(up, name, replace)
        outcome = result["status"]
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_build", f"{action}:{target}", outcome, code=code, ms=(time.monotonic() - started) * 1000)
