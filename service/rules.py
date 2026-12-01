"""Rule checker for trend CSVs: ``check(csv_text, rules)`` is pure (no upstream, no files, no plant values built in).

``csv_text`` is the text of a trend (``t_s`` column in seconds, one column per signal, optional ``event`` column; see
:mod:`service.trend`). ``rules`` is a list of objects, each with a ``type``, an optional ``id`` and an optional ``context``
(``valve_column``, ``pump_column``, ``loop_id``) that lets a suggestion name the part to change. Every threshold is an input.

* ``level_band {columns, lo, hi, after_s=0}``: every sample at or after ``after_s`` is within ``[lo, hi]``.
* ``no_overflow {columns, max}`` / ``no_run_dry {columns, min}``: never above / below, whole run.
* ``loop_settles {pv, sp, band, within_s, after?}``: after each time in ``after`` (default: the times of the rows that have an
  ``event`` label) up to the next such time or the end, PV is within ``band`` of SP from some time no later than ``within_s``
  after it. ``sp`` is a column name or a number.
* ``pump_cycling {column, max_starts_per_hour}``: rising edges (below 0.5 to at or above 0.5) of a 0/1 column, per hour of run.
* ``mass_balance {inflows, outflows, holdups, tolerance_frac, start_s?, end_s?}``: flows in m3/h, holdups in m3, trapezoid
  integration; ``|integral(in) - integral(out) - delta(holdup)| / integral(in)`` must be within ``tolerance_frac``. Rows with an
  empty cell in any of the rule's columns are left out.
* ``interlock_fired {at_s, column, expected, within_s}``: the column reaches ``expected`` within ``within_s`` of ``at_s``.

A rule with a missing column, a bad parameter, a misspelt key or an unknown type is reported as an ``error`` entry and the other
rules still run. The result is ``{status, results, worst_offenders, passed, failed, errors, rows}``: ``status`` is ``fail`` when
any rule failed, else ``error`` when any rule could not be evaluated, else ``pass``. A failing rule carries ``excess`` (how far
outside its limit it went, relative to the limit; an absolute amount when the limit is 0), ``worst`` (``{column, t_s, value}``) and a
``suggestion`` from the fixed :data:`SUGGESTIONS` table. ``worst_offenders`` lists the failing rules by ``excess``, largest first.
"""
from __future__ import annotations

import csv
import io
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from service.errors import E3DError

RULE_TYPES = ("level_band", "no_overflow", "no_run_dry", "loop_settles", "pump_cycling", "mass_balance", "interlock_fired")
_CONTEXT_KEYS = ("valve_column", "pump_column", "loop_id")
_EPS = 1e-9
#: A column is "at its top limit" within this fraction of its range below its maximum.
SATURATION_FRAC = 0.01

#: One suggestion sentence per (rule type, failure mode). ``{column}`` is the rule's column (or columns), ``{part}`` the part
#: from the rule's ``context`` (``valve_column`` / ``pump_column`` / ``loop_id``) or the column when there is none.
SUGGESTIONS: Dict[Tuple[str, str], str] = {
    ("level_band", "high_saturated"): "{column} stays above its band while {part} is at its top limit: add outlet capacity at {part} "
                                      "(a larger pump or valve) or reduce the inflow.",
    ("level_band", "high"): "{column} rose above its band while {part} was not at its top limit: open {part} further or earlier, "
                            "or reduce the inflow.",
    ("level_band", "high_nopart"): "{column} rose above its band: add outlet capacity or reduce the inflow.",
    ("level_band", "low"): "{column} fell below its band: reduce the outflow at {part} or increase the inflow.",
    ("no_overflow", "high_saturated"): "{column} exceeded its maximum while {part} is at its top limit: add outlet capacity at {part} "
                                       "(a larger pump or valve), lower the high-level setpoint or enlarge the vessel.",
    ("no_overflow", "high"): "{column} exceeded its maximum while {part} was not at its top limit: open {part} further or earlier, "
                             "or lower the high-level setpoint.",
    ("no_overflow", "high_nopart"): "{column} exceeded its maximum: add outlet capacity, lower the high-level setpoint or "
                                    "enlarge the vessel.",
    ("no_run_dry", "low"): "{column} fell below its minimum: stop or throttle {part} earlier (raise its low-level cut-out) or "
                           "increase the inflow.",
    ("loop_settles", "oscillating"): "{part} oscillates around its setpoint ({column}): lower the gain and retune the loop with "
                                     "the tuning helper.",
    ("loop_settles", "slow"): "{part} does not settle in time ({column}): check for a limited actuator, raise the integral action "
                              "or the gain a little and retune the loop with the tuning helper.",
    ("pump_cycling", "cycling"): "{part} starts too often: widen the on/off band (hysteresis) of its level switch or controller, "
                                 "or add buffer volume.",
    ("mass_balance", "unaccounted_out"): "Inflow ({column}) exceeds outflow plus holdup change: a flow leaves by a path that is not "
                                         "in outflows (leak, bypass or overflow) or an inflow meter reads high; check {part}.",
    ("mass_balance", "unaccounted_in"): "Outflow plus holdup change exceeds inflow ({column}): a flow enters by a path that is not "
                                        "in inflows, or an outflow or holdup reading is too high; check {part}.",
    ("interlock_fired", "not_fired"): "{column} did not reach {expected} within {within_s} s of the trigger: check the interlock "
                                      "logic and the signal path at {part}.",
}


