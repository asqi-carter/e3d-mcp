"""Run-and-record trend capture: ``record(up, config, spec)`` runs the model and writes ``trends/<name>.csv``.

``spec``::

    {"name": "run1", "duration_s": 600, "sample_s": 0.5, "reset": true,
     "properties": [{"visual": "Tank1", "property": "Level", "column": "tank_level"}],   # column defaults to <visual>.<property>
     "tags": [{"server": "Tag2", "tag": "Pump1.Run"}],                                   # column defaults to <server>.<tag>
     "events": [{"t_s": 60, "kind": "set", "visual": "V1", "property": "Opening", "value": 80, "label": "open V1"},
                {"t_s": 300, "kind": "force", "server": "Tag2", "tag": "Trip", "value": 1}],
     "overwrite": false, "timeout_s": 300}

Everything is validated first and all problems are reported together (``invalid_value``, nothing run or written):
``sample_s`` is a power-of-two fraction or multiple of a second from 1/32 to 64 (model steps that are not whole ticks stall the
app), ``duration_s`` is a multiple of ``sample_s``, column names are unique, every event time is inside the run
(``0 <= t_s < duration_s``), ``name`` is a bare file name and ``trends/<name>.csv`` does not exist unless ``overwrite``.

The properties are then resolved with one ``e3db_get_props`` per visual (an unknown visual or property is ``invalid_value`` and
nothing has run; this happens *before* the optional ``e3db_reset_safe`` so a typo never costs a reset). Sample 0 is read, then each
step is: apply the events due, advance ``sample_s`` with ``e3db_run_for`` (Fast), read. Properties are read with one
``e3db_get_many`` per sample when ``e3db_health`` lists it among the bridge features, else one ``e3db_get_props`` per visual; tags
with one ``e3db_read_tags`` per server per sample.

An event at ``t_s`` is applied at the first sample time ``>= t_s``, right after that row is read, and its label is written on
that row (so the row shows the state just before the event and the next row the first effect). All ``set`` events due at a step go
in ONE ``e3db_set_many`` (read back by the bridge); each ``force`` is one ``e3db_force_tag`` (the bridge write is asynchronous and
has no read-back, so ``verified`` means the bridge accepted the write; the tag column of the following rows is the evidence).
A failed event does not stop the run; it makes the status ``unverified``.

The result is ``{status, name, path, rows, columns, duration_s, sample_s, events, read_errors, wall_ms, complete}``. ``status`` is
``ok`` only when every event verified, every sample read and the run is complete; otherwise ``error`` (a bridge error or a stalled
step stopped the run; ``error`` holds the envelope), ``unverified`` (a failed event or an unread cell) or ``incomplete`` (the wall
``timeout_s`` stopped the run cleanly, ``complete`` is false). The rows taken so far are always written.
"""
from __future__ import annotations

import csv
import math
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from service import core, datafiles
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

SUBFOLDER = "trends"
HEALTH_TOOL = "e3db_health"
GET_MANY_FEATURE = "e3db_get_many"
GET_MANY_TOOL = "e3db_get_many"
SET_MANY_TOOL = "e3db_set_many"
FORCE_TOOL = "e3db_force_tag"
READ_TAGS_TOOL = "e3db_read_tags"
RUN_FOR_TOOL = core.RUN_TOOLS["for"]
RESET_TOOL = core.RUN_TOOLS["reset"]
MIN_SAMPLE_S = 1.0 / 32.0
MAX_SAMPLE_S = 64.0
MAX_ROWS = 20000
MAX_COLUMNS = 200
MAX_EVENTS = 1000
DEFAULT_TIMEOUT_S = 300.0
MAX_TIMEOUT_S = 3600.0
#: Longest wall time one bridge call may take.
CALL_TIMEOUT_S = 120
#: Entries kept in the ``read_errors`` list of a result.
MAX_LISTED = 100
RESERVED_COLUMNS = ("t_s", "event")
EVENT_KINDS = ("set", "force")

_SPEC_KEYS = {"name", "duration_s", "sample_s", "reset", "properties", "tags", "events", "overwrite", "timeout_s"}
_PROP_KEYS = {"visual", "property", "column"}
_TAG_KEYS = {"server", "tag", "column"}
_EVENT_KEYS = {"t_s", "kind", "visual", "property", "server", "tag", "value", "label"}
_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\- ]*$")
_NOTHING = "Nothing was run or written."


# ---- helpers ----

