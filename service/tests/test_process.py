"""service.process: parameter sidecar, elements, dynamic model (PRD 0019 Task A)."""
from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_graph, process  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
GRAPH = FIXTURES / "pid" / "synthetic_unit.graph.json"
PARAMS = FIXTURES / "process" / "params_synthetic_unit.json"


def fixture_topology():
    g, problems, _w = pid_graph.load(json.loads(GRAPH.read_text(encoding="utf-8")))
    assert problems == []
    return pid_graph.topology(g)


def fixture_raw_params() -> dict:
    return json.loads(PARAMS.read_text(encoding="utf-8"))


def fixture_params(topo=None):
    p, problems = process.load_params(fixture_raw_params(), topo or fixture_topology())
    assert problems == []
    return p


def fixture_model(**kw):
    topo = fixture_topology()
    return process.ProcessModel.from_topology(topo, fixture_params(topo), **kw)


def mini_topology(nodes, edges):
    nn = [{"id": i, "type": t, "label": i, **({"kind": k} if k else {}), **({"attributes": a} if a else {})}
          for i, t, k, a in nodes]
    ee = [{"id": f"E{n}", "source": s, "target": t, "type": "FLOWS_TO"} for n, (s, t) in enumerate(edges, 1)]
    g, problems, _w = pid_graph.load({"generator": "t", "generated_at": "2026-01-01T00:00:00+00:00",
                                      "plant": {"id": "p"}, "nodes": nn, "edges": ee})
    assert problems == []
    return pid_graph.topology(g)


# ---------------------------------------------------------------- params


def test_params_problems_are_collected():
    topo = fixture_topology()
    raw = fixture_raw_params()
    raw["nodes"]["NOPE-1"] = {"kv_m3h_bar": 5.0}
    raw["nodes"]["TK-101"]["diameter_m"] = -2.0
    raw["nodes"]["TK-102"].pop("height_m")
    raw["nodes"]["P-101"]["h0_m"] = float("nan")
    raw["nodes"]["FV-105"].pop("kv_m3h_bar")
    raw["nodes"]["HV-109"]["characteristic"] = "wobbly"
    raw["nodes"]["LT-101"]["eng_hi"] = -1.0
    raw["loops"]["LOOP:NOPE"] = {"sp": 1.0}
    raw["boundaries"]["BOUNDARY:RAW FEED"]["head_m"] = math.inf
    params, problems = process.load_params(raw, topo)
    assert params is None
    text = "\n".join(problems)
    for needle in ("NOPE-1", "TK-101: diameter_m", "TK-102: missing height_m", "P-101: h0_m", "FV-105: missing kv",
                   "HV-109: characteristic", "LT-101: eng_hi", "LOOP:NOPE", "RAW FEED"):
        assert needle in text, needle
    assert len(problems) >= 9


def test_params_fixture_loads_and_round_trips():
    params = fixture_params()
    assert params.fluid["density_kg_m3"] == 1000.0
    again, problems = process.load_params(params.to_json(), fixture_topology())
    assert problems == [] and again.to_json() == params.to_json()


def test_params_not_an_object_and_bad_schema():
    assert process.load_params([], None)[1] == ["params: expected a JSON object"]
    _p, problems = process.load_params({"schema": "x"}, None)
    assert any("schema" in p for p in problems)


# ---------------------------------------------------------------- tank


def test_tank_mass_is_conserved():
    model = fixture_model()
    series = process.run(model, 120.0)
    tank = model.tanks["TK-101"]
    q_in, q_out = series["RUN:E00003.flow_m3h"], series["RUN:E00022.flow_m3h"]
    dv = series["TK-101.volume_m3"][-1] - series["TK-101.volume_m3"][0]
    expected = sum((a - b) / 3600.0 * model.dt_s for a, b in zip(q_in[:-1], q_out[:-1]))
    assert dv == pytest.approx(expected, abs=1e-9)
    assert tank.volume_m3 == pytest.approx(series["TK-101.volume_m3"][-1])


