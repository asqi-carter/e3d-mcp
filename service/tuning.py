"""Loop identification and PI tuning on the reference process model (PRD 0019, Task A). Standard library only.

Bump-test every loop of a :class:`service.process.ProcessModel` in one staggered run, fit a first-order-plus-dead-time
(self-regulating) or integrating-plus-dead-time (level) model to each response, derive IMC (lambda) PI gains, and check
them in closed loop with the reference :class:`service.process.PI`. Gains are in % output per engineering unit and
seconds. Deterministic: no randomness, no wall clock.
"""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, List, Optional, Sequence

from . import process

DEFAULT_STEP_FRAC = 0.1
DEFAULT_SETTLE_S = 240.0
DEFAULT_SPACING_S = 120.0
LEAD_S = 20.0  # quiet time before the first bump
PRE_MAX_S = 30.0  # baseline kept before each bump
INTEGRATING_MIN_LAMBDA_S = 10.0  # a level loop has no tau: lambda is at least this
SETTLE_BAND_FRAC = 0.02  # of the setpoint step
OSCILLATION_CROSSINGS = 3  # error sign changes (outside the band) that make a response oscillating
SP_STEP_SPAN_FRAC = 0.05  # default setpoint step: this fraction of the transmitter span


def _step_index(u: Sequence[float]) -> Optional[int]:
    """Index of the first sample where ``u`` has moved 1 % of its total change from its start (``None``: no step)."""
    tail = sum(u[-5:]) / len(u[-5:])
    du = tail - u[0]
    if abs(du) < 1e-12:
        return None
    for i, x in enumerate(u):
        if abs(x - u[0]) >= 0.01 * abs(du):
            return i
    return None


def _prepare(t: Sequence[float], u: Sequence[float], y: Sequence[float]) -> Dict[str, Any]:
    if not (len(t) == len(u) == len(y)) or len(t) < 8:
        raise ValueError("t, u and y must have the same length (at least 8 samples)")
    s = _step_index(u)
    if s is None:
        raise ValueError("u has no step")
    dt = (t[-1] - t[0]) / (len(t) - 1)
    du = sum(u[-5:]) / len(u[-5:]) - u[0]
    return {"s": s, "dt": dt, "du": du, "t0": t[s] - dt}  # the sample where u changes already shows the response


def _baseline(y: Sequence[float], s: int) -> float:
    pre = list(y[max(0, s - 8):s]) or [y[0]]
    return sum(pre) / len(pre)


def _fopdt_shape(ts: Sequence[float], t0: float, theta: float, tau: float) -> List[float]:
    return [0.0 if t <= t0 + theta else 1.0 - math.exp(-(t - t0 - theta) / tau) for t in ts]


def _fit_gain(shape: Sequence[float], r: Sequence[float]) -> float:
    den = sum(g * g for g in shape)
    return sum(g * v for g, v in zip(shape, r)) / den if den > 0.0 else 0.0