def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _num_text(x: float) -> str:
    """Invariant-culture text of a number: whole numbers without a point, others as the shortest round-trip form."""
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return repr(float(x))


def _scalar_text(v: Any) -> str:
    """Render an event value as the text the bridge takes."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return _num_text(float(v))
    return str(v)


def _cell(value: Any) -> str:
    """CSV cell text of a read value: numbers as numbers, booleans as 1 and 0, other text as it is, ``None`` as empty."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return _num_text(float(value)) if math.isfinite(value) else str(value)
    text = str(value).strip()
    low = text.lower()
    if low in ("true", "false"):
        return "1" if low == "true" else "0"
    try:
        x = float(text)
    except ValueError:
        return text
    return _num_text(x) if math.isfinite(x) else text


def _binary_ok(x: float) -> bool:
    """True when ``x`` is a power of two in :data:`MIN_SAMPLE_S` .. :data:`MAX_SAMPLE_S` (a binary fraction or multiple)."""
    mantissa, _ = math.frexp(x)
    return mantissa == 0.5 and MIN_SAMPLE_S <= x <= MAX_SAMPLE_S


def _unknown_keys(obj: Dict[str, Any], allowed: set, where: str, problems: List[str]) -> None:
    extra = sorted(str(k) for k in obj if k not in allowed)
    if extra:
        problems.append(f"{where}: unknown key(s) {', '.join(extra)} (allowed: {', '.join(sorted(allowed))}).")


def _str_field(obj: Dict[str, Any], key: str, where: str, problems: List[str]) -> Optional[str]:
    v = obj.get(key)
    if not isinstance(v, str) or not v.strip():
        problems.append(f"{where}: {key} must be a non-empty string.")
        return None
    return v


def _invalid(message: str, problems: Optional[List[str]] = None, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {_NOTHING}", hint=hint or "Fix the spec and call again.",
                    docs_anchor="invalid_value", state={"problems": problems} if problems else None)


# ---- validation ----