class _RuleError(Exception):
    """A rule that cannot be evaluated (missing column, bad parameter)."""


class _Trend:
    """The parsed CSV: ``times``, numeric ``data`` columns (``nan`` for an empty or non-numeric cell) and event labels."""

    def __init__(self, header: List[str], times: List[float], data: Dict[str, List[float]], events: List[str]) -> None:
        self.header, self.times, self.data, self.events = header, times, data, events

    def col(self, name: Any) -> List[float]:
        if not isinstance(name, str) or name not in self.data:
            raise _RuleError(f"column {name!r} is not in the CSV (columns: {', '.join(self.header)}).")
        return self.data[name]


def _to_float(text: str) -> float:
    t = (text or "").strip()
    if not t:
        return math.nan
    low = t.lower()
    if low in ("true", "false"):
        return 1.0 if low == "true" else 0.0
    try:
        x = float(t)
    except ValueError:
        return math.nan
    return x if math.isfinite(x) else math.nan


def _invalid(message: str) -> E3DError:
    return E3DError("invalid_value", message, hint="Pass the text of a trend CSV (e3d_pid record writes one) and a list of rules.",
                    docs_anchor="invalid_value")


def _load(csv_text: Any) -> _Trend:
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise _invalid("the trend CSV text is empty.")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
    header = list(reader.fieldnames or [])
    if "t_s" not in header:
        raise _invalid(f"the trend CSV has no t_s column (columns: {', '.join(header) or 'none'}).")
    times: List[float] = []
    data: Dict[str, List[float]] = {h: [] for h in header if h not in ("t_s", "event")}
    events: List[str] = []
    for n, row in enumerate(reader, start=2):
        t = _to_float(row.get("t_s") or "")
        if math.isnan(t) or (times and t < times[-1]):
            raise _invalid(f"line {n}: t_s must be a number that does not decrease.")
        times.append(t)
        events.append((row.get("event") or "").strip())
        for h in data:
            data[h].append(_to_float(row.get(h) or ""))
    if not times:
        raise _invalid("the trend CSV has a header but no rows.")
    return _Trend(header, times, data, events)


# ---- parameters ----

def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _num(rule: Dict[str, Any], key: str, default: Any = None, *, lo: Optional[float] = None, positive: bool = False) -> float:
    if key not in rule:
        if default is None:
            raise _RuleError(f"parameter {key!r} is required.")
        return default
    v = rule[key]
    if not _is_num(v):
        raise _RuleError(f"parameter {key!r} must be a finite number, got {v!r}.")
    if positive and v <= 0:
        raise _RuleError(f"parameter {key!r} must be greater than 0, got {v!r}.")
    if lo is not None and v < lo:
        raise _RuleError(f"parameter {key!r} must be at least {lo:g}, got {v!r}.")
    return float(v)


def _cols(rule: Dict[str, Any], key: str, tr: _Trend, required: bool = True) -> List[str]:
    v = rule.get(key)
    if v is None and not required:
        return []
    names = [v] if isinstance(v, str) else v
    if not isinstance(names, list) or (required and not names) or not all(isinstance(n, str) for n in names):
        raise _RuleError(f"parameter {key!r} must be a column name or a non-empty list of column names.")
    for n in names:
        tr.col(n)
    return list(names)


def _scale(limit: float) -> float:
    return abs(limit) if limit != 0 else 1.0


def _rel(excess: float, limit: float) -> float:
    return excess / _scale(limit)


def _worst(column: str, t: float, value: float) -> Dict[str, Any]:
    return {"column": column, "t_s": float(t), "value": float(value)}


