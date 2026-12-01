"""service.tuning: FOPDT / integrating fits, IMC gains, bump tests and closed-loop checks (PRD 0019 Task A)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import process, tuning  # noqa: E402
from test_process import fixture_params, fixture_topology  # noqa: E402

DT = 0.25
LOOPS = ["LOOP:F-105", "LOOP:L-101", "LOOP:T-106"]


def plant():
    topo = fixture_topology()
    return process.ProcessModel.from_topology(topo, fixture_params(topo))


def test_fit_fopdt_recovers_known_model():
    k, tau, theta, y0 = 2.5, 20.0, 3.0, 5.0
    lag = process.Lag(tau, theta, dt_s=DT)
    t = [i * DT for i in range(1000)]
    u = [0.0 if x < 10.0 else 4.0 for x in t]
    y = [y0 + k * lag.step(v) for v in u]
    fit = tuning.fit_fopdt(t, u, y)
    assert fit["K"] == pytest.approx(k, rel=0.10)  # K is per unit of u: dy / du = 10 / 4
    assert fit["tau_s"] == pytest.approx(tau, rel=0.10)
    assert abs(fit["theta_s"] - theta) <= max(0.1 * theta, DT)
    assert fit["fit_rms"] < 0.05
    flat = tuning.fit_fopdt(t, u, [1.0] * len(t))
    assert flat["K"] == 0.0
    with pytest.raises(ValueError):
        tuning.fit_fopdt(t, [0.0] * len(t), y)  # no step in u


def test_fit_integrating_recovers_slope():
    ki, theta, drift = 0.002, 2.0, 0.001
    n = int(theta / DT)
    t = [i * DT for i in range(800)]
    s = 40
    u = [0.0 if i < s else 5.0 for i in range(len(t))]
    y, level = [], 1.0
    for i in range(len(t)):
        level += (drift + (ki * u[i - n] if i - n >= 0 else 0.0)) * DT
        y.append(level)
    fit = tuning.fit_integrating(t, u, y)
    assert fit["Ki"] == pytest.approx(ki, rel=0.10)
    assert abs(fit["theta_s"] - theta) <= max(0.1 * theta, DT)


def test_imc_pi_formulas():
    g = tuning.imc_pi({"K": 2.0, "tau_s": 20.0, "theta_s": 3.0})
    assert g["lambda_s"] == pytest.approx(20.0)  # max(tau, 3 theta)
    assert g["kc"] == pytest.approx(20.0 / (2.0 * (20.0 + 3.0)))
    assert g["ti_s"] == pytest.approx(20.0) and g["action"] == "reverse"
    slow_dead = tuning.imc_pi({"K": 2.0, "tau_s": 5.0, "theta_s": 4.0})
    assert slow_dead["lambda_s"] == pytest.approx(12.0)
    custom = tuning.imc_pi({"K": 2.0, "tau_s": 20.0, "theta_s": 3.0}, lambda_s=10.0)
    assert custom["kc"] == pytest.approx(20.0 / (2.0 * 13.0))
    neg = tuning.imc_pi({"K": -2.0, "tau_s": 20.0, "theta_s": 3.0})
    assert neg["action"] == "direct" and neg["kc"] == pytest.approx(g["kc"])
    i = tuning.imc_pi({"Ki": 0.01, "theta_s": 2.0}, lambda_s=10.0)
    assert i["kc"] == pytest.approx((2 * 10.0 + 2.0) / (0.01 * (10.0 + 2.0) ** 2))
    assert i["ti_s"] == pytest.approx(2 * 10.0 + 2.0)
    with pytest.raises(ValueError):
        tuning.imc_pi({"K": 0.0, "tau_s": 20.0, "theta_s": 3.0})


def test_tuned_loop_settles_without_oscillation():
    model = plant()
    tests = tuning.bump_test_all(model, ["LOOP:F-105"])
    s = tests["LOOP:F-105"]
    fit = tuning.fit_fopdt(s["t_s"], s["u"], s["y"])
    assert fit["K"] > 0.0 and fit["tau_s"] > 0.0
    gains = tuning.imc_pi(fit)
    check = tuning.closed_loop_check(model, "LOOP:F-105", gains, sp_step=1.5)
    assert check["settled"] and not check["oscillating"], check
    assert check["overshoot_frac"] < 0.15 and check["iae"] > 0.0 and check["settle_s"] < 120.0
    wild = tuning.closed_loop_check(model, "LOOP:F-105", {"kc": gains["kc"] * 60.0, "ti_s": gains["ti_s"] / 20.0,
                                                          "action": "reverse"}, sp_step=1.5)
    assert wild["oscillating"] or not wild["settled"]  # the check can tell a bad tuning from a good one


def test_bump_test_all_staggers_loops_in_one_run(monkeypatch):
    model = plant()
    calls = []
    real_run = process.run

    def counting(m, seconds, events=None):
        calls.append((seconds, list(events or [])))
        return real_run(m, seconds, events)

    monkeypatch.setattr(tuning.process, "run", counting)
    before = model.snapshot()
    tests = tuning.bump_test_all(model, LOOPS, settle_s=120.0, spacing_s=60.0)
    assert len(calls) == 1  # one simulated run for all loops
    assert sorted(tests) == sorted(LOOPS)
    starts = sorted(tests[lid]["window_start_s"] + tests[lid]["step_t_s"] for lid in LOOPS)
    assert all(b - a >= 120.0 + 60.0 - 1e-9 for a, b in zip(starts, starts[1:]))  # staggered, one at a time
    for lid, s in tests.items():
        assert len(s["t_s"]) == len(s["u"]) == len(s["y"]) > 100
        k = int(round(s["step_t_s"] / DT))
        assert max(s["u"][:k]) - min(s["u"][:k]) < 1e-9  # quiet before its own bump
        assert abs(s["u"][-1] - s["u"][0]) == pytest.approx(abs(s["step_pct"]), abs=0.05)
        assert abs(s["step_pct"]) == pytest.approx(10.0)
    assert model.snapshot() == before  # the model given is not changed
    assert tests["LOOP:L-101"]["kind"] == "integrating" and tests["LOOP:F-105"]["kind"] == "self_regulating"


def test_tune_all_returns_every_loop():
    result = tuning.tune_all(plant())
    assert sorted(result) == LOOPS
    for lid, r in result.items():
        assert set(r) >= {"fit", "gains", "check"}, lid
        assert r["gains"]["kc"] > 0.0 and r["gains"]["ti_s"] > 0.0, lid
        assert r["check"]["settled"] and not r["check"]["oscillating"], (lid, r["check"])
    assert "Ki" in result["LOOP:L-101"]["fit"] and "tau_s" in result["LOOP:F-105"]["fit"]
    assert result["LOOP:F-105"]["fit"]["K"] > 0.0
    assert result == tuning.tune_all(plant())  # deterministic