def _validate(config: Config, spec: Any) -> Dict[str, Any]:
    """Check ``spec`` completely and return the plan; raise one ``invalid_value`` listing every problem."""
    problems: List[str] = []
    if not isinstance(spec, dict):
        raise _invalid("spec must be an object.", hint="Example: {name, duration_s, sample_s, properties, tags, events}.")
    _unknown_keys(spec, _SPEC_KEYS, "spec", problems)

    raw_name = spec.get("name")
    name: Optional[str] = None
    if not isinstance(raw_name, str) or not raw_name.strip():
        problems.append("name must be a bare file name (no folder), e.g. 'run1'.")
    else:
        stem = raw_name[:-4] if raw_name.lower().endswith(".csv") else raw_name
        if not _NAME.match(stem) or ".." in stem:
            problems.append(f"name {raw_name!r} must be a bare file name (letters, digits, '_', '-', '.', no folder or '..').")
        else:
            name = stem

    sample = spec.get("sample_s")
    sample_ok = _is_num(sample) and sample > 0
    if not _is_num(sample) or not _binary_ok(sample):
        problems.append(f"sample_s must be a power-of-two fraction or multiple of a second from 1/32 to 64 "
                        f"(0.03125, 0.125, 0.25, 0.5, 1, 2 ... 64), got {sample!r}; steps like 0.1 s stall the model.")
        sample_ok = False
    duration = spec.get("duration_s")
    steps = 0
    if not _is_num(duration) or duration <= 0:
        problems.append(f"duration_s must be a positive number, got {duration!r}.")
    elif _is_num(sample) and sample > 0:
        ratio = duration / sample
        if abs(ratio - round(ratio)) > 1e-9 * max(1.0, ratio):
            problems.append(f"duration_s {duration:g} must be a multiple of sample_s {sample:g}.")
        else:
            steps = int(round(ratio))
            if steps > MAX_ROWS:
                problems.append(f"duration_s / sample_s is {steps} steps; the limit is {MAX_ROWS}.")
                steps = 0
    for key in ("reset", "overwrite"):
        if key in spec and not isinstance(spec[key], bool):
            problems.append(f"{key} must be true or false.")
    timeout = spec.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not _is_num(timeout) or not 0 < timeout <= MAX_TIMEOUT_S:
        problems.append(f"timeout_s must be a number in (0, {MAX_TIMEOUT_S:g}].")

    props: List[Dict[str, str]] = []
    tags: List[Dict[str, str]] = []
    columns: List[str] = []
    for key, label in (("properties", "property"), ("tags", "tag")):
        items = spec.get(key, [])
        if not isinstance(items, list):
            problems.append(f"{key} must be a list.")
            continue
        for i, it in enumerate(items):
            where = f"{key}[{i}]"
            if not isinstance(it, dict):
                problems.append(f"{where} must be an object.")
                continue
            if key == "properties":
                _unknown_keys(it, _PROP_KEYS, where, problems)
                a, b = _str_field(it, "visual", where, problems), _str_field(it, "property", where, problems)
            else:
                _unknown_keys(it, _TAG_KEYS, where, problems)
                a, b = _str_field(it, "server", where, problems), _str_field(it, "tag", where, problems)
            col = it.get("column")
            if col is not None and (not isinstance(col, str) or not col.strip()):
                problems.append(f"{where}: column must be a non-empty string.")
                col = None
            if a is None or b is None:
                continue
            col = col or f"{a}.{b}"
            columns.append(col)
            if key == "properties":
                props.append({"visual": a, "property": b, "column": col})
            else:
                tags.append({"server": a, "tag": b, "column": col})
    if not columns and not _problems_mention(problems, "properties", "tags"):
        problems.append("give at least one property or tag to record.")
    if len(columns) > MAX_COLUMNS:
        problems.append(f"{len(columns)} columns; the limit is {MAX_COLUMNS}.")
    seen: set = set()
    for col in columns:
        if col in RESERVED_COLUMNS:
            problems.append(f"column {col!r} is reserved (t_s and event are written by the recorder); give a 'column' name.")
        elif col in seen:
            problems.append(f"duplicate column {col!r}; give one of them a 'column' name.")
        seen.add(col)

    events = _validate_events(spec.get("events", []), duration, sample if sample_ok else None, problems)

    path = None
    if name is not None:
        try:
            path = datafiles.resolve(config, SUBFOLDER, f"{name}.csv", must_exist=False)
        except E3DError as exc:
            problems.append(exc.message)
        else:
            if path.exists() and spec.get("overwrite") is not True:
                problems.append(f"{SUBFOLDER}/{name}.csv already exists; pass overwrite=true to replace it or pick another name.")
    if problems:
        shown = " ".join(f"[{i + 1}] {p}" for i, p in enumerate(problems[:20]))
        more = f" (and {len(problems) - 20} more)" if len(problems) > 20 else ""
        raise _invalid(f"The trend spec has {len(problems)} problem(s): {shown}{more}", problems)
    return {"name": name, "path": path, "sample_s": float(sample), "duration_s": float(duration), "steps": steps,
            "reset": bool(spec.get("reset", False)), "overwrite": spec.get("overwrite") is True,
            "timeout_s": float(timeout), "properties": props, "tags": tags, "events": events,
            "columns": columns}


def _problems_mention(problems: List[str], *words: str) -> bool:
    """True when any problem line starts with one of ``words`` (the list itself was malformed, so 'no columns' adds nothing)."""
    return any(p.startswith(w) for p in problems for w in words)


def _validate_events(raw: Any, duration: Any, sample: Optional[float], problems: List[str]) -> List[Dict[str, Any]]:
    """Return the events as ``{index, step, t_s, kind, label, ...}`` sorted by step; append every problem found."""
    if not isinstance(raw, list):
        problems.append("events must be a list.")
        return []
    if len(raw) > MAX_EVENTS:
        problems.append(f"{len(raw)} events; the limit is {MAX_EVENTS}.")
        return []
    out: List[Dict[str, Any]] = []
    written: set = set()
    for i, ev in enumerate(raw):
        where = f"events[{i}]"
        if not isinstance(ev, dict):
            problems.append(f"{where} must be an object.")
            continue
        _unknown_keys(ev, _EVENT_KEYS, where, problems)
        before = len(problems)
        t = ev.get("t_s")
        if not _is_num(t) or t < 0:
            problems.append(f"{where}: t_s must be a number >= 0.")
        elif _is_num(duration) and t >= duration:
            problems.append(f"{where}: t_s {t:g} is not inside the run (0 <= t_s < duration_s {duration:g}).")
        kind = ev.get("kind")
        if kind not in EVENT_KINDS:
            problems.append(f"{where}: kind must be 'set' or 'force', got {kind!r}.")
        value = ev.get("value")
        if value is None or isinstance(value, (dict, list)):
            problems.append(f"{where}: value must be a string, number or boolean.")
        label = ev.get("label")
        if label is not None and not isinstance(label, str):
            problems.append(f"{where}: label must be a string.")
        target: Dict[str, Any] = {}
        if kind == "set":
            target = {"visual": _str_field(ev, "visual", where, problems), "property": _str_field(ev, "property", where, problems)}
        elif kind == "force":
            target = {"server": _str_field(ev, "server", where, problems), "tag": _str_field(ev, "tag", where, problems)}
        if len(problems) > before:
            continue
        text = _scalar_text(value)
        step = int(math.ceil(t / sample - 1e-9)) if sample else 0
        if kind == "set":
            key = (step, target["visual"], target["property"])
            if sample and key in written:
                problems.append(f"{where}: {target['visual']}.{target['property']} is set twice at the same sample time.")
                continue
            written.add(key)
            default = f"set {target['visual']}.{target['property']}={text}"
        else:
            default = f"force {target['server']}.{target['tag']}={text}"
        out.append({"index": i, "step": step, "t_s": float(t), "kind": kind, "text": text, "label": label or default, **target})
    out.sort(key=lambda e: (e["step"], e["index"]))
    return out


