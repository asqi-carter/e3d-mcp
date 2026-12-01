"""``e3d_replay``: replay a recorded window of a CSV into the open model, one row at a time, and verify it.

A *mapping* says how CSV columns become property writes. It is an object (inline, or ``replay/<file>.json`` in the
data folder)::

    {"time_column": "timestamp", "step_s": 1,
     "signals": [{"column": "parts_in", "kind": "delta", "scale": 60, "first": 0,
                  "targets": [{"visual": "Source1", "property": "ReleaseRate"}]}, ...]}

``kind`` is one of

* ``value``  : the cell times ``scale`` plus ``offset`` when the cell is a number, else the cell text as it is.
* ``delta``  : the cell minus the previous row's cell, then times ``scale`` plus ``offset``. A row with no previous
  row in the file (row 0) writes ``first`` (required; it is the value written, no scale or offset).
* ``rising`` : ``when_true`` (default true) when the cell grew since the previous row, else ``when_false``
  (default false). Row 0 has nothing to compare with and counts as not grown.
* ``lookup`` : ``table`` maps the cell text to the value. A cell with no entry takes ``default`` when there is one;
  otherwise it is *unmatched*: reported, and nothing is written for that signal on that row.

Actions: ``check`` (reads the header, counts rows, verifies signal columns and resolves every target with one
``e3db_get_props`` per visual; writes nothing) and ``run``.

``run`` optionally resets (``e3db_reset_safe``), then for each row computes the target values, writes only the ones
that changed in one ``e3db_set_many`` call (the first row writes all of them, and is followed by ``warmup_s`` model
seconds so the model settles into the first row's state), and advances ``step_s`` with ``e3db_run_for`` in
``frames_per_row`` equal substeps (one step when 0), taking one ``e3db_view_shot`` per substep (``restore=size``, ``preSize`` = frame 1's ``pre_size``; after the run one
``e3db_view_restore(preSize)`` sets the result's top-level ``view_restore``, and not ok is a warning; the window is toggled only as a fallback). Every substep is
checked against the run evidence (``t1`` within :data:`core.FOR_TOLERANCE_S` of its target), every write against the
bridge read-back; rows where either failed are listed. The run stops cleanly at ``max_rows``, at the wall
``timeout_s`` or on a bridge error and returns ``next_row`` so a later call can carry on (``start_row``).
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from service import core, datafiles, guard, observe
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

REPLAY_ACTIONS = ("check", "run")
KINDS = ("value", "delta", "rising", "lookup")
GET_PROPS_TOOL = core.GET_PROPS_TOOL
SET_MANY_TOOL = "e3db_set_many"
RUN_FOR_TOOL = core.RUN_TOOLS["for"]
RESET_TOOL = core.RUN_TOOLS["reset"]
#: The model advances in ticks of 1/32 s; a run_for that is not a whole number of ticks stalls.
TICK_S = 1.0 / 32.0
#: Rows replayed by one ``run`` call when ``max_rows`` is not given.
DEFAULT_MAX_ROWS = 100
MAX_ROWS_LIMIT = 100000
DEFAULT_TIMEOUT_S = 300.0
MAX_FRAMES_PER_ROW = 32
MAX_STEP_S = 600.0
MAX_WARMUP_S = 600.0
MAX_FILE_BYTES = 20 * 1024 * 1024
#: Longest wall time one bridge call may take.
CALL_TIMEOUT_S = 120
#: Entries kept in the ``unverified`` and ``unmatched`` lists of a result (the log has everything).
MAX_LISTED = 100
RUNS_DIR = "runs"

_TOP_KEYS = {"time_column", "step_s", "signals"}
_SIGNAL_KEYS = {
    "value": {"column", "kind", "targets", "scale", "offset"},
    "delta": {"column", "kind", "targets", "scale", "offset", "first"},
    "rising": {"column", "kind", "targets", "when_true", "when_false"},
    "lookup": {"column", "kind", "targets", "table", "default"},
}
_SCALAR = (str, int, float, bool)


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _bridge_outdated(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


# ---- values ----

def _number(text: Any) -> Optional[float]:
    """``text`` as a finite float, or None (booleans, blanks, ``nan`` and ``inf`` are not numbers)."""
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text) if math.isfinite(text) else None
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        x = float(text.strip())
    except ValueError:
        return None
    return x if math.isfinite(x) else None


def _num_text(x: float) -> str:
    """Invariant-culture text of a number: whole numbers without a point, others as the shortest round-trip form."""
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return repr(float(x))


def _scalar_text(v: Any) -> str:
    """Render a mapping value (``when_true``, a table entry, ...) as the text the bridge takes."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return _num_text(float(v))
    return str(v)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---- mapping ----

