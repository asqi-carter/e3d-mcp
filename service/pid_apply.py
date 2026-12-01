"""Plant-wide set for ``e3d_pid`` (PRD 0019 task B): many visual properties in one ``e3db_set_many`` call.

:func:`apply` writes ``{visual: {property: value}}`` (or a list of ``{visual, properties}``) with ONE bridge call. The
bridge resolves every visual and property first and writes nothing when any is unknown, read-only or unconvertible;
that refusal is raised as ``invalid_value`` with the bridge message. :func:`writes_from_params` turns a parameter
sidecar into such writes through an explicit ``property_map`` only: a field with no mapping is reported, never guessed.

Standard library only; the upstream is duck-typed (only ``call`` is used).
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

from service import core, parts
from service.errors import E3DError
from service.guard import NOTHING_WRITTEN
from service.upstream import Upstream

SET_MANY_TOOL = "e3db_set_many"
#: Most visual-property pairs one ``apply`` call takes (PRD 0019).
MAX_WRITES = 1000
#: Bridge refusal codes that mean "the request was not valid for this model": all become ``invalid_value``.
_REFUSAL_CODES = frozenset({"invalid_value", "unknown_argument", "unknown_property", "readonly_property"})


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _text(value: Any, where: str) -> str:
    """Return ``value`` as the invariant-culture text the bridge takes, or raise ``invalid_value``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _invalid(f"{where}: {value!r} is not a finite number.")
        return repr(value)
    if isinstance(value, str):
        return value
    raise _invalid(f"{where}: value must be a number, boolean or string, not {type(value).__name__}.")


def _normalise(writes: Any) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """Return ``[(visual, [(property, text)])]`` in request order, or raise ``invalid_value`` (no call made)."""
    if isinstance(writes, Mapping):
        items = [(v, p) for v, p in writes.items()]
    elif isinstance(writes, (list, tuple)):
        items = []
        for w in writes:
            if not isinstance(w, Mapping) or "visual" not in w or not isinstance(w.get("properties"), Mapping):
                raise _invalid("every entry of a writes list must be {visual, properties}.",
                               "Example: [{'visual': 'Tank1', 'properties': {'Level': 1.5}}].")
            items.append((w["visual"], w["properties"]))
    else:
        raise _invalid("writes must be {visual: {property: value}} or a list of {visual, properties}.")
    if not items:
        raise _invalid("writes is empty.")
    out: List[Tuple[str, List[Tuple[str, str]]]] = []
    index: Dict[str, int] = {}
    seen = set()
    total = 0
    for visual, props in items:
        if not isinstance(visual, str) or not visual.strip():
            raise _invalid("every visual name must be a non-empty string.")
        if not isinstance(props, Mapping) or not props:
            raise _invalid(f"properties of {visual!r} must be a non-empty {{property: value}} object.")
        i = index.setdefault(visual, len(out))
        if i == len(out):
            out.append((visual, []))
        for prop, value in props.items():
            if not isinstance(prop, str) or not prop.strip():
                raise _invalid(f"every property name of {visual!r} must be a non-empty string.")
            if (visual, prop) in seen:
                raise _invalid(f"{visual}.{prop} appears twice.")
            seen.add((visual, prop))
            out[i][1].append((prop, _text(value, f"{visual}.{prop}")))
            total += 1
    if total > MAX_WRITES:
        raise _invalid(f"{total} visual-property pairs is more than the {MAX_WRITES} one call takes.",
                       f"Split the batch into calls of at most {MAX_WRITES} pairs.")
    return out


