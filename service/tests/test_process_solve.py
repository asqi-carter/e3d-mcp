"""service.process_solve: steady-state solver, flags and write_params (PRD 0019 Task A)."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import process, process_solve  # noqa: E402
from test_process import fixture_model, fixture_params, fixture_raw_params, fixture_topology, mini_topology  # noqa: E402

RUN_PUMP = "RUN:E00013"  # FT-105 -> FV-105, on the pump chain (3 in)


def solve_with(mutate=None, design=None):
    raw = fixture_raw_params()
    if mutate:
        mutate(raw)
    topo = fixture_topology()
    params, problems = process.load_params(raw, topo)
    assert problems == []
    return process_solve.solve(topo, params, design)


def flag_names(sol, node=None):
    return sorted({f["flag"] for f in sol.flags if node is None or f["node"] == node})


def test_solve_fixture_balanced_with_no_flags():
    sol = solve_with()
    assert sol.flags == [], sol.flags
    assert sol.ok
    assert sol.run_flows_m3h[RUN_PUMP] == pytest.approx(12.0, abs=1e-6)  # the flow loop setpoint
    assert sol.run_flows_m3h["RUN:E00003"] == pytest.approx(12.0, abs=1e-6)  # level loop: inflow = outflow
    assert sol.run_flows_m3h["RUN:E00046"] == pytest.approx(12.0, abs=1e-6)
    assert sol.run_flows_m3h["RUN:E00026"] == pytest.approx(5.0, abs=1e-6)  # utility flow that gives the temperature
    pump = sol.pumps["P-101"]
    assert pump["q_m3h"] == pytest.approx(12.0, abs=1e-6)
    assert pump["head_m"] == pytest.approx(30.0, abs=0.5) and pump["margin_m"] > 0.0
    for vid in ("XV-103", "FV-105", "TV-107"):
        assert 0.05 < sol.valves[vid]["opening_frac"] < 0.95
    assert 0.0 < sol.valves["HV-109"]["opening_frac"] <= 1.0  # not decided: the input position
    assert sol.tanks["TK-101"]["level_m"] == pytest.approx(1.6)  # the level loop setpoint
    for tid, t in sol.tanks.items():
        assert t["inflow_m3h"] == pytest.approx(t["outflow_m3h"], abs=1e-6), tid
        assert 0.0 < t["level_m"] < t["height_m"]
    assert sol.run_scalars["RUN:E00024"]["temperature"] == pytest.approx(60.0, abs=1e-6)
    assert sol.tanks["TK-102"]["scalars"]["temperature"] == pytest.approx(60.0, abs=1e-6)
    assert all(0.5 <= v <= 3.0 for v in sol.velocities_m_s.values() if v > 0)
    assert sol.to_dict()["flags"] == [] and sol.to_dict() == process_solve.solve(
        fixture_topology(), fixture_params()).to_dict()  # deterministic


def test_solved_operating_point_is_steady_in_the_dynamic_model():
    topo = fixture_topology()
    params = fixture_params(topo)
    filled = process_solve.write_params(process_solve.solve(topo, params), params)
    model = process.ProcessModel.from_topology(topo, filled)
    series = process.run(model, 200.0)
    assert series["RUN:E00013.flow_m3h"][-1] == pytest.approx(12.0, abs=0.02)
    assert series["RUN:E00026.flow_m3h"][-1] == pytest.approx(5.0, abs=0.02)
    for tid in ("TK-101", "TK-102"):
        assert abs(series[f"{tid}.level_m"][-1] - series[f"{tid}.level_m"][0]) < 0.01
    assert series["TT-106.value"][-1] == pytest.approx(60.0, abs=0.05)


def test_solve_flags_pump_cannot_deliver():
    sol = solve_with(design={"setpoints": {"LOOP:F-105": 40.0}})
    assert "pump_cannot_deliver" in flag_names(sol, "P-101")
    assert not sol.ok
    assert all(isinstance(f["message"], str) and f["node"] for f in sol.flags)


def test_solve_flags_tank_not_balanced():
    def small_outlet(raw):
        raw["nodes"]["HV-109"]["kv_m3h_bar"] = 3.0

    sol = solve_with(small_outlet)
    assert "tank_not_balanced" in flag_names(sol, "TK-102")  # 12 m3/h in, a few m3/h out at the highest level
    assert "tank_not_balanced" not in flag_names(sol, "TK-101")


def test_solve_flags_velocity_out_of_range():
    sol = solve_with(design={"velocity_band_m_s": [1.5, 3.0]})
    flagged = [f for f in sol.flags if f["flag"] == "velocity_out_of_range"]
    assert flagged and all(f["node"].startswith("RUN:") for f in flagged)
    assert "RUN:E00013" in {f["node"] for f in flagged}
    assert not [f for f in solve_with().flags if f["flag"] == "velocity_out_of_range"]  # default 0.5 to 3 m/s


def test_solve_flags_loop_no_authority():
    def oversized(raw):
        raw["nodes"]["FV-105"]["kv_m3h_bar"] = 4000.0  # sits under 5 % open at the design point

    def undersized(raw):
        raw["nodes"]["FV-105"]["kv_m3h_bar"] = 6.0  # cannot pass the setpoint flow

    assert "loop_no_authority" in flag_names(solve_with(oversized), "FV-105")
    assert "loop_no_authority" in flag_names(solve_with(undersized), "FV-105")
    assert "loop_no_authority" not in flag_names(solve_with())


def test_solve_flags_infeasible_when_no_flow_satisfies_the_chain():
    def weak_supply(raw):
        raw["boundaries"]["BOUNDARY:RAW FEED"]["head_m"] = 0.5  # below the tank level it must fill against

    sol = solve_with(weak_supply)
    assert "infeasible" in flag_names(sol, "XV-103") or "infeasible" in flag_names(sol)


def _tee():
    topo = mini_topology(
        [("SRC", "Boundary", None, {"direction": "source"}), ("TK-A", "Equipment", "tank", None),
         ("V-1", "Component", "ball_valve", None), ("SNK1", "Boundary", None, {"direction": "sink"}),
         ("SNK2", "Boundary", None, {"direction": "sink"})],
        [("SRC", "TK-A"), ("TK-A", "V-1"), ("V-1", "SNK1"), ("V-1", "SNK2")])
    params, problems = process.load_params({
        "schema": process.SCHEMA,
        "nodes": {"TK-A": {"diameter_m": 1.0, "height_m": 2.0, "level0_frac": 0.5}},
        "boundaries": {"SRC": {"q_m3h": 4.0}}}, topo)
    assert problems == []
    return topo, params


def test_solve_flags_underdetermined_split():
    topo, params = _tee()
    sol = process_solve.solve(topo, params)
    assert "underdetermined" in flag_names(sol, "V-1")
    ruled = process_solve.solve(topo, params, {"splits": {"V-1": {"RUN:E3": 0.75, "RUN:E4": 0.25}}})
    assert "underdetermined" not in flag_names(ruled)
    assert ruled.run_flows_m3h["RUN:E3"] == pytest.approx(3.0) and ruled.run_flows_m3h["RUN:E4"] == pytest.approx(1.0)
    bad = process_solve.solve(topo, params, {"splits": {"V-1": {"RUN:E3": 0.75, "RUN:E4": 0.5}}})
    assert "underdetermined" in flag_names(bad, "V-1")  # fractions that do not add to one are not a rule


def test_write_params_fills_operating_point_only():
    topo = fixture_topology()
    params = fixture_params(topo)
    before = copy.deepcopy(params.to_json())
    sol = process_solve.solve(topo, params)
    filled = process_solve.write_params(sol, params)
    assert params.to_json() == before  # the input is not touched
    assert filled is not params
    after = filled.to_json()
    changed = {}
    for section in ("fluid", "nodes", "boundaries", "loops"):
        for key in sorted(set(before[section]) | set(after[section])):
            b, a = before[section].get(key, {}), after[section].get(key, {})
            for field in sorted(set(b) | set(a)) if isinstance(a, dict) else []:
                if b.get(field) != a.get(field):
                    changed.setdefault(key, set()).add(field)
    assert changed == {"XV-103": {"opening0_frac"}, "FV-105": {"opening0_frac"}, "TV-107": {"opening0_frac"},
                       "TK-101": {"level0_frac"}, "TK-102": {"level0_frac"}} or \
        set(changed) <= {"XV-103", "FV-105", "TV-107", "TK-101", "TK-102"}
    assert all(fields <= {"opening0_frac", "level0_frac", "speed0_frac"} for fields in changed.values())
    assert after["nodes"]["FV-105"]["opening0_frac"] == pytest.approx(sol.valves["FV-105"]["opening_frac"])
    assert after["nodes"]["TK-102"]["level0_frac"] == pytest.approx(sol.tanks["TK-102"]["level_frac"])
    assert after["nodes"]["HV-109"] == before["nodes"]["HV-109"]  # a position the solver did not decide
    assert after["nodes"]["P-101"] == before["nodes"]["P-101"]  # no speed loop: the speed is an input
    again, problems = process.load_params(after, topo)
    assert problems == [] and again is not None