def test_tank_level_from_strapping_table():
    t = process.Tank("T", area_m2=1.0, height_m=2.0, strapping=[[0.0, 0.0], [1.0, 1.0], [2.0, 4.0]])
    assert t.vmax_m3 == pytest.approx(4.0)
    t.volume_m3 = 2.5
    assert t.level_m == pytest.approx(1.5 / 3.0 + 1.0)
    assert t.volume_at(1.5) == pytest.approx(2.5)
    flat = process.Tank("F", area_m2=2.0, height_m=3.0, volume_m3=3.0)
    assert flat.level_m == pytest.approx(1.5)


def test_tank_overflow_and_dry_flags():
    t = process.Tank("T", area_m2=1.0, height_m=2.0, volume_m3=1.9, overflow_frac=0.95)
    assert t.overflowing and not t.dry
    t.step(10.0, 1.0, 0.0)
    assert t.volume_m3 == pytest.approx(2.0) and t.overflowing  # clamped at the top
    t.step(10.0, 0.0, 1.0)
    assert not t.overflowing
    t.step(10.0, 0.0, 1.0)
    assert t.volume_m3 == 0.0 and t.dry


def test_mixing_scalar_in_tank():
    t = process.Tank("T", area_m2=1.0, height_m=2.0, volume_m3=1.0, scalars={"concentration": 0.0})
    q = 0.01
    for _ in range(400):  # 100 s at dt 0.25: one time constant V / q
        t.step(0.25, q, q, {"concentration": q * 10.0})
    assert t.scalars["concentration"] == pytest.approx(10.0 * (1 - math.exp(-1.0)), rel=1e-6)
    assert t.volume_m3 == pytest.approx(1.0)


# ---------------------------------------------------------------- flow elements


def test_closed_valve_gives_zero_flow():
    model = fixture_model()
    series = process.run(model, 60.0, [{"t_s": 5.0, "node_id": "FV-105", "field": "opening_frac", "value": 0.0}])
    flow = series["RUN:E00013.flow_m3h"]
    assert flow[0] > 5.0
    assert flow[-1] == 0.0 and series["FV-105.opening_frac"][-1] == 0.0
    assert series["RUN:E00015.flow_m3h"][-1] == 0.0  # the whole chain stops, downstream of the valve too
    assert process.Valve("V", 10.0, opening=0.0).head_loss(0.0) == 0.0
    assert process.Valve("V", 10.0, opening=0.0).head_loss(0.001) == math.inf


def test_stopped_pump_gives_zero_flow():
    model = fixture_model()
    series = process.run(model, 30.0, [{"t_s": 4.0, "node_id": "P-101", "field": "running", "value": False}])
    assert series["P-101.flow_m3h"][0] > 5.0
    assert series["P-101.flow_m3h"][-1] == 0.0
    assert series["RUN:E00046.flow_m3h"][-1] > 0.0  # TK-102 still drains by gravity
    assert series["P-101.running"][-1] == 0.0


def test_pump_affinity_laws():
    pump = process.CentrifugalPump("P", h0_m=40.0, k_s2_m5=900000.0)
    q = 0.002
    for s in (0.5, 0.8, 1.0):
        assert pump.head(q * s, s) == pytest.approx(s * s * pump.head(q, 1.0))  # H ~ s^2 at Q ~ s
    assert pump.head(0.0, 0.5) == pytest.approx(0.25 * 40.0)
    assert pump.head(0.0) == 40.0
    pd = process.PDPump("PD", q_rated_m3s=0.001, speed_frac=0.5)
    assert pd.flow() == pytest.approx(0.0005)
    pd.running = False
    assert pd.flow() == 0.0