def _mapping_problems(m: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate a mapping; return ``(normalised mapping, problems)`` (mapping is None when there are problems)."""
    problems: List[str] = []
    if not isinstance(m, Mapping):
        return None, ["the mapping must be an object {time_column, step_s?, signals}."]
    unknown = sorted(set(m) - _TOP_KEYS)
    if unknown:
        problems.append(f"unknown mapping field(s): {', '.join(map(str, unknown))} (allowed: {', '.join(sorted(_TOP_KEYS))}).")
    tc = m.get("time_column")
    if not isinstance(tc, str) or not tc.strip():
        problems.append("time_column must be the name of the time column.")
    step = m.get("step_s", 1)
    if not _is_num(step) or not 0 < step <= MAX_STEP_S:
        problems.append(f"step_s must be a number in (0, {MAX_STEP_S:g}] (default 1).")
    signals = m.get("signals")
    if not isinstance(signals, list) or not signals:
        problems.append("signals must be a non-empty list.")
        signals = []
    out: List[Dict[str, Any]] = []
    seen_targets: Dict[Tuple[str, str], int] = {}
    for i, s in enumerate(signals):
        where = f"signals[{i}]"
        if not isinstance(s, Mapping):
            problems.append(f"{where} must be an object.")
            continue
        kind = s.get("kind")
        if kind not in KINDS:
            problems.append(f"{where}: kind must be one of {', '.join(KINDS)} (got {kind!r}).")
            continue
        extra = sorted(set(s) - _SIGNAL_KEYS[kind])
        if extra:
            problems.append(f"{where}: field(s) {', '.join(map(str, extra))} do not apply to kind {kind} "
                            f"(allowed: {', '.join(sorted(_SIGNAL_KEYS[kind]))}).")
        col = s.get("column")
        if not isinstance(col, str) or not col.strip():
            problems.append(f"{where}: column must be a column name.")
        sig: Dict[str, Any] = {"column": col, "kind": kind, "targets": []}
        if kind in ("value", "delta"):
            for key, default in (("scale", 1), ("offset", 0)):
                v = s.get(key, default)
                if not _is_num(v):
                    problems.append(f"{where}: {key} must be a number.")
                sig[key] = v
        if kind == "delta":
            if not _is_num(s.get("first")):
                problems.append(f"{where}: delta needs first, the number written on a row with no previous row.")
            sig["first"] = s.get("first")
        if kind == "rising":
            for key, default in (("when_true", True), ("when_false", False)):
                v = s.get(key, default)
                if not isinstance(v, _SCALAR):
                    problems.append(f"{where}: {key} must be a string, number or boolean.")
                sig[key] = v
        if kind == "lookup":
            table = s.get("table")
            if not isinstance(table, Mapping) or not table or not all(isinstance(v, _SCALAR) for v in table.values()):
                problems.append(f"{where}: table must be a non-empty object of cell text -> value.")
                table = {}
            sig["table"] = {str(k): v for k, v in table.items()}
            if "default" in s:
                if not isinstance(s["default"], _SCALAR):
                    problems.append(f"{where}: default must be a string, number or boolean.")
                sig["default"] = s["default"]
        targets = s.get("targets")
        if not isinstance(targets, list) or not targets:
            problems.append(f"{where}: targets must be a non-empty list of {{visual, property}}.")
            targets = []
        for j, t in enumerate(targets):
            tw = f"{where}.targets[{j}]"
            if not isinstance(t, Mapping) or set(t) - {"visual", "property"}:
                problems.append(f"{tw} must be {{visual, property}}.")
                continue
            v, p = t.get("visual"), t.get("property")
            if not isinstance(v, str) or not v.strip() or not isinstance(p, str) or not p.strip():
                problems.append(f"{tw}: visual and property must be non-empty names.")
                continue
            if (v, p) in seen_targets:
                problems.append(f"{tw}: {v}.{p} is already the target of signals[{seen_targets[(v, p)]}].")
                continue
            seen_targets[(v, p)] = i
            sig["targets"].append({"visual": v, "property": p})
        out.append(sig)
    if problems:
        return None, problems
    return {"time_column": tc, "step_s": float(step), "signals": out}, []


def _load_mapping(config: Config, mapping: Any, mapping_file: Any) -> Any:
    """Return the raw mapping from ``mapping`` or ``mapping_file`` (exactly one), or raise ``invalid_value``."""
    if (mapping is None) == (mapping_file is None):
        raise _invalid("give exactly one of mapping (the object inline) or mapping_file (a file in the replay folder).",
                       "Example: mapping_file='mapping' reads replay/mapping.json in the data folder.")
    if mapping is not None:
        return mapping
    if not isinstance(mapping_file, str) or not mapping_file.strip():
        raise _invalid("mapping_file must be the name of a file in the replay folder.")
    name = mapping_file if mapping_file.lower().endswith(".json") else mapping_file + ".json"
    path = datafiles.resolve(config, "replay", name)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise _invalid(f"{name!r} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise _invalid(f"{name!r} is not readable JSON ({exc}).") from None


# ---- csv ----

def _load_csv(config: Config, name: Any) -> Tuple[str, List[str], List[Dict[str, str]]]:
    """Read ``replay/<name>`` (``.csv`` is added when there is no suffix); return ``(file name, header, rows)``."""
    if not isinstance(name, str) or not name.strip():
        raise _invalid("csv must be the name of a file in the replay folder.", "Example: csv='window.csv'.")
    fname = name if Path(name).suffix else name + ".csv"
    path = datafiles.resolve(config, "replay", fname)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise _invalid(f"{fname!r} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        raise _invalid(f"{fname!r} is not readable text ({exc}).") from None
    reader = csv.reader(io.StringIO(text))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        raise _invalid(f"{fname!r} is empty: it needs a header row.") from None
    if not any(header) or len(set(header)) != len(header):
        raise _invalid(f"{fname!r} needs a header row of distinct column names.")
    rows: List[Dict[str, str]] = []
    for rec in reader:
        if not rec or all(not c.strip() for c in rec):
            continue
        rec = (rec + [""] * len(header))[:len(header)]
        rows.append({h: c.strip() for h, c in zip(header, rec)})
    return fname, header, rows


# ---- computing a row ----

def _compute(sig: Mapping[str, Any], rows: List[Dict[str, str]], i: int) -> Tuple[Optional[str], Optional[str]]:
    """Value text for signal ``sig`` on row ``i``: ``(text, None)`` or ``(None, reason)`` when nothing can be written."""
    cell = rows[i][sig["column"]]
    kind = sig["kind"]
    if kind == "lookup":
        if cell in sig["table"]:
            return _scalar_text(sig["table"][cell]), None
        if "default" in sig:
            return _scalar_text(sig["default"]), None
        return None, "no entry in the lookup table"
    if kind == "value":
        x = _number(cell)
        return (_num_text(x * sig["scale"] + sig["offset"]), None) if x is not None else (cell, None)
    x = _number(cell)
    if x is None:
        return None, "not a number"
    prev = _number(rows[i - 1][sig["column"]]) if i > 0 else None
    if i > 0 and prev is None:
        return None, "previous cell is not a number"
    if kind == "delta":
        if i == 0:
            return _num_text(float(sig["first"])), None
        return _num_text((x - prev) * sig["scale"] + sig["offset"]), None
    grew = prev is not None and x > prev  # rising
    return _scalar_text(sig["when_true"] if grew else sig["when_false"]), None


def _scan_unmatched(mapping: Mapping[str, Any], rows: List[Dict[str, str]], start: int = 0,
                    stop: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every (row, signal) the mapping cannot turn into a value, for rows ``start..stop``."""
    out: List[Dict[str, Any]] = []
    for i in range(start, len(rows) if stop is None else min(stop, len(rows))):
        for sig in mapping["signals"]:
            _, why = _compute(sig, rows, i)
            if why:
                out.append({"row": i, "column": sig["column"], "value": rows[i][sig["column"]], "reason": why})
    return out


# ---- bridge helpers ----

def _call(up: Upstream, tool: str, args: Dict[str, Any], timeout_s: float = CALL_TIMEOUT_S) -> Any:
    """Call a bridge tool once and return its decoded JSON; a failure raises the typed error."""
    res = up.call(tool, args, timeout_s=timeout_s)
    return core._bridge_json(res, str(args.get("visual", tool)), upstream=up)


def resolve_targets(up: Upstream, mapping: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Resolve every target with one ``e3db_get_props`` per visual; return ``(plan, problems)``.

    ``plan`` is one entry per signal: ``{column, kind, targets: [{visual, property, exists, read_only, type, value}]}``.
    A visual that cannot be read gives ``exists: false`` on the targets it explains (all of them for an unknown
    visual, the property named in the error for an unknown property) and a problem; a read-only property is a problem.
    """
    by_visual: Dict[str, List[str]] = {}
    for sig in mapping["signals"]:
        for t in sig["targets"]:
            by_visual.setdefault(t["visual"], []).append(t["property"])
    problems: List[str] = []
    found: Dict[str, Dict[str, Dict[str, Any]]] = {}
    failed: Dict[str, E3DError] = {}
    for visual, props in by_visual.items():
        try:
            found[visual] = core.get_props(up, visual, list(dict.fromkeys(props)), upstream_fallback=False)
        except E3DError as exc:
            if exc.code in ("bridge_outdated", "app_not_responding", "bridge_missing"):
                raise
            failed[visual] = exc
            problems.append(f"{visual}: {exc.message}")
    plan: List[Dict[str, Any]] = []
    for sig in mapping["signals"]:
        targets = []
        for t in sig["targets"]:
            v, p = t["visual"], t["property"]
            entry: Dict[str, Any] = {"visual": v, "property": p, "exists": None, "read_only": None, "type": None, "value": None}
            if v in failed:
                err = failed[v]
                named = re.findall(r"'([^']*)'", err.message)
                entry["exists"] = False if err.code == "unknown_argument" or p in named else None
                entry["error"] = err.code
            else:
                info = found[v].get(p)
                if info is None:
                    entry["exists"] = False
                    problems.append(f"{v}.{p} was not returned by the bridge.")
                else:
                    entry.update(exists=True, read_only=info["read_only"], type=info["type"], value=info["value"])
                    if info["read_only"]:
                        problems.append(f"{v}.{p} is read-only.")
            targets.append(entry)
        plan.append({"column": sig["column"], "kind": sig["kind"], "targets": targets})
    return plan, problems


# ---- argument checks ----

def _check_substep(step_s: float, frames_per_row: int) -> None:
    """Refuse a substep that is not a positive multiple of 1/32 s (the model stalls on any other step)."""
    sub = step_s / max(frames_per_row, 1)
    ticks = sub / TICK_S
    if sub <= 0 or abs(ticks - round(ticks)) > 1e-6 or round(ticks) < 1:
        raise _invalid(
            f"each substep is step_s / max(frames_per_row, 1) = {step_s:g} / {max(frames_per_row, 1)} = {sub:.6g} s, "
            "which is not a positive multiple of 1/32 s (0.03125 s).",
            "The model advances in 1/32 s ticks and e3db_run_for stalls on a step that is not a whole number of ticks. "
            "Pick frames_per_row that divides step_s into a multiple of 1/32 s (step_s 1: 1, 2, 4, 8, 16 or 32), or change step_s.")


def _int_arg(name: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _invalid(f"{name} must be an integer in {lo}..{hi}.")
    return value


def _seconds_arg(name: str, value: Any, hi: float) -> float:
    if not _is_num(value) or not 0 <= value <= hi:
        raise _invalid(f"{name} must be a number in 0..{hi:g}.")
    return float(value)


def _resolve_view(config: Config, view: Any) -> Dict[str, str]:
    """``<set>/<name>`` -> the camera move (``focus`` or ``position`` + ``target``) from the views folder."""
    if not isinstance(view, str) or view.count("/") != 1 or not all(p.strip() for p in view.split("/")):
        raise _invalid("view must be '<set>/<name>': a view set in the views folder and a view in it.",
                       "Example: view='inspection/overview'.")
    set_name, name = (p.strip() for p in view.split("/"))
    views = observe._check_views(observe._load_view_set(observe._view_set_file(config, set_name, must_exist=True)))
    for v in views:
        if v["name"] == name:
            return {k: x for k, x in v.items() if k != "name"}
    raise _invalid(f"view {name!r} is not in view set {set_name!r}.", f"Views there: {', '.join(v['name'] for v in views)}.")


def _state_text(reset: bool, warmup_s: float) -> str:
    w = f"warmed up for {warmup_s:g} model-s (synthetic: the first row's values applied and run, not recorded history)"
    if reset and warmup_s > 0:
        return f"reset to model time 0, then {w}"
    if reset:
        return "reset to model time 0, not warmed up (synthetic start: the first row's values are applied at time 0)"
    if warmup_s > 0:
        return f"taken as found (no reset), then {w}"
    return "taken as found: no reset and no warm-up"


# ---- check ----

def check(up: Upstream, mapping: Mapping[str, Any], csv_name: str, header: List[str], rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Validate against the file and the model without writing: header, row count, signal columns, targets."""
    problems: List[str] = []
    if mapping["time_column"] not in header:
        problems.append(f"time_column {mapping['time_column']!r} is not in the header.")
    missing = [s["column"] for s in mapping["signals"] if s["column"] not in header]
    for c in dict.fromkeys(missing):
        problems.append(f"signal column {c!r} is not in the header ({', '.join(header)}).")
    plan, target_problems = resolve_targets(up, mapping)
    problems += target_problems
    used = {mapping["time_column"]} | {s["column"] for s in mapping["signals"]}
    unmatched = _scan_unmatched(mapping, rows) if not missing else []
    return {
        "status": "ok" if not problems else "invalid", "action": "check", "csv": csv_name, "columns": header,
        "rows": len(rows), "time_column": mapping["time_column"], "step_s": mapping["step_s"], "plan": plan,
        "unused_columns": [h for h in header if h not in used], "unmatched": unmatched[:MAX_LISTED],
        "problems": problems,
    }


# ---- run ----

def _write_changed(up: Upstream, changes: Dict[Tuple[str, str], str]) -> List[Dict[str, Any]]:
    """Write ``changes`` in one ``e3db_set_many`` call; return one ``{visual, property, written, verified, error}`` per change."""
    groups: Dict[str, Dict[str, str]] = {}
    for (v, p), text in changes.items():
        groups.setdefault(v, {})[p] = text
    reply = _call(up, SET_MANY_TOOL, {"writes": [{"visual": v, "properties": props} for v, props in groups.items()],
                                      "dryRun": False})
    if not isinstance(reply, list):
        raise _bridge_outdated(SET_MANY_TOOL)
    got: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in reply:
        if not isinstance(entry, dict) or not isinstance(entry.get("results"), list):
            raise _bridge_outdated(SET_MANY_TOOL)
        for r in entry["results"]:
            if isinstance(r, dict):
                got[(str(entry.get("visual")), str(r.get("property")))] = r
    out = []
    for (v, p) in changes:
        r = got.get((v, p))
        if r is None:
            out.append({"visual": v, "property": p, "written": False, "verified": False, "error": "no result from the bridge"})
        else:
            out.append({"visual": v, "property": p, "written": bool(r.get("written")),
                        "verified": bool(r.get("verified")) and bool(r.get("written")), "error": r.get("error")})
    return out


def _advance(up: Upstream, seconds: float, deadline: float) -> Dict[str, Any]:
    """``e3db_run_for`` ``seconds`` (Fast); return ``{t0, t1, target, ok}``; ``ok`` when t1 is within the run tolerance."""
    remaining = max(5, min(CALL_TIMEOUT_S, int(deadline - time.monotonic()) + 5))
    p = _call(up, RUN_FOR_TOOL, {"seconds": seconds, "mode": "Fast", "timeoutSec": remaining},
              timeout_s=remaining + core.RUN_HTTP_MARGIN_S)
    if not isinstance(p, dict):
        raise _bridge_outdated(RUN_FOR_TOOL)
    t0, t1 = core._num(p.get("t0")), core._num(p.get("t1", p.get("time")))
    if t0 is None or t1 is None:
        raise _bridge_outdated(RUN_FOR_TOOL, "It returned no model time.")
    target = core._num(p.get("target"))
    if target is None:
        target = t0 + seconds
    return {"t0": t0, "t1": t1, "target": target, "ok": abs(t1 - target) <= core.FOR_TOLERANCE_S}


def _shot(up: Upstream, series: str, row: int, sub: int, width: int, height: int,
          batch: Optional[observe.ViewBatch] = None) -> Dict[str, Any]:
    """One frame via ``e3db_view_shot`` with ``restore=size`` and ``preSize`` = frame 1's ``pre_size`` (``batch`` keeps it)."""
    args: Dict[str, Any] = {"width": width, "height": height, "savePath": f"{observe.SHOT_DIR}\\{series}\\{row:04d}-{sub:02d}.png"}
    data = _call(up, observe.VIEW_SHOT_TOOL, batch.shot_args(args) if batch is not None else args)
    if not isinstance(data, dict) or not isinstance(data.get("path"), str):
        raise _bridge_outdated(observe.VIEW_SHOT_TOOL, "It returned no path.")
    vr = observe._view_restore(data)
    if batch is not None:
        batch.note(vr)
    return {"path": data["path"], "private_mb": observe._private_mb(data), "view_restore": vr}


def _run_dir(config: Config) -> Path:
    path = datafiles.resolve(config, "replay", f"{RUNS_DIR}/.keep", must_exist=False).parent
    path.mkdir(parents=True, exist_ok=True)
    return path


def run(up: Upstream, config: Config, mapping: Mapping[str, Any], csv_name: str, rows: List[Dict[str, str]], *,
        start_row: int, max_rows: int, reset: bool, warmup_s: float, frames_per_row: int, series: Optional[str],
        view: Optional[Dict[str, str]], width: int, height: int, timeout_s: float) -> Dict[str, Any]:
    """Replay rows ``start_row..`` as described in the module docstring and return the result object.

    Frames use ``restore=size`` with ``preSize`` = frame 1's ``pre_size``. After the run (a ``finally``, so also on a stop, an error
    or an unexpected exception) one ``e3db_view_restore(preSize)`` runs; its reply is the result's top-level ``view_restore`` and
    a reply that is not ok is a warning.
    """
    batch = observe.ViewBatch()
    try:
        out = _run_rows(up, config, mapping, csv_name, rows, batch, start_row=start_row, max_rows=max_rows, reset=reset,
                        warmup_s=warmup_s, frames_per_row=frames_per_row, series=series, view=view, width=width,
                        height=height, timeout_s=timeout_s)
    finally:
        final = batch.finish(up, call=lambda tool, args: _call(up, tool, args))
    if final is not None:
        out["view_restore"] = final
        if observe._restore_failed(final):
            out.setdefault("warnings", []).append(observe.batch_restore_warning(final))
    return out


def _run_rows(up: Upstream, config: Config, mapping: Mapping[str, Any], csv_name: str, rows: List[Dict[str, str]],
              batch: observe.ViewBatch, *, start_row: int, max_rows: int, reset: bool, warmup_s: float, frames_per_row: int,
              series: Optional[str], view: Optional[Dict[str, str]], width: int, height: int, timeout_s: float) -> Dict[str, Any]:
    """The row loop of :func:`run`; frames go through ``batch`` (``restore=size``, frame 1's ``pre_size``)."""
    deadline = time.monotonic() + timeout_s
    log_path = _run_dir(config) / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{Path(csv_name).stem}-{uuid.uuid4().hex[:6]}.jsonl"
    step = mapping["step_s"]
    subs = max(frames_per_row, 1)
    sub_s = step / subs
    time_col = mapping["time_column"]
    current: Dict[Tuple[str, str], str] = {}
    writes = 0
    unverified: List[Dict[str, Any]] = []
    unmatched: List[Dict[str, Any]] = []
    n_unverified = n_unmatched = 0
    frames: List[str] = []
    mem: List[float] = []
    bad_restore: List[str] = []
    t_start: Optional[float] = None
    t_end: Optional[float] = None
    rows_done = 0
    next_row = start_row
    stopped = "end"
    error: Optional[Dict[str, Any]] = None

    def note_t(t0: float, t1: float) -> None:
        nonlocal t_start, t_end
        t_start = t0 if t_start is None else t_start
        t_end = t1

    with open(log_path, "w", encoding="utf-8") as log_fh:
        try:
            if view is not None:
                _call(up, observe.VIEW_TOOL, view)
            if reset:
                r = _call(up, RESET_TOOL, {})
                t = core._num(r.get("time")) if isinstance(r, dict) else None
                if t is None:
                    raise _bridge_outdated(RESET_TOOL, "It returned no model time.")
                note_t(t, t)
        except E3DError as exc:
            stopped, error = "error", exc.to_dict()
        row = start_row
        while error is None and row < len(rows):
            if rows_done >= max_rows:
                stopped = "max_rows"
                break
            if time.monotonic() >= deadline:
                stopped = "timeout"
                break
            rec: Dict[str, Any] = {"row": row, "time": rows[row].get(time_col), "t0": None, "t1": None,
                                   "writes": 0, "unverified": [], "frames": []}
            row_unverified: List[Dict[str, Any]] = []
            try:
                changes: Dict[Tuple[str, str], str] = {}
                for sig in mapping["signals"]:
                    text, why = _compute(sig, rows, row)
                    if why:
                        n_unmatched += 1
                        if len(unmatched) < MAX_LISTED:
                            unmatched.append({"row": row, "column": sig["column"], "value": rows[row][sig["column"]], "reason": why})
                        continue
                    for t in sig["targets"]:
                        key = (t["visual"], t["property"])
                        if current.get(key) != text:
                            changes[key] = text
                if changes:
                    for res in _write_changed(up, changes):
                        key = (res["visual"], res["property"])
                        if res["written"]:
                            writes += 1
                            rec["writes"] += 1
                        if res["verified"]:
                            current[key] = changes[key]
                        else:
                            current.pop(key, None)
                            row_unverified.append({"what": "write", "target": f"{key[0]}.{key[1]}",
                                                   "error": res["error"] or "read-back did not match"})
                if rows_done == 0 and warmup_s > 0:
                    w = _advance(up, warmup_s, deadline)
                    note_t(w["t0"], w["t1"])
                    rec["t0"] = w["t0"]
                    if not w["ok"]:
                        row_unverified.append({"what": "time", "target": "warmup", "error": f"reached {w['t1']:g}, wanted {w['target']:g}"})
                for sub in range(1, subs + 1):
                    d = _advance(up, sub_s, deadline)
                    note_t(d["t0"], d["t1"])
                    rec["t0"] = d["t0"] if rec["t0"] is None else rec["t0"]
                    rec["t1"] = d["t1"]
                    if not d["ok"]:
                        row_unverified.append({"what": "time", "target": f"substep {sub}",
                                               "error": f"reached {d['t1']:g}, wanted {d['target']:g}"})
                    if frames_per_row > 0:
                        shot = _shot(up, series, row, sub, width, height, batch)  # type: ignore[arg-type]
                        rec["frames"].append(shot["path"])
                        frames.append(shot["path"])
                        if observe._restore_failed(shot["view_restore"]):
                            bad_restore.append(shot["path"].replace("\\", "/").rsplit("/", 1)[-1])
                        if shot["private_mb"] is not None:
                            mem.append(shot["private_mb"])
            except E3DError as exc:
                stopped, error = "error", exc.to_dict()
                rec["error"] = exc.to_dict()
            rec["unverified"] = row_unverified
            if row_unverified:
                n_unverified += 1
                if len(unverified) < MAX_LISTED:
                    unverified.append({"row": row, "problems": row_unverified})
            log_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log_fh.flush()
            if error is not None:
                break
            rows_done += 1
            row += 1
            next_row = row
    out: Dict[str, Any] = {
        "status": "error" if error else ("unverified" if n_unverified else "ok"),
        "action": "run", "stopped": stopped, "rows_done": rows_done, "next_row": next_row, "rows": len(rows),
        "model_t": [t_start, t_end], "writes": writes, "unverified": unverified, "unmatched": unmatched,
        "unused_columns": [h for h in rows[0] if h != time_col and h not in {s["column"] for s in mapping["signals"]}] if rows else [],
        "frames": {"count": len(frames), "first": frames[0] if frames else None, "last": frames[-1] if frames else None},
        "start_state": _state_text(reset, warmup_s), "log": str(log_path),
    }
    if mem:
        out["memory"] = {"first": mem[0], "last": mem[-1], "peak": max(mem)}
    if n_unverified > len(unverified) or n_unmatched > len(unmatched):
        out["truncated"] = {"unverified": n_unverified, "unmatched": n_unmatched}
    if error is not None:
        out["error"] = error
    if bad_restore:
        out["warnings"] = [observe.restore_warning(bad_restore)]
    return out


def run_replay(
    up: Upstream,
    audit: AuditLog,
    config: Config,
    action: str,
    csv: Optional[str] = None,
    mapping: Any = None,
    mapping_file: Optional[str] = None,
    start_row: int = 0,
    max_rows: Optional[int] = None,
    reset: bool = False,
    warmup_s: float = 0,
    frames_per_row: int = 0,
    series: Optional[str] = None,
    view: Optional[str] = None,
    width: int = observe.DEFAULT_WIDTH,
    height: int = observe.DEFAULT_HEIGHT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Dict[str, Any]:
    """Run an ``e3d_replay`` action through the guard, the bridge and one audit line.

    ``check`` returns ``{status, csv, columns, rows, plan, unused_columns, unmatched, problems}`` and writes nothing.
    ``run`` returns ``{status, rows_done, next_row, model_t, writes, unverified, unmatched, unused_columns, frames,
    memory?, start_state, log, ...}`` (see the module docstring); the per-row JSONL log is in ``replay/runs/`` and is
    never returned inline. Every argument is validated, and the files read, before the first bridge call: a refusal
    is a typed :class:`E3DError` (``invalid_value``, ``unknown_argument``) and writes nothing. Exactly one audit line
    is written per call.
    """
    started = time.monotonic()
    outcome, code = "error", None
    try:
        guard.check_mutation("e3d_replay", {
            "action": action, "csv": csv, "mapping": mapping, "mapping_file": mapping_file, "start_row": start_row,
            "max_rows": max_rows, "reset": reset, "warmup_s": warmup_s, "frames_per_row": frames_per_row,
            "series": series, "view": view, "width": width, "height": height, "timeout_s": timeout_s})
        if action not in REPLAY_ACTIONS:
            raise _invalid(f"Unknown action {action!r}.", f"action is one of: {', '.join(REPLAY_ACTIONS)}.")
        if not isinstance(reset, bool):
            raise _invalid("reset must be true or false.")
        start_row = _int_arg("start_row", start_row, 0, MAX_ROWS_LIMIT)
        max_rows = DEFAULT_MAX_ROWS if max_rows is None else _int_arg("max_rows", max_rows, 1, MAX_ROWS_LIMIT)
        frames_per_row = _int_arg("frames_per_row", frames_per_row, 0, MAX_FRAMES_PER_ROW)
        warmup_s = _seconds_arg("warmup_s", warmup_s, MAX_WARMUP_S)
        if not _is_num(timeout_s) or not 1 <= timeout_s <= 36000:
            raise _invalid("timeout_s must be a number of wall seconds in 1..36000.")
        width = observe._int_in("width", width, observe.MIN_SIZE, observe.MAX_WIDTH)
        height = observe._int_in("height", height, observe.MIN_SIZE, observe.MAX_HEIGHT)
        if series is not None:
            series = observe._check_series_name(series)
        if frames_per_row > 0 and series is None:
            raise _invalid("frames_per_row needs series, the folder name for the frames.", "Example: series='window-1'.")
        if series is not None and frames_per_row == 0:
            raise _invalid("series needs frames_per_row of 1 or more; with 0 no frames are taken.")
        camera = _resolve_view(config, view) if view is not None else None
        csv_name, header, rows = _load_csv(config, csv)
        norm, problems = _mapping_problems(_load_mapping(config, mapping, mapping_file))
        if norm is None:
            if action == "check":
                result = {"status": "invalid", "action": "check", "csv": csv_name, "columns": header, "rows": len(rows),
                          "plan": [], "unused_columns": [], "unmatched": [], "problems": problems}
                outcome = "invalid"
                return result
            raise _invalid("the mapping has problems: " + " ".join(problems), "Run action='check' to list them.")
        _check_substep(norm["step_s"], frames_per_row)
        if action == "check":
            result = check(up, norm, csv_name, header, rows)
        else:
            absent = [c for c in dict.fromkeys([norm["time_column"]] + [s["column"] for s in norm["signals"]]) if c not in header]
            if absent:
                raise _invalid(f"column(s) {', '.join(map(repr, absent))} are not in the header of {csv_name} ({', '.join(header)}).")
            if start_row >= len(rows):
                raise _invalid(f"start_row {start_row} is past the last row ({len(rows)} rows, numbered from 0).")
            result = run(up, config, norm, csv_name, rows, start_row=start_row, max_rows=max_rows, reset=reset,
                         warmup_s=warmup_s, frames_per_row=frames_per_row, series=series, view=camera,
                         width=width, height=height, timeout_s=float(timeout_s))
        outcome = result["status"]
        return result
    except E3DError as exc:
        outcome, code = "refused", exc.code
        raise
    finally:
        audit.record("e3d_replay", f"{action}:{csv}", outcome, code=code, ms=(time.monotonic() - started) * 1000)