# ---- rule evaluators: (rule, trend) -> outcome dict {pass, detail, worst, excess, mode, ...} ----

def _limit_scan(tr: _Trend, columns: Sequence[str], lo: Optional[float], hi: Optional[float], after_s: float) -> Dict[str, Any]:
    """Scan ``columns`` from ``after_s`` against ``lo`` / ``hi``; return the violation count and the worst one (by relative excess)."""
    n = bad = 0
    best: Optional[Tuple[float, str, int, str]] = None
    for c in columns:
        for i, (t, v) in enumerate(zip(tr.times, tr.col(c))):
            if t < after_s - _EPS or math.isnan(v):
                continue
            n += 1
            if hi is not None and v > hi:
                ex, side = _rel(v - hi, hi), "high"
            elif lo is not None and v < lo:
                ex, side = _rel(lo - v, lo), "low"
            else:
                continue
            bad += 1
            if best is None or ex > best[0]:
                best = (ex, c, i, side)
    if n == 0:
        raise _RuleError(f"no samples at or after t={after_s:g} s in {', '.join(columns)}.")
    out: Dict[str, Any] = {"n": n, "bad": bad, "pass": bad == 0, "worst": None, "excess": None, "mode": None}
    if best is not None:
        ex, c, i, side = best
        out.update(worst=_worst(c, tr.times[i], tr.col(c)[i]), excess=ex, mode=side, index=i)
    return out


def _band_like(rule: Dict[str, Any], tr: _Trend, kind: str) -> Dict[str, Any]:
    cols = _cols(rule, "columns", tr)
    lo = hi = None
    after_s = 0.0
    if kind == "level_band":
        lo, hi = _num(rule, "lo"), _num(rule, "hi")
        if lo > hi:
            raise _RuleError(f"lo ({lo:g}) is above hi ({hi:g}).")
        after_s = _num(rule, "after_s", 0.0, lo=0.0)
        limits = f"[{lo:g}, {hi:g}]"
    elif kind == "no_overflow":
        hi = _num(rule, "max")
        limits = f"<= {hi:g}"
    else:
        lo = _num(rule, "min")
        limits = f">= {lo:g}"
    scan = _limit_scan(tr, cols, lo, hi, after_s)
    when = f" after t={after_s:g} s" if after_s else ""
    if scan["pass"]:
        scan["detail"] = f"all {scan['n']} samples of {', '.join(cols)}{when} within {limits}."
    else:
        w = scan["worst"]
        scan["detail"] = (f"{scan['bad']} of {scan['n']} samples{when} outside {limits}; worst {w['value']:g} in {w['column']} "
                          f"at t={w['t_s']:g} s.")
    scan["column"] = ", ".join(cols)
    return scan