def apply(up: Upstream, writes: Any, dry_run: bool = False) -> Dict[str, Any]:
    """Write every ``{visual: {property: value}}`` pair with ONE ``e3db_set_many`` call and report each read-back.

    Values are numbers, booleans or strings, sent as invariant-culture text. ``dry_run`` is passed to the bridge as
    ``dryRun`` (it resolves and validates, writes nothing). A bridge refusal (unknown visual or property, read-only,
    unconvertible) is raised as ``invalid_value`` with the bridge message; nothing was written. More than
    :data:`MAX_WRITES` pairs is refused before any call. Returns ``{status, dry_run, written, verified, results:
    [{visual, property, before, after, written, verified, error}]}``; ``written`` and ``verified`` count pairs;
    ``status`` is ``ok`` only when every pair verified (any pair for a dry run that the bridge accepted), else
    ``unverified`` with the failing entries first.
    """
    plan = _normalise(writes)
    dry = bool(dry_run)
    res = up.call(SET_MANY_TOOL, {"writes": [{"visual": v, "properties": dict(ps)} for v, ps in plan], "dryRun": dry})
    if not res.ok:
        err = core.bridge_error(res.error_message or f"empty result from {SET_MANY_TOOL}", upstream=up)
        if err.code in _REFUSAL_CODES:
            raise E3DError("invalid_value", err.message, hint=err.hint or "Nothing was written; fix the named visual or property.",
                           docs_anchor="invalid_value", did_you_mean=err.did_you_mean,
                           state={"written": 0, "bridge_code": err.code})
        raise err
    reply = res.value
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except ValueError:
            reply = None
    if not isinstance(reply, list):
        raise E3DError("bridge_outdated", f"{SET_MANY_TOOL} returned an unexpected reply.",
                       hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")
    got: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for entry in reply:
        if isinstance(entry, Mapping) and isinstance(entry.get("results"), list):
            for r in entry["results"]:
                if isinstance(r, Mapping):
                    got[(str(entry.get("visual")), str(r.get("property")))] = r
    results: List[Dict[str, Any]] = []
    for visual, props in plan:
        for prop, _ in props:
            r = got.get((visual, prop))
            if r is None:
                results.append({"visual": visual, "property": prop, "before": None, "after": None, "written": False,
                                "verified": False, "error": "no result from the bridge"})
                continue
            written = bool(r.get("written"))
            results.append({"visual": visual, "property": prop, "before": r.get("before"), "after": r.get("after"),
                            "written": written, "verified": written and bool(r.get("verified")), "error": r.get("error")})
    if dry:
        ok = all(r["error"] is None for r in results)
        return {"status": "ok" if ok else "unverified", "dry_run": True, "written": 0, "verified": 0, "results": results}
    failed = [r for r in results if not r["verified"]]
    if failed:
        results = failed + [r for r in results if r["verified"]]
    return {"status": "unverified" if failed else "ok", "dry_run": False,
            "written": sum(1 for r in results if r["written"]), "verified": sum(1 for r in results if r["verified"]),
            "results": results}


def _nodes_of(layout: Any) -> Mapping[str, Mapping[str, Any]]:
    nodes = layout.get("nodes") if isinstance(layout, Mapping) else getattr(layout, "nodes", None)
    if not isinstance(nodes, Mapping):
        raise _invalid("layout must have a nodes table {node_id: {visual, family}}.")
    return nodes


def writes_from_params(params: Any, layout: Any, property_map: Mapping[str, Mapping[str, str]],
                       group: Optional[str] = None) -> Dict[str, Any]:
    """Turn a parameter sidecar (``nodes.<node_id>.<field>``, JSON text or object) into ``apply`` writes.

    Each node's value goes to the node's anchor visual (``layout.nodes[node_id]['visual']``, prefixed with
    ``<group>__`` when ``group`` is given) under the property that ``property_map[family][field]`` names. The map is
    explicit and the only source of names: a field with no entry is listed in ``unmapped_fields`` (``reason``
    ``no_mapping``, or ``not_scalar`` when the value is not a number, boolean or string), never guessed; a node the
    layout does not have is listed in ``unknown_nodes``. Returns ``{writes, unmapped_fields: [{node_id, family,
    field, reason}], unknown_nodes}``.
    """
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError as exc:
            raise _invalid(f"params is not valid JSON ({exc}).") from None
    nodes_in = params.get("nodes") if isinstance(params, Mapping) else None
    if not isinstance(nodes_in, Mapping):
        raise _invalid("params must be an object with a 'nodes' object {node_id: {field: value}}.")
    if not isinstance(property_map, Mapping) or not all(isinstance(m, Mapping) for m in property_map.values()):
        raise _invalid("property_map must be {family: {field: property}}.")
    table = _nodes_of(layout)
    prefix = f"{group}{parts.GROUP_PREFIX_SEP}" if group else ""
    writes: Dict[str, Dict[str, Any]] = {}
    unmapped: List[Dict[str, Any]] = []
    unknown: List[str] = []
    for node_id, fields in nodes_in.items():
        node = table.get(node_id)
        if not isinstance(node, Mapping) or not node.get("visual") or not isinstance(fields, Mapping):
            unknown.append(str(node_id))
            continue
        family = node.get("family")
        fmap = property_map.get(family, {})
        for field, value in fields.items():
            prop = fmap.get(field)
            if not isinstance(prop, str) or not prop:
                unmapped.append({"node_id": node_id, "family": family, "field": field, "reason": "no_mapping"})
            elif isinstance(value, (bool, int, float, str)) and not (isinstance(value, float) and not math.isfinite(value)):
                writes.setdefault(prefix + str(node["visual"]), {})[prop] = value
            else:
                unmapped.append({"node_id": node_id, "family": family, "field": field, "reason": "not_scalar"})
    return {"writes": writes, "unmapped_fields": unmapped, "unknown_nodes": unknown}