# ---- bridge calls ----

def _bridge_outdated(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


def _call(up: Upstream, tool: str, args: Dict[str, Any], timeout_s: float = CALL_TIMEOUT_S, visual: str = "") -> Any:
    """Call a bridge tool once and return its decoded JSON; a failure raises the typed error."""
    res = up.call(tool, args, timeout_s=timeout_s)
    return core._bridge_json(res, visual or tool, upstream=up)


def _features(up: Upstream) -> List[str]:
    """The feature names ``e3db_health`` lists (empty when the reply has none)."""
    data = _call(up, HEALTH_TOOL, {})
    feats = data.get("features") if isinstance(data, dict) else None
    return [str(f) for f in feats] if isinstance(feats, list) else []


def _resolve(up: Upstream, props: List[Dict[str, str]]) -> None:
    """One ``e3db_get_props`` per visual; an unknown visual or property is ``invalid_value`` (all problems listed)."""
    by_visual: Dict[str, List[str]] = {}
    for p in props:
        by_visual.setdefault(p["visual"], []).append(p["property"])
    problems: List[str] = []
    for visual, names in by_visual.items():
        try:
            core.get_props(up, visual, list(dict.fromkeys(names)), upstream_fallback=False)
        except E3DError as exc:
            if exc.code not in ("unknown_property", "unknown_argument", "invalid_value"):
                raise
            hint = f" Did you mean: {', '.join(exc.did_you_mean)}?" if exc.did_you_mean else ""
            problems.append(f"{visual}: {exc.message}{hint}")
    if problems:
        raise _invalid(f"{len(problems)} visual(s) cannot be read: " + " ".join(problems), problems,
                       "Use e3d_find / e3d_get to get the exact visual and property names.")


class _Reader:
    """Reads every column of one sample: properties (``get_many`` or ``get_props``) and tags (one call per server)."""

    def __init__(self, up: Upstream, plan: Dict[str, Any], use_get_many: bool) -> None:
        self.up = up
        self.use_get_many = use_get_many
        self.by_visual: Dict[str, List[Dict[str, str]]] = {}
        for p in plan["properties"]:
            self.by_visual.setdefault(p["visual"], []).append(p)
        self.by_server: Dict[str, List[Dict[str, str]]] = {}
        for t in plan["tags"]:
            self.by_server.setdefault(t["server"], []).append(t)

    def read(self, t_s: float) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
        """Return ``({column: cell}, read_errors)`` for one sample; only a broken bridge reply raises."""
        cells: Dict[str, str] = {}
        errors: List[Dict[str, Any]] = []

        def fail(columns: List[str], source: str, message: str) -> None:
            errors.append({"t_s": t_s, "source": source, "error": message})
            for c in columns:
                cells.setdefault(c, "")

        def take(col: str, source: str, value: Any, present: bool) -> None:
            if not present or value is None:
                fail([col], source, "no value returned")
            else:
                cells[col] = _cell(value)

        if self.use_get_many and self.by_visual:
            reads = [{"visual": v, "properties": [p["property"] for p in ps]} for v, ps in self.by_visual.items()]
            try:
                reply = _call(self.up, GET_MANY_TOOL, {"reads": reads})
            except E3DError as exc:
                if exc.code in ("bridge_outdated", "bridge_missing"):
                    raise
                for v, ps in self.by_visual.items():
                    fail([p["column"] for p in ps], v, f"{exc.code}: {exc.message}")
                reply = None
            if reply is not None:
                if not isinstance(reply, list):
                    raise _bridge_outdated(GET_MANY_TOOL)
                got = {str(e.get("visual")): e for e in reply if isinstance(e, dict)}
                for v, ps in self.by_visual.items():
                    entry = got.get(v)
                    if entry is None or entry.get("error"):
                        fail([p["column"] for p in ps], v, str(entry.get("error")) if entry else "no entry in the reply")
                        continue
                    values = entry.get("values")
                    if not isinstance(values, dict):
                        raise _bridge_outdated(GET_MANY_TOOL)
                    for p in ps:
                        take(p["column"], f"{v}.{p['property']}", values.get(p["property"]), p["property"] in values)
        else:
            for v, ps in self.by_visual.items():
                try:
                    found = core.get_props(self.up, v, list(dict.fromkeys(p["property"] for p in ps)), upstream_fallback=False)
                except E3DError as exc:
                    if exc.code in ("bridge_outdated", "bridge_missing"):
                        raise
                    fail([p["column"] for p in ps], v, f"{exc.code}: {exc.message}")
                    continue
                for p in ps:
                    e = found.get(p["property"])
                    take(p["column"], f"{v}.{p['property']}", e.get("value") if e else None, e is not None)
        for server, ts in self.by_server.items():
            try:
                data = _call(self.up, READ_TAGS_TOOL, {"serverName": server, "tags": [t["tag"] for t in ts]}, visual=server)
            except E3DError as exc:
                if exc.code in ("bridge_outdated", "bridge_missing"):
                    raise
                fail([t["column"] for t in ts], server, f"{exc.code}: {exc.message}")
                continue
            values = data.get("tags") if isinstance(data, dict) else None
            if not isinstance(values, dict):
                raise _bridge_outdated(READ_TAGS_TOOL)
            for t in ts:
                if values.get(t["tag"]) is None:
                    fail([t["column"]], f"{server}.{t['tag']}", f"tag {t['tag']!r} is not loaded on {server!r}")
                else:
                    cells[t["column"]] = _cell(values[t["tag"]])
        return cells, errors


# ---- events ----

def _apply_events(up: Upstream, due: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply the events due at one step (all ``set`` in one ``e3db_set_many``, each ``force`` alone); never raises on a failed event."""
    results: Dict[int, Dict[str, Any]] = {}
    sets = [e for e in due if e["kind"] == "set"]
    if sets:
        groups: Dict[str, Dict[str, str]] = {}
        for e in sets:
            groups.setdefault(e["visual"], {})[e["property"]] = e["text"]
        try:
            reply = _call(up, SET_MANY_TOOL, {"writes": [{"visual": v, "properties": p} for v, p in groups.items()], "dryRun": False})
            if not isinstance(reply, list):
                raise _bridge_outdated(SET_MANY_TOOL)
            got: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for entry in reply:
                if not isinstance(entry, dict) or not isinstance(entry.get("results"), list):
                    raise _bridge_outdated(SET_MANY_TOOL)
                for r in entry["results"]:
                    if isinstance(r, dict):
                        got[(str(entry.get("visual")), str(r.get("property")))] = r
            for e in sets:
                r = got.get((e["visual"], e["property"]))
                if r is None:
                    results[e["index"]] = {"written": False, "verified": False, "error": "no result from the bridge"}
                else:
                    w = bool(r.get("written"))
                    results[e["index"]] = {"written": w, "verified": w and bool(r.get("verified")), "error": r.get("error")}
        except E3DError as exc:
            for e in sets:
                results[e["index"]] = {"written": False, "verified": False, "error": f"{exc.code}: {exc.message}"}
    for e in (x for x in due if x["kind"] == "force"):
        try:
            reply = _call(up, FORCE_TOOL, {"serverName": e["server"], "tag": e["tag"], "value": e["text"]})
            w = bool(reply.get("written")) if isinstance(reply, dict) else False
            results[e["index"]] = {"written": w, "verified": w, "error": None if w else "the bridge did not report the write"}
        except E3DError as exc:
            results[e["index"]] = {"written": False, "verified": False, "error": f"{exc.code}: {exc.message}"}
    return [{"t_s": e["t_s"], "label": e["label"], "kind": e["kind"], **results[e["index"]]} for e in due]


def _advance(up: Upstream, seconds: float, remaining_s: float) -> None:
    """``e3db_run_for`` ``seconds`` (Fast); raise ``app_not_responding`` when the model did not reach the target."""
    wall = max(5, min(CALL_TIMEOUT_S, int(remaining_s) + 5))
    p = _call(up, RUN_FOR_TOOL, {"seconds": seconds, "mode": "Fast", "timeoutSec": wall}, timeout_s=wall + core.RUN_HTTP_MARGIN_S)
    if not isinstance(p, dict):
        raise _bridge_outdated(RUN_FOR_TOOL)
    t0, t1 = core._num(p.get("t0")), core._num(p.get("t1", p.get("time")))
    if t0 is None or t1 is None:
        raise _bridge_outdated(RUN_FOR_TOOL, "It returned no model time.")
    target = core._num(p.get("target"))
    target = t0 + seconds if target is None else target
    if abs(t1 - target) > core.FOR_TOLERANCE_S:
        raise E3DError("app_not_responding", f"run_for advanced to {t1:g} s instead of {target:g} s (status {p.get('status')!r}).",
                       hint="The model stalled; check the application window. The rows so far were kept.",
                       docs_anchor="app_not_responding")


# ---- record ----

def record(up: Upstream, config: Config, spec: Any, *, clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Run the model and record ``spec`` to ``trends/<name>.csv`` as described in the module docstring; return the result object.

    Raises ``invalid_value`` (nothing run or written) for a bad spec, an existing file without ``overwrite`` or a property that
    cannot be resolved. A bridge error or stalled step after the run started does not raise: it ends the run with ``status:
    "error"`` and the rows so far written. ``clock`` is the wall clock for ``timeout_s`` (tests pass a fake).
    """
    plan = _validate(config, spec)
    started = clock()
    deadline = started + plan["timeout_s"]
    use_get_many = GET_MANY_FEATURE in _features(up)
    _resolve(up, plan["properties"])
    if plan["reset"]:
        reply = _call(up, RESET_TOOL, {})
        if not isinstance(reply, dict) or core._num(reply.get("time")) is None:
            raise _bridge_outdated(RESET_TOOL, "It returned no model time.")
    reader = _Reader(up, plan, use_get_many)
    sample_s, steps = plan["sample_s"], plan["steps"]
    rows: List[Dict[str, str]] = []
    read_errors: List[Dict[str, Any]] = []
    n_read_errors = 0
    events_done: List[Dict[str, Any]] = []
    pending = list(plan["events"])
    timed_out = False
    error: Optional[Dict[str, Any]] = None

    def take(k: int) -> None:
        nonlocal n_read_errors
        t_s = k * sample_s
        cells, errs = reader.read(t_s)
        rows.append({"t_s": _num_text(t_s), **{c: cells.get(c, "") for c in plan["columns"]}, "event": ""})
        n_read_errors += len(errs)
        read_errors.extend(errs[:max(0, MAX_LISTED - len(read_errors))])

    try:
        take(0)
        for k in range(steps):
            if clock() >= deadline:
                timed_out = True
                break
            due = [e for e in pending if e["step"] <= k]
            if due:
                pending = [e for e in pending if e["step"] > k]
                applied = _apply_events(up, due)
                events_done.extend(applied)
                rows[k]["event"] = "; ".join(a["label"] for a in applied)
            _advance(up, sample_s, deadline - clock())
            take(k + 1)
    except E3DError as exc:
        error = exc.to_dict()

    header = ["t_s", *plan["columns"], "event"]
    path = plan["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "w" if plan["overwrite"] else "x", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    except FileExistsError:
        raise _invalid(f"{SUBFOLDER}/{plan['name']}.csv appeared while the run was in progress; "
                       f"the {len(rows)} recorded rows were not saved.", hint="Pick another name or pass overwrite=true.") from None
    unverified = n_read_errors > 0 or any(not e["verified"] for e in events_done)
    complete = error is None and not timed_out
    status = "error" if error else "unverified" if unverified else "ok" if complete else "incomplete"
    out: Dict[str, Any] = {
        "status": status, "name": plan["name"], "path": str(path), "rows": len(rows), "columns": header,
        "duration_s": plan["duration_s"], "sample_s": sample_s, "events": events_done, "read_errors": read_errors,
        "wall_ms": int((clock() - started) * 1000), "complete": complete,
        "property_reads": "get_many" if use_get_many else "get_props",
    }
    if n_read_errors > len(read_errors):
        out["read_errors_total"] = n_read_errors
    if pending and not complete:
        out["events_pending"] = len(pending)
    if error:
        out["error"] = error
    return out