def _rule_level_band(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    return _band_like(rule, tr, "level_band")


def _rule_no_overflow(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    return _band_like(rule, tr, "no_overflow")


def _rule_no_run_dry(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    return _band_like(rule, tr, "no_run_dry")


def _event_times(tr: _Trend) -> List[float]:
    return [t for t, e in zip(tr.times, tr.events) if e]


def _sign_changes(values: List[float]) -> int:
    signs = [v > 0 for v in values if v != 0]
    return sum(1 for a, b in zip(signs, signs[1:]) if a != b)


def _rule_loop_settles(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    pv_name = rule.get("pv")
    pv = tr.col(pv_name)
    sp_param = rule.get("sp")
    if _is_num(sp_param):
        sp, sp_label = [float(sp_param)] * len(tr.times), f"{float(sp_param):g}"
    elif isinstance(sp_param, str):
        sp, sp_label = tr.col(sp_param), sp_param
    else:
        raise _RuleError("parameter 'sp' must be a column name or a number.")
    band = _num(rule, "band", positive=True)
    within = _num(rule, "within_s", lo=0.0)
    if "after" in rule:
        raw = rule["after"]
        if not isinstance(raw, list) or not raw or not all(_is_num(a) and a >= 0 for a in raw):
            raise _RuleError("parameter 'after' must be a non-empty list of times in seconds.")
        after = sorted({float(a) for a in raw})
    else:
        after = sorted(set(_event_times(tr)))
        if not after:
            raise _RuleError("no 'after' times given and the CSV has no event labels to take them from.")
    if after[-1] > tr.times[-1] + _EPS:
        raise _RuleError(f"after time {after[-1]:g} s is beyond the end of the run ({tr.times[-1]:g} s).")
    checks: List[Dict[str, Any]] = []
    worst_seg: Optional[Tuple[float, Dict[str, Any], bool]] = None
    for k, T in enumerate(after):
        end = after[k + 1] if k + 1 < len(after) else math.inf
        idx = [i for i, t in enumerate(tr.times) if T - _EPS <= t < end - _EPS and not math.isnan(pv[i]) and not math.isnan(sp[i])]
        if not idx:
            raise _RuleError(f"no samples of {pv_name} and {sp_label} after t={T:g} s.")
        err = [pv[i] - sp[i] for i in idx]
        outs = [j for j, e in enumerate(err) if abs(e) > band]
        if not outs:
            settle_t: Optional[float] = tr.times[idx[0]]
        elif outs[-1] == len(idx) - 1:
            settle_t = None
        else:
            settle_t = tr.times[idx[outs[-1] + 1]]
        elapsed = None if settle_t is None else max(0.0, settle_t - T)
        ok = elapsed is not None and elapsed <= within + _EPS
        checks.append({"after_s": T, "ok": ok, "settle_s": elapsed})
        if ok:
            continue
        span = (tr.times[idx[-1]] - T) if elapsed is None else elapsed
        ex = (span - within) / (within if within > 0 else 1.0)
        late = [j for j, i in enumerate(idx) if tr.times[i] >= T + within - _EPS] or list(range(len(idx)))
        jw = max(late, key=lambda j: abs(err[j]))
        checks[-1]["oscillating"] = _sign_changes([err[j] for j in outs]) >= 2
        if worst_seg is None or ex > worst_seg[0]:
            worst_seg = (ex, _worst(str(pv_name), tr.times[idx[jw]], pv[idx[jw]]), bool(checks[-1]["oscillating"]))
    out: Dict[str, Any] = {"pass": worst_seg is None, "checks": checks, "column": f"{pv_name} vs {sp_label}", "pv": pv_name}
    if worst_seg is None:
        slowest = max(c["settle_s"] for c in checks)
        out.update(detail=f"{pv_name} settled within {band:g} of {sp_label} in {slowest:g} s or less after each of "
                          f"{len(checks)} time(s) (allowed {within:g} s).", worst=None, excess=None, mode=None)
    else:
        ex, worst, osc = worst_seg
        bad = [c for c in checks if not c["ok"]]
        out.update(detail=f"{pv_name} did not settle within {band:g} of {sp_label} within {within:g} s after t="
                          f"{', '.join(format(c['after_s'], 'g') for c in bad)} s ({'oscillating' if osc else 'not settling'}); "
                          f"worst {worst['value']:g} at t={worst['t_s']:g} s.",
                   worst=worst, excess=ex, mode="oscillating" if osc else "slow")
    return out


def _rule_pump_cycling(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    name = rule.get("column")
    vals = tr.col(name)
    limit = _num(rule, "max_starts_per_hour", lo=0.0)
    valid = [(t, v) for t, v in zip(tr.times, vals) if not math.isnan(v)]
    if len(valid) < 2 or valid[-1][0] <= valid[0][0]:
        raise _RuleError(f"{name} has fewer than two samples spanning time.")
    starts = [t1 for (_, v0), (t1, v1) in zip(valid, valid[1:]) if v0 < 0.5 <= v1]
    span = valid[-1][0] - valid[0][0]
    rate = len(starts) * 3600.0 / span
    out: Dict[str, Any] = {"pass": rate <= limit + _EPS, "column": name, "worst": None, "excess": None, "mode": None}
    out["detail"] = f"{len(starts)} start(s) of {name} in {span:g} s = {rate:g} per hour (max {limit:g})."
    if not out["pass"]:
        out.update(worst=_worst(name, starts[-1], rate), excess=_rel(rate - limit, limit), mode="cycling")
    return out


def _rule_mass_balance(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    ins, outs = _cols(rule, "inflows", tr), _cols(rule, "outflows", tr, required=False)
    holds = _cols(rule, "holdups", tr, required=False)
    tol = _num(rule, "tolerance_frac", positive=True)
    start = _num(rule, "start_s", tr.times[0])
    end = _num(rule, "end_s", tr.times[-1])
    if start >= end:
        raise _RuleError(f"start_s ({start:g}) must be before end_s ({end:g}).")
    used = ins + outs + holds
    rows = [i for i, t in enumerate(tr.times) if start - _EPS <= t <= end + _EPS and not any(math.isnan(tr.data[c][i]) for c in used)]
    if len(rows) < 2:
        raise _RuleError(f"fewer than two complete rows between t={start:g} s and t={end:g} s.")

    def integral(columns: List[str]) -> float:
        """Trapezoid integral of the summed m3/h columns over the rows, in m3."""
        total = 0.0
        for a, b in zip(rows, rows[1:]):
            fa = sum(tr.data[c][a] for c in columns)
            fb = sum(tr.data[c][b] for c in columns)
            total += 0.5 * (fa + fb) * (tr.times[b] - tr.times[a])
        return total / 3600.0

    i_in, i_out = integral(ins), integral(outs)
    delta = sum(tr.data[c][rows[-1]] - tr.data[c][rows[0]] for c in holds)
    if i_in <= 0:
        raise _RuleError(f"the inflow integral is {i_in:g} m3; the closure error is relative to it and needs a positive inflow.")
    residual = i_in - i_out - delta
    closure = abs(residual) / i_in
    label = ", ".join(used)
    out: Dict[str, Any] = {"pass": closure <= tol + _EPS, "column": ", ".join(ins), "worst": None, "excess": None, "mode": None,
                           "closure": closure,
                           "detail": f"in {i_in:.4g} m3, out {i_out:.4g} m3, holdup change {delta:.4g} m3: closure error "
                                     f"{closure:.4g} (tolerance {tol:g}) between t={tr.times[rows[0]]:g} and {tr.times[rows[-1]]:g} s."}
    if not out["pass"]:
        out.update(worst=_worst(label, tr.times[rows[-1]], closure), excess=(closure - tol) / tol,
                   mode="unaccounted_out" if residual > 0 else "unaccounted_in")
    return out


def _rule_interlock_fired(rule: Dict[str, Any], tr: _Trend) -> Dict[str, Any]:
    name = rule.get("column")
    vals = tr.col(name)
    at = _num(rule, "at_s", lo=0.0)
    expected = _num(rule, "expected")
    within = _num(rule, "within_s", lo=0.0)
    win = [(t, v) for t, v in zip(tr.times, vals) if at - _EPS <= t <= at + within + _EPS and not math.isnan(v)]
    if not win:
        raise _RuleError(f"no samples of {name} between t={at:g} s and t={at + within:g} s.")
    tol = 1e-9 + 1e-6 * abs(expected)
    hit = next((t for t, v in win if abs(v - expected) <= tol), None)
    out: Dict[str, Any] = {"column": name, "expected": format(expected, "g"), "within_s": format(within, "g"), "worst": None,
                           "excess": None, "mode": None}
    if hit is not None:
        out.update({"pass": True, "detail": f"{name} reached {expected:g} at t={hit:g} s, {hit - at:g} s after t={at:g} s "
                                            f"(allowed {within:g} s)."})
        return out
    if tr.times[-1] < at + within - _EPS:
        raise _RuleError(f"the run ends at {tr.times[-1]:g} s, before the window closes at {at + within:g} s.")
    t_last, v_last = win[-1]
    out.update({"pass": False, "worst": _worst(name, t_last, v_last), "excess": _rel(abs(expected - v_last), expected),
                "mode": "not_fired",
                "detail": f"{name} never reached {expected:g} between t={at:g} s and t={at + within:g} s (last value {v_last:g})."})
    return out


_RULES: Dict[str, Tuple[Callable[[Dict[str, Any], _Trend], Dict[str, Any]], Tuple[str, ...]]] = {
    "level_band": (_rule_level_band, ("columns", "lo", "hi", "after_s")),
    "no_overflow": (_rule_no_overflow, ("columns", "max")),
    "no_run_dry": (_rule_no_run_dry, ("columns", "min")),
    "loop_settles": (_rule_loop_settles, ("pv", "sp", "band", "within_s", "after")),
    "pump_cycling": (_rule_pump_cycling, ("column", "max_starts_per_hour")),
    "mass_balance": (_rule_mass_balance, ("inflows", "outflows", "holdups", "tolerance_frac", "start_s", "end_s")),
    "interlock_fired": (_rule_interlock_fired, ("at_s", "column", "expected", "within_s")),
}


# ---- suggestions ----

def _context(rule: Dict[str, Any]) -> Dict[str, str]:
    ctx = rule.get("context", {})
    if not isinstance(ctx, dict) or any(k not in _CONTEXT_KEYS or not isinstance(v, str) or not v for k, v in ctx.items()):
        raise _RuleError(f"context must be an object with string values for {', '.join(_CONTEXT_KEYS)}.")
    return dict(ctx)


def _at_top_limit(tr: _Trend, column: str, index: int) -> bool:
    """True when ``column`` is within :data:`SATURATION_FRAC` of its range below its run maximum at row ``index``."""
    vals = [v for v in tr.data.get(column, []) if not math.isnan(v)]
    if not vals or index >= len(tr.data[column]) or math.isnan(tr.data[column][index]):
        return False
    lo, hi = min(vals), max(vals)
    return hi > lo and tr.data[column][index] >= hi - SATURATION_FRAC * (hi - lo)


def _suggest(rtype: str, rule: Dict[str, Any], outcome: Dict[str, Any], tr: _Trend) -> str:
    ctx = _context(rule)
    mode = outcome["mode"]
    column = outcome.get("column") or ""
    if rtype in ("level_band", "no_overflow", "no_run_dry"):
        worst = outcome["worst"]
        valve, pump = ctx.get("valve_column"), ctx.get("pump_column")
        part = (pump or valve) if rtype == "no_run_dry" else (valve or pump)
        if mode == "high":
            mode = "high_nopart" if part is None else (
                "high_saturated" if ctx.get("valve_column") and _at_top_limit(tr, ctx["valve_column"], outcome["index"]) else "high")
        column = worst["column"]
        if rtype == "no_run_dry":
            mode = "low"
    elif rtype == "loop_settles":
        part = ctx.get("loop_id")
    elif rtype == "pump_cycling":
        part = ctx.get("pump_column")
    else:
        part = ctx.get("valve_column") or ctx.get("pump_column")
    template = SUGGESTIONS[(rtype, mode)]
    return template.format(column=column, part=part or column, expected=outcome.get("expected", ""),
                           within_s=outcome.get("within_s", ""))


# ---- check ----

def check(csv_text: str, rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Evaluate ``rules`` over the trend ``csv_text`` and return the result described in the module docstring.

    Raises ``invalid_value`` when ``csv_text`` is not a usable trend (no ``t_s`` column, no rows, a decreasing time) or ``rules`` is
    not a list. A bad rule never raises: it becomes an ``error`` entry and the other rules still run.
    """
    if not isinstance(rules, list):
        raise _invalid("rules must be a list of rule objects.")
    tr = _load(csv_text)
    results: List[Dict[str, Any]] = []
    for n, rule in enumerate(rules, start=1):
        rtype = rule.get("type") if isinstance(rule, dict) else None
        rid = str(rule.get("id")) if isinstance(rule, dict) and rule.get("id") is not None else f"{rtype or 'rule'}-{n}"
        entry: Dict[str, Any] = {"id": rid, "type": rtype, "pass": None, "detail": "", "worst": None, "suggestion": None}
        try:
            if not isinstance(rule, dict):
                raise _RuleError("a rule must be an object.")
            if rtype not in _RULES:
                raise _RuleError(f"unknown rule type {rtype!r} (known: {', '.join(RULE_TYPES)}).")
            fn, params = _RULES[rtype]
            extra = sorted(str(k) for k in rule if k not in params and k not in ("id", "type", "context"))
            if extra:
                raise _RuleError(f"unknown parameter(s) {', '.join(extra)} for {rtype} (known: {', '.join(params)}).")
            outcome = fn(rule, tr)
            entry["pass"] = bool(outcome["pass"])
            entry["detail"] = outcome["detail"]
            entry["worst"] = outcome["worst"]
            if "checks" in outcome:
                entry["checks"] = outcome["checks"]
            if not entry["pass"]:
                entry["excess"] = outcome["excess"]
                entry["suggestion"] = _suggest(rtype, rule, outcome, tr)
        except _RuleError as exc:
            entry.update({"pass": None, "detail": str(exc), "error": str(exc), "worst": None, "suggestion": None})
        results.append(entry)
    failed = [r for r in results if r["pass"] is False]
    errors = [r for r in results if r["pass"] is None]
    offenders = sorted(failed, key=lambda r: -r["excess"])
    return {
        "status": "fail" if failed else "error" if errors else "pass",
        "results": results,
        "worst_offenders": [{"id": r["id"], "type": r["type"], "excess": r["excess"], "worst": r["worst"],
                             "suggestion": r["suggestion"], "detail": r["detail"]} for r in offenders],
        "passed": sum(1 for r in results if r["pass"] is True), "failed": len(failed), "errors": len(errors), "rows": len(tr.times),
    }