def test_valve_characteristics_endpoints_and_shape():
    for ch in process.CHARACTERISTICS:
        v = process.Valve("V", 10.0, characteristic=ch, rangeability=50.0)
        assert v.f(0.0) == 0.0 and v.f(1.0) == pytest.approx(1.0)
        xs = [i / 20 for i in range(21)]
        ys = [v.f(x) for x in xs]
        assert all(b >= a for a, b in zip(ys, ys[1:]))
        assert v.inverse(v.f(0.37)) == pytest.approx(0.37, abs=1e-6)
    lin, eq, quick = (process.Valve("V", 10.0, characteristic=c) for c in process.CHARACTERISTICS)
    assert lin.f(0.5) == 0.5
    assert eq.f(0.5) < 0.5 < quick.f(0.5)
    assert lin.head_loss(10.0 / 3600.0, 1.0) == pytest.approx(process.VALVE_HEAD_FACTOR)  # Q = Kv at 1 bar of SG 1


def test_valve_stroke_rate_limit():
    v = process.Valve("V", 10.0, stroke_s=10.0, opening=0.0, command=1.0)
    for _ in range(20):  # 5 s
        v.step(0.25)
    assert v.opening == pytest.approx(0.5)
    for _ in range(40):
        v.step(0.25)
    assert v.opening == 1.0
    v.command = 0.9
    v.step(0.25)
    assert v.opening == pytest.approx(0.975)
    instant = process.Valve("W", 10.0, stroke_s=0.0, opening=0.0, command=0.7)
    instant.step(0.25)
    assert instant.opening == 0.7


# ---------------------------------------------------------------- lag, curve, transmitter, PI


def test_lag_reaches_632_percent_after_tau_plus_dead_time():
    lag = process.Lag(tau_s=10.0, dead_s=5.0, y0=0.0, dt_s=0.1)
    ys = [lag.step(1.0) for _ in range(150)]  # 15 s = dead + tau
    assert ys[-1] == pytest.approx(1.0 - math.exp(-1.0), abs=1e-6)
    assert ys[49] == 0.0  # nothing before the dead time has passed
    assert ys[50] > 0.0


def test_curve_is_piecewise_linear():
    curve = [[0.0, 0.0], [1.0, 10.0], [3.0, 12.0]]
    assert process.interp_curve(curve, 0.5) == pytest.approx(5.0)
    assert process.interp_curve(curve, 2.0) == pytest.approx(11.0)
    assert process.interp_curve(curve, -1.0) == 0.0 and process.interp_curve(curve, 9.0) == 12.0
    lag = process.Lag(curve=curve, dt_s=0.1)
    assert lag.step(0.5) == pytest.approx(5.0)


def test_transmitter_clamps_to_range():
    t = process.Transmitter("T", eng_lo=10.0, eng_hi=30.0)
    assert t.value(5.0) == 10.0 and t.value(40.0) == 30.0 and t.value(20.0) == 20.0
    assert t.pct(20.0) == pytest.approx(50.0) and t.pct(99.0) == pytest.approx(100.0) and t.pct(-9.0) == 0.0


def test_pi_velocity_form_clamps_and_acts():
    pi = process.PI(kc=2.0, ti_s=10.0, dt_s=1.0, out=50.0)
    assert pi.step(10.0, 10.0) == 50.0  # on setpoint: holds
    assert pi.step(11.0, 10.0) == pytest.approx(50.0 + 2.0 * (1.0 + 0.1))
    for _ in range(200):
        pi.step(100.0, 0.0)
    assert pi.out == 100.0
    pi.step(0.0, 0.0)
    assert pi.out < 100.0  # no wind-up beyond the clamp: it leaves saturation at once
    direct = process.PI(kc=1.0, ti_s=10.0, dt_s=1.0, action="direct", out=50.0)
    direct.step(10.0, 10.0)
    assert direct.step(10.0, 12.0) > 50.0


# ---------------------------------------------------------------- model