def fit_fopdt(t: Sequence[float], u: Sequence[float], y: Sequence[float]) -> Dict[str, float]:
    """Fit ``y = y0 + K du (1 - exp(-(t - t0 - theta) / tau))`` to a step response.

    ``u`` is the step input (``K`` is per unit of ``u``), ``t`` in seconds. The start is the two-point 28.3 / 63.2 %
    estimate (``tau = 1.5 (t63 - t28)``, ``theta = t63 - tau``), refined by a bounded, shrinking grid search on the
    sum of squared errors (``K`` is the least-squares gain for each ``(theta, tau)``).
    Returns ``{K, tau_s, theta_s, fit_rms}``; a flat response gives ``K = 0``.
    """
    p = _prepare(t, u, y)
    s, dt, du, t0 = p["s"], p["dt"], p["du"], p["t0"]
    y0 = _baseline(y, s)
    tail = list(y[-max(3, len(y) // 20):])
    dy = sum(tail) / len(tail) - y0
    ts = [x for x in t[s:]]
    r = [v - y0 for v in y[s:]]
    if abs(dy) < 1e-12 * max(1.0, abs(y0)) or abs(dy) < 1e-9:
        return {"K": 0.0, "tau_s": 0.0, "theta_s": 0.0, "fit_rms": math.sqrt(sum(v * v for v in r) / len(r))}

    def crossing(frac: float) -> float:
        target = frac * dy
        for i in range(1, len(r)):
            a, b = r[i - 1], r[i]
            if (a - target) * (b - target) <= 0.0 and a != b:
                return ts[i - 1] + (ts[i] - ts[i - 1]) * (target - a) / (b - a)
        return ts[-1]

    t28, t63 = crossing(0.283) - t0, crossing(0.632) - t0
    tau0 = max(1.5 * (t63 - t28), dt)
    theta0 = max(t63 - tau0, 0.0)
    stride = max(1, len(ts) // 400)  # at most about 400 points in the search
    ts_s, r_s = ts[::stride], r[::stride]

    def sse(theta: float, tau: float) -> tuple:
        shape = _fopdt_shape(ts_s, t0, theta, tau)
        k = _fit_gain(shape, r_s)
        return sum((k * g - v) ** 2 for g, v in zip(shape, r_s)), k

    th_lo, th_hi = 0.0, 3.0 * theta0 + 4.0 * dt
    ta_lo, ta_hi = tau0 / 3.0, tau0 * 3.0
    best = (math.inf, theta0, tau0, dy)
    for _ in range(5):
        n = 15
        for i in range(n):
            theta = th_lo + (th_hi - th_lo) * i / (n - 1)
            for j in range(n):
                tau = ta_lo * (ta_hi / ta_lo) ** (j / (n - 1))
                e, k = sse(theta, tau)
                if e < best[0]:
                    best = (e, theta, tau, k)
        _e, theta, tau, _k = best
        w_th, w_ta = (th_hi - th_lo) / 4.0, (ta_hi / ta_lo) ** 0.25
        th_lo, th_hi = max(0.0, theta - w_th), theta + w_th
        ta_lo, ta_hi = max(tau / w_ta, 1e-3), tau * w_ta
    _e, theta, tau, k = best
    shape = _fopdt_shape(ts, t0, theta, tau)
    rms = math.sqrt(sum((k * g - v) ** 2 for g, v in zip(shape, r)) / len(r))
    return {"K": k / du, "tau_s": tau, "theta_s": theta, "fit_rms": rms}


def fit_integrating(t: Sequence[float], u: Sequence[float], y: Sequence[float]) -> Dict[str, float]:
    """Fit the slope response of an integrating process (a level): ``dy/dt = Ki du`` after ``theta``.

    Any slope before the step is taken out. ``Ki`` is in ``y`` units per second per unit of ``u``. The line is fitted
    on the last 60 % of the response, so lags show up as extra ``theta``. Returns ``{Ki, theta_s, fit_rms}``.
    """
    p = _prepare(t, u, y)
    s, dt, du, t0 = p["s"], p["dt"], p["du"], p["t0"]
    slope0 = 0.0
    if s >= 5:
        pt, py = t[:s], y[:s]
        mt, my = sum(pt) / s, sum(py) / s
        var = sum((a - mt) ** 2 for a in pt)
        slope0 = sum((a - mt) * (b - my) for a, b in zip(pt, py)) / var if var > 0.0 else 0.0
    y0 = _baseline(y, s)
    ts = list(t[s:])
    r = [v - y0 - slope0 * (a - t0) for a, v in zip(ts, y[s:])]
    start = t0 + 0.4 * (ts[-1] - t0)
    pts = [(a, v) for a, v in zip(ts, r) if a >= start]
    if len(pts) < 3:
        pts = list(zip(ts, r))
    mt, mr = sum(a for a, _ in pts) / len(pts), sum(v for _, v in pts) / len(pts)
    var = sum((a - mt) ** 2 for a, _ in pts)
    slope = sum((a - mt) * (v - mr) for a, v in pts) / var if var > 0.0 else 0.0
    if abs(slope) < 1e-15:
        return {"Ki": 0.0, "theta_s": 0.0, "fit_rms": math.sqrt(sum(v * v for v in r) / len(r))}
    cross = mt - mr / slope  # where the fitted line meets the baseline
    theta = max(0.0, cross - t0)
    rms = math.sqrt(sum((v - (0.0 if a <= t0 + theta else slope * (a - t0 - theta))) ** 2
                        for a, v in zip(ts, r)) / len(r))
    return {"Ki": slope / du, "theta_s": theta, "fit_rms": rms}


def imc_pi(model: Dict[str, float], lambda_s: Optional[float] = None) -> Dict[str, Any]:
    """IMC (lambda) PI gains from a fitted model.

    Self-regulating (``K``, ``tau_s``, ``theta_s``): ``Kc = tau / (K (lambda + theta))``, ``Ti = tau``, default
    ``lambda = max(tau, 3 theta)``. Integrating (``Ki``, ``theta_s``): ``Kc = (2 lambda + theta) / (Ki (lambda + theta)^2)``,
    ``Ti = 2 lambda + theta``, default ``lambda = max(3 theta, 10 s)``. ``Kc`` is a positive magnitude in % output per
    engineering unit; ``action`` is ``"direct"`` when the process gain is negative. Returns
    ``{kc, ti_s, action, lambda_s, kind}``.
    """
    theta = float(model.get("theta_s", 0.0))
    if "Ki" in model:
        ki = float(model["Ki"])
        if ki == 0.0:
            raise ValueError("cannot tune a loop with no response (Ki = 0)")
        lam = float(lambda_s) if lambda_s is not None else max(3.0 * theta, INTEGRATING_MIN_LAMBDA_S)
        kc = (2.0 * lam + theta) / (abs(ki) * (lam + theta) ** 2)
        return {"kc": kc, "ti_s": 2.0 * lam + theta, "action": "reverse" if ki > 0 else "direct", "lambda_s": lam,
                "kind": "integrating"}
    k, tau = float(model["K"]), float(model["tau_s"])
    if k == 0.0 or tau <= 0.0:
        raise ValueError("cannot tune a loop with no response (K = 0)")
    lam = float(lambda_s) if lambda_s is not None else max(tau, 3.0 * theta)
    return {"kc": tau / (abs(k) * (lam + theta)), "ti_s": tau, "action": "reverse" if k > 0 else "direct",
            "lambda_s": lam, "kind": "self_regulating"}


# ------------------------------------------------------------------ simulation helpers


def _final_signal(model: process.ProcessModel, final: str) -> Dict[str, Any]:
    if final in model.valves:
        return {"field": "opening_frac", "key": f"{final}.opening_frac", "base": model.valves[final].opening}
    return {"field": "speed_frac", "key": f"{final}.speed_frac", "base": model.pumps[final].speed_frac}


def bump_test_all(model: process.ProcessModel, loops: Optional[Sequence[str]] = None,
                  step_frac: float = DEFAULT_STEP_FRAC, settle_s: float = DEFAULT_SETTLE_S,
                  spacing_s: float = DEFAULT_SPACING_S) -> Dict[str, Dict[str, Any]]:
    """Bump the final element of every loop in one simulated run, one after the other.

    Each final element is stepped by ``step_frac`` of its full range (downwards when that would pass the top) at
    ``LEAD_S + i (settle_s + spacing_s)``, held for ``settle_s``, then put back; ``spacing_s`` of quiet follows so the
    next loop starts from a settled plant. The model given is not changed (the run is on a copy). Returns, per loop,
    ``{t_s, u, y, step_t_s, step_pct, kind, variable, sensor, final}``: ``t_s`` counts from the start of that loop's
    window, ``u`` is the final element in % and ``y`` the measurement in engineering units.
    """
    work = copy.deepcopy(model)
    ids = sorted(work.loops) if loops is None else list(loops)
    for lid in ids:
        if lid not in work.loops:
            raise ValueError(f"loop {lid} is not modelled")
    pre_s = min(PRE_MAX_S, 0.25 * spacing_s)
    events: List[Dict[str, Any]] = []
    plan: Dict[str, Dict[str, Any]] = {}
    for i, lid in enumerate(ids):
        spec = work.loops[lid]
        sig = _final_signal(work, spec.final)
        base = sig["base"]
        delta = step_frac if base + step_frac <= 1.0 else -step_frac
        t_step = LEAD_S + i * (settle_s + spacing_s)
        events.append({"t_s": t_step, "node_id": spec.final, "field": sig["field"], "value": base + delta})
        events.append({"t_s": t_step + settle_s, "node_id": spec.final, "field": sig["field"], "value": base})
        plan[lid] = {"t_step": t_step, "sig": sig, "delta": delta, "spec": spec}
    total = LEAD_S + len(ids) * (settle_s + spacing_s)
    series = process.run(work, total, events)
    t_all = series["t_s"]
    out: Dict[str, Dict[str, Any]] = {}
    for lid in ids:
        pl, spec = plan[lid], plan[lid]["spec"]
        lo, hi = pl["t_step"] - pre_s, pl["t_step"] + settle_s
        idx = [i for i, x in enumerate(t_all) if lo - 1e-9 <= x <= hi + 1e-9]
        scale = 100.0
        out[lid] = {"t_s": [t_all[i] - lo for i in idx],
                    "u": [series[pl["sig"]["key"]][i] * scale for i in idx],
                    "y": [series[f"{spec.sensor}.value"][i] for i in idx],
                    "step_t_s": pl["t_step"] - lo, "step_pct": pl["delta"] * scale, "kind": spec.kind,
                    "variable": spec.variable, "sensor": spec.sensor, "final": spec.final, "window_start_s": lo}
    return out


def closed_loop_check(model: process.ProcessModel, loop: str, gains: Dict[str, Any],
                      sp_step: Optional[float] = None, duration_s: Optional[float] = None,
                      pre_s: float = 10.0) -> Dict[str, Any]:
    """Close ``loop`` on a copy of the model with the reference PI and step the setpoint by ``sp_step``.

    The setpoint starts at the current measurement. ``sp_step`` defaults to 5 % of the transmitter span. Returns
    ``{settled, settle_s, overshoot_frac, iae, oscillating}``: ``settle_s`` is the time after the step from which the
    measurement stays within 2 % of the step around the new setpoint (``None`` when it never does), ``overshoot_frac``
    the peak beyond the new setpoint as a fraction of the step, ``iae`` the integral of the absolute error
    (engineering unit seconds) and ``oscillating`` is true when the error changes sign three or more times outside
    that band.
    """
    work = copy.deepcopy(model)
    spec = work.loops[loop]
    sensor = work.sensors[spec.sensor]
    work.prepare()
    sp0 = sensor.value
    if sp_step is None:
        tx = sensor.transmitter
        sp_step = SP_STEP_SPAN_FRAC * ((tx.eng_hi - tx.eng_lo) if tx else max(abs(sp0), 1.0))
    ti = float(gains["ti_s"])
    if duration_s is None:
        duration_s = process.clamp(10.0 * max(ti, 30.0), 200.0, 3000.0)
    pi = process.PI(kc=float(gains["kc"]), ti_s=ti, action=gains.get("action", "reverse"))
    work.attach_pi(loop, pi, sp0)
    series = process.run(work, pre_s + duration_s, [{"t_s": pre_s, "node_id": loop, "field": "sp",
                                                     "value": sp0 + sp_step}])
    t, pv = series["t_s"], series[f"{loop}.pv"]
    sp1 = sp0 + sp_step
    band = max(SETTLE_BAND_FRAC * abs(sp_step), 1e-12)
    post = [i for i, x in enumerate(t) if x >= pre_s - 1e-9]
    err = [pv[i] - sp1 for i in post]
    dt = work.dt_s
    outside = [abs(e) > band for e in err]
    last_out = max((k for k, o in enumerate(outside) if o), default=-1)
    settled = last_out < len(err) - 1
    settle_s = (t[post[last_out + 1]] - pre_s) if settled and last_out >= 0 else (0.0 if settled else None)
    toward = 1.0 if sp_step > 0 else -1.0
    overshoot = max(0.0, max(e * toward for e in err)) / abs(sp_step)
    iae = sum(abs(pv[i] - (sp1 if t[i] >= pre_s else sp0)) for i in range(len(t))) * dt
    signs = [1 if e > 0 else -1 for e, o in zip(err, outside) if o]
    crossings = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    return {"settled": settled, "settle_s": settle_s, "overshoot_frac": overshoot, "iae": iae,
            "oscillating": crossings >= OSCILLATION_CROSSINGS}


def tune_all(model: process.ProcessModel, loops: Optional[Sequence[str]] = None,
             step_frac: float = DEFAULT_STEP_FRAC, settle_s: float = DEFAULT_SETTLE_S,
             spacing_s: float = DEFAULT_SPACING_S, sp_step: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """Bump-test, fit, tune and check every loop of the plant. Returns ``{loop_id: {fit, gains, check}}``.

    ``fit`` carries ``kind`` plus the fitted numbers; a loop that does not respond gets ``gains`` and ``check`` of
    ``None`` and a ``note``. ``sp_step`` optionally gives a setpoint step per loop for the check.
    """
    tests = bump_test_all(model, loops, step_frac, settle_s, spacing_s)
    result: Dict[str, Any] = {}
    for lid in sorted(tests):
        s = tests[lid]
        if s["kind"] == "integrating":
            fit: Dict[str, Any] = dict(fit_integrating(s["t_s"], s["u"], s["y"]))
        else:
            fit = dict(fit_fopdt(s["t_s"], s["u"], s["y"]))
        fit["kind"] = s["kind"]
        try:
            gains: Optional[Dict[str, Any]] = imc_pi(fit)
        except ValueError as exc:
            result[lid] = {"fit": fit, "gains": None, "check": None, "note": str(exc)}
            continue
        check = closed_loop_check(model, lid, gains, (sp_step or {}).get(lid))
        result[lid] = {"fit": fit, "gains": gains, "check": check}
    return result