def test_model_from_fixture_topology_runs():
    model = fixture_model()
    assert model.unresolved == []
    assert {"TK-101", "TK-102"} == set(model.tanks) and "P-101" in model.pumps
    assert {"XV-103", "FV-105", "TV-107", "HV-109"} <= set(model.valves)
    assert {"LOOP:F-105", "LOOP:L-101", "LOOP:T-106"} == set(model.loops)  # the interlock loop is not a control loop
    series = process.run(model, 20.0)
    assert len(series["t_s"]) == 81 and series["t_s"][0] == 0.0 and series["t_s"][-1] == 20.0
    assert all(len(v) == 81 for v in series.values())
    assert 5.0 < series["RUN:E00013.flow_m3h"][-1] < 25.0
    assert series["RUN:E00013.flow_m3h"][-1] == series["RUN:E00017.flow_m3h"][-1]  # one chain, one flow
    assert series["FT-105.value"][-1] == pytest.approx(series["RUN:E00013.flow_m3h"][-1], rel=0.2)
    assert 0.0 <= series["TT-106.pct"][-1] <= 100.0
    assert not any(series["TK-101.overflowing"]) and not any(series["TK-102.dry"][5:])


def test_events_change_pump_and_valve():
    model = fixture_model()
    base = process.run(fixture_model(), 120.0)["RUN:E00013.flow_m3h"][-1]
    events = [{"t_s": 10.0, "node_id": "FV-105", "field": "opening_frac", "value": 0.4},
              {"t_s": 60.0, "node_id": "P-101", "field": "speed_frac", "value": 0.8},
              {"t_s": 61.0, "node_id": "BOUNDARY:RAW FEED", "field": "head_m", "value": 12.0}]
    series = process.run(model, 120.0, events)
    flow = series["RUN:E00013.flow_m3h"]
    assert flow[int(30 / 0.25)] < base  # valve moved
    assert flow[-1] < flow[int(50 / 0.25)]  # slower pump, less flow
    assert series["P-101.speed_frac"][-1] == 0.8 and series["FV-105.opening_frac"][-1] == 0.4
    with pytest.raises(ValueError):
        process.run(fixture_model(), 5.0, [{"t_s": 1.0, "node_id": "NOPE", "field": "running", "value": True}])
    with pytest.raises(ValueError):
        process.run(fixture_model(), 5.0, [{"t_s": 1.0, "node_id": "P-101", "field": "opening_frac", "value": 1}])


def test_run_is_deterministic():
    events = [{"t_s": 7.0, "node_id": "XV-103", "field": "opening_frac", "value": 0.8}]
    a = process.run(fixture_model(), 90.0, copy.deepcopy(events))
    b = process.run(fixture_model(), 90.0, copy.deepcopy(events))
    assert a == b and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_temperature_follows_steam_valve():
    model = fixture_model()
    series = process.run(model, 400.0, [{"t_s": 5.0, "node_id": "TV-107", "field": "opening_frac", "value": 0.95}])
    tt = series["TT-106.value"]
    assert tt[-1] > tt[int(5 / 0.25)] + 3.0


def test_tee_is_reported_as_unresolved_never_guessed():
    topo = mini_topology(
        [("SRC", "Boundary", None, {"direction": "source"}), ("TK-A", "Equipment", "tank", None),
         ("V-1", "Component", "ball_valve", None), ("SNK1", "Boundary", None, {"direction": "sink"}),
         ("SNK2", "Boundary", None, {"direction": "sink"})],
        [("SRC", "TK-A"), ("TK-A", "V-1"), ("V-1", "SNK1"), ("V-1", "SNK2")])
    params, problems = process.load_params({"schema": process.SCHEMA, "nodes": {
        "TK-A": {"diameter_m": 1.0, "height_m": 2.0, "level0_frac": 0.5}}}, topo)
    assert problems == []
    model = process.ProcessModel.from_topology(topo, params)
    assert any("V-1" in u and "split" in u for u in model.unresolved)
    series = process.run(model, 5.0)
    assert all(s[-1] == 0.0 for k, s in series.items() if k.endswith(".flow_m3h") and k.startswith("RUN:E"))


def test_tank_without_parameters_is_unresolved():
    topo = mini_topology([("SRC", "Boundary", None, {"direction": "source"}), ("TK-A", "Equipment", "tank", None)],
                         [("SRC", "TK-A")])
    params, _p = process.load_params({"schema": process.SCHEMA}, topo)
    model = process.ProcessModel.from_topology(topo, params)
    assert any("TK-A" in u and "parameters" in u for u in model.unresolved)
