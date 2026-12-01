"""PRD 0020 task C: the PidProcess pH and lime script layer (``service/pid_process.py``, ``bridge/PidProcess.cs``)."""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from service import bridge, pid_graph, pid_process, process
from service.errors import E3DError
from service.upstream import UpstreamResult

FIXTURES = Path(__file__).parent / "fixtures" / "tp"
GRAPH = FIXTURES / "neutralise_unit.graph.json"
PARAMS = FIXTURES / "neutralise_unit.params.json"
SCRIPT = Path(__file__).resolve().parents[2] / "bridge" / "PidProcess.cs"

NAMES = {"TK-202": "LimeTank", "R-201": "Reactor", "AE-201": "AE201"}


def raw_graph() -> Dict[str, Any]:
    return json.loads(GRAPH.read_text(encoding="utf-8"))


def raw_params() -> Dict[str, Any]:
    return json.loads(PARAMS.read_text(encoding="utf-8"))


def topo():
    g, problems, _w = pid_graph.load(raw_graph())
    assert problems == []
    return pid_graph.topology(g)


def sidecar(t=None):
    p, problems = process.load_params(raw_params(), t or topo())
    assert problems == []
    return p


def run_id(t, frm: str, to: str) -> str:
    return next(r["id"] for r in t.runs if r["from"] == frm and r["to"] == to)


def flows(t=None) -> Dict[str, Dict[str, Any]]:
    t = t or topo()
    return {
        run_id(t, "BOUNDARY:LIME SLURRY", "TK-202"): {"visual": "LimeSource", "property": "Flow", "scale": 1.0},
        run_id(t, "FT-201", "R-201"): {"visual": "FeedMeter", "property": "Flow", "scale": 1.0},
        run_id(t, "P-202", "R-201"): {"visual": "DosePump", "property": "CurrentFlow", "scale": 1.0},
    }


def build(options: Optional[Dict[str, Any]] = None, drop_flow: Optional[Tuple[str, str]] = None,
          names: Optional[Dict[str, str]] = None, params=None):
    t = topo()
    fl = flows(t)
    if drop_flow:
        fl.pop(run_id(t, *drop_flow))
    return pid_process.config(t, params or sidecar(t), NAMES if names is None else names, fl, options)


def tank_cfg(visual: str, inflows: List[Dict[str, Any]], zones: int = 1) -> Dict[str, Any]:
    return {"visual": visual, "zones": zones, "inflows": inflows}


def inflow(visual: str, conc: Any, scale: float = 1.0, lag: float = 0.0) -> Dict[str, Any]:
    return {"flow": {"visual": visual, "property": "Flow", "scale": scale}, "conc": conc, "lag_tau_s": lag}


def mini_config(tanks: List[Dict[str, Any]], analysers: Optional[List[Dict[str, Any]]] = None,
                mirrors: Optional[List[Dict[str, Any]]] = None, dt_s: float = 0.25) -> Dict[str, Any]:
    cfg = {"schema": pid_process.SCHEMA, "dt_s": dt_s, "scalar": "x", "tanks": tanks,
           "analysers": analysers or [], "mirrors": mirrors or []}
    assert pid_process.check_config(cfg) == []
    return cfg


# ---------------------------------------------------------------- fixture


def test_fixture_loads_in_0018_and_0019():
    g, problems, _warnings = pid_graph.load(raw_graph())
    assert problems == [] and g is not None
    t = pid_graph.topology(g)
    kinds = {i["id"]: i["kind"] for i in t.items}
    assert kinds["R-201"] == "reactor" and kinds["TK-202"] == "tank" and kinds["P-202"] == "metering_pump"
    assert g.node("R-201")["attributes"]["shape"] == "rectangular"
    assert [a for a in t.attachments if a["id"] == "AE-201"] == [
        {"id": "AE-201", "kind": "instrument", "target": "R-201", "target_kind": "item"}]
    assert t.loops[0]["sensors"] == ["AE-201"] and t.loops[0]["final_elements"] == ["P-202"]
    assert t.unattached == []
    p, perr = process.load_params(raw_params(), t)
    assert perr == [] and p is not None
    assert p.boundaries["BOUNDARY:ACID FEED"]["scalars"] == {"base_eq_m3": -30.0}
    assert p.boundaries["BOUNDARY:LIME SLURRY"]["scalars"] == {"base_eq_m3": 4000.0}
    ae = p.nodes["AE-201"]
    assert (ae["eng_lo"], ae["eng_hi"]) == (0.0, 14.0) and ae["tau_s"] > 0 and ae["dead_s"] > 0
    xs = [x for x, _y in ae["curve"]]
    ys = [y for _x, y in ae["curve"]]
    assert xs == sorted(xs) and len(set(xs)) == len(xs) and ys == sorted(ys)
    assert ys[0] < 3 < 11 < ys[-1] and min(ys) >= 0 and max(ys) <= 14


# ---------------------------------------------------------------- config builder


def test_config_tracks_analysed_tank_and_upstream():
    cfg, problems = build()
    assert problems == [] and cfg is not None
    assert cfg["schema"] == "e3d-pid-process/1" == pid_process.SCHEMA
    assert cfg["dt_s"] == 0.25 and cfg["scalar"] == "base_eq_m3" and cfg["mirrors"] == []
    # the lime tank is upstream of the analysed reactor: tracked, and listed first
    assert [tk["visual"] for tk in cfg["tanks"]] == ["LimeTank", "Reactor"]
    assert all(tk["zones"] == 1 for tk in cfg["tanks"])
    ae = raw_params()["nodes"]["AE-201"]
    assert cfg["analysers"] == [{"visual": "AE201", "property": "PV", "tank": "Reactor", "zone": 1, "tau_s": ae["tau_s"],
                                 "dead_s": ae["dead_s"], "curve": ae["curve"], "eng_lo": 0.0, "eng_hi": 14.0}]
    json.dumps(cfg)


def test_config_untracked_tank_is_left_out():
    """A tank nobody measures and nothing tracked is downstream of is not in the config."""
    t = topo()
    p = sidecar(t)
    p.nodes["AE-201"].pop("curve")  # no analyser with a curve: nothing is tracked
    cfg, problems = pid_process.config(t, p, NAMES, flows(t))
    assert cfg is None and any("analyser" in x for x in problems)


def test_config_inflow_conc_from_boundary_scalar():
    cfg, problems = build()
    assert problems == []
    lime, reactor = cfg["tanks"]
    assert lime["inflows"] == [{"flow": {"visual": "LimeSource", "property": "Flow", "scale": 1.0}, "conc": 4000.0,
                                "lag_tau_s": 0.0}]
    by_flow = {i["flow"]["visual"]: i for i in reactor["inflows"]}
    assert set(by_flow) == {"FeedMeter", "DosePump"}
    assert by_flow["FeedMeter"]["conc"] == -30.0  # through the feed pump and the meter back to the acid source
    assert by_flow["DosePump"]["conc"] == {"tank": "LimeTank"}
    assert by_flow["DosePump"]["flow"] == {"visual": "DosePump", "property": "CurrentFlow", "scale": 1.0}


def test_config_problems_collected():
    cfg, problems = build(options={"zones": {"R-201": 0, "NOPE": 2}, "dissolution_tau_s": {"P-202": -1.0},
                                   "dt_s": 0.3, "bogus": 1},
                          names={"R-201": "Reactor"})
    assert cfg is None
    text = "\n".join(problems)
    for needle in ("TK-202", "AE-201", "zones", "NOPE", "dissolution_tau_s", "dt_s", "bogus"):
        assert needle in text, (needle, problems)
    assert len(problems) >= 6


def test_unmetered_inflow_is_problem():
    cfg, problems = build(drop_flow=("P-202", "R-201"))
    assert cfg is None
    assert len(problems) == 1 and "unmetered inflow" in problems[0]
    assert "R-201" in problems[0] and run_id(topo(), "P-202", "R-201") in problems[0]
    cfg, problems = build(drop_flow=("BOUNDARY:LIME SLURRY", "TK-202"))
    assert cfg is None and "unmetered inflow" in problems[0] and "TK-202" in problems[0]


def test_config_bad_flow_entry_is_problem():
    t = topo()
    fl = flows(t)
    fl[run_id(t, "FT-201", "R-201")] = {"visual": "FeedMeter", "property": "Flow", "scale": float("nan")}
    cfg, problems = pid_process.config(t, sidecar(t), NAMES, fl)
    assert cfg is None and any("scale" in x for x in problems)
    fl[run_id(t, "FT-201", "R-201")] = {"visual": "", "property": "Flow", "scale": 1.0}
    cfg, problems = pid_process.config(t, sidecar(t), NAMES, fl)
    assert cfg is None and any("visual" in x for x in problems)


def test_config_scalar_option_when_several():
    t = topo()
    raw = raw_params()
    raw["boundaries"]["BOUNDARY:ACID FEED"]["scalars"]["temperature"] = 20.0
    p, perr = process.load_params(raw, t)
    assert perr == []
    cfg, problems = pid_process.config(t, p, NAMES, flows(t))
    assert cfg is None and any("scalar" in x for x in problems)
    cfg, problems = pid_process.config(t, p, NAMES, flows(t), {"scalar": "base_eq_m3"})
    assert problems == [] and cfg["scalar"] == "base_eq_m3"
    cfg, problems = pid_process.config(t, p, NAMES, flows(t), {"scalar": "nope"})
    assert cfg is None and any("nope" in x for x in problems)


def test_zones_and_dissolution_options():
    cfg, problems = build(options={"zones": {"R-201": 3}, "dissolution_tau_s": {"P-202": 45.0}})
    assert problems == []
    lime, reactor = cfg["tanks"]
    assert lime["zones"] == 1 and reactor["zones"] == 3
    assert cfg["analysers"][0]["zone"] == 3  # the analyser reads the last zone: the out-concentration
    by_flow = {i["flow"]["visual"]: i for i in reactor["inflows"]}
    assert by_flow["DosePump"]["lag_tau_s"] == 45.0 and by_flow["FeedMeter"]["lag_tau_s"] == 0.0
    # the lag is keyed by any node on the dosed stream, the stream's origin included
    cfg, problems = build(options={"dissolution_tau_s": {"TK-202": 30.0}})
    assert problems == []
    by_flow = {i["flow"]["visual"]: i for i in cfg["tanks"][1]["inflows"]}
    assert by_flow["DosePump"]["lag_tau_s"] == 30.0 and by_flow["FeedMeter"]["lag_tau_s"] == 0.0
    for bad in ({"zones": {"R-201": 0}}, {"zones": {"R-201": 2.5}}, {"zones": {"P-201": 2}},
                {"dissolution_tau_s": {"P-202": -5}}, {"dissolution_tau_s": {"NOPE": 5}}):
        cfg, problems = build(options=bad)
        assert cfg is None and problems, bad


MIRROR = {"visual": "Reactor", "from": "CurrentLevel", "to": "LevelPct", "scale": 100.0, "offset": 0.0}


def test_mirrors_passed_through_after_check():
    cfg, problems = build(options={"mirrors": [MIRROR, {"visual": "DosePump", "from": "SpeedFrac", "to": "SpeedPct",
                                                        "scale": 0.5}]})
    assert problems == []
    assert cfg["mirrors"] == [MIRROR, {"visual": "DosePump", "from": "SpeedFrac", "to": "SpeedPct", "scale": 0.5,
                                       "offset": 0.0}]
    for bad in ({"from": "a", "to": "b", "scale": 1.0}, {"visual": "v", "to": "b", "scale": 1.0},
                {"visual": "v", "from": "a", "scale": 1.0}, {"visual": "v", "from": "a", "to": "b"},
                {"visual": "v", "from": "a", "to": "b", "scale": float("inf")},
                {"visual": "v", "from": "a", "to": "b", "scale": "2"},
                {"visual": "v", "from": "a", "to": "b", "scale": 1.0, "offset": float("nan")}):
        cfg, problems = build(options={"mirrors": [bad]})
        assert cfg is None and any("mirrors[0]" in x for x in problems), bad
    cfg, problems = build(options={"mirrors": "nope"})
    assert cfg is None and any("mirrors" in x for x in problems)
    cfg, problems = build(options={"mirrors": [MIRROR, dict(MIRROR, scale=2.0)]})
    assert cfg is None and any("twice" in x or "duplicate" in x for x in problems)


def test_dt_must_be_binary_fraction():
    for ok in (0.25, 0.5, 1.0, 0.125, 1 / 32, 2.0):
        cfg, problems = build(options={"dt_s": ok})
        assert problems == [] and cfg["dt_s"] == ok, ok
    for bad in (0.1, 0.3, 0.0, -0.25, 1 / 64, 128.0, float("nan"), "0.25", True, None):
        cfg, problems = build(options={"dt_s": bad})
        assert cfg is None and any("dt_s" in x for x in problems), bad
    assert build()[0]["dt_s"] == 0.25


def test_check_config_collects_problems():
    cfg, _ = build()
    assert pid_process.check_config(cfg) == []
    bad = copy.deepcopy(cfg)
    bad["schema"] = "other"
    bad["dt_s"] = 0.3
    bad["tanks"][1]["inflows"][0]["conc"] = {"tank": "Nowhere"}
    bad["analysers"][0]["tank"] = "Missing"
    bad["analysers"].append(dict(bad["analysers"][0], visual="AE2", tank="Reactor", zone=9))
    problems = pid_process.check_config(bad)
    text = "\n".join(problems)
    for needle in ("schema", "dt_s", "Nowhere", "Missing", "zone"):
        assert needle in text, (needle, problems)
    assert pid_process.check_config("nope") and pid_process.check_config({})
    # an upstream tank must come before the tank it feeds (the step reads its out-concentration after it is set up)
    swapped = copy.deepcopy(cfg)
    swapped["tanks"].reverse()
    assert any("before" in x for x in pid_process.check_config(swapped))


# ---------------------------------------------------------------- reference step


def drive(cfg: Dict[str, Any], steps: List[Dict[str, Dict[str, float]]], state=None):
    st = state
    out = []
    for readings in steps:
        st = pid_process.reference_step(cfg, st, readings, cfg["dt_s"])
        out.append(st)
    return out


def test_reference_step_single_zone_matches_process_tank():
    dt = 0.25
    c1, c2 = 4000.0, -30.0
    cfg = mini_config([
        tank_cfg("T1", [inflow("F1", c1), inflow("F2", c2)]),
        tank_cfg("T2", [inflow("G1", {"tank": "T1"})]),
    ], dt_s=dt)
    t1 = process.Tank("T1", area_m2=6.0, height_m=5.0, volume_m3=12.0)
    t2 = process.Tank("T2", area_m2=3.0, height_m=5.0, volume_m3=4.0)
    q1_0, q2_0 = 0.001, 0.02
    t1.scalars["x"] = (q1_0 * c1 + q2_0 * c2) / (q1_0 + q2_0)  # the start state: the flow-weighted inflow mix
    t2.scalars["x"] = t1.scalars["x"]
    st = None
    for k in range(400):
        # steady for the first steps (the script's first reading is also the "previous" volume), then fill, drain, stall
        q1 = q1_0 if k < 150 else 0.0 if k < 200 else 0.002
        q2 = q2_0 if k < 300 else 0.0
        q_out1 = q1 + q2 if k < 5 else 0.5 * (q1 + q2) if k < 150 else 1.4 * (q1 + q2)
        g1 = q_out1  # T2 is fed by what leaves T1
        q_out2 = g1 if k < 5 else 0.7 * g1
        c_old = t1.scalars["x"]
        t1.step(dt, q1 + q2, q_out1, {"x": q1 * c1 + q2 * c2})
        t2.step(dt, g1, q_out2, {"x": g1 * c_old})  # T2 sees T1's concentration at the start of the step
        readings = {"F1": {"Flow": q1}, "F2": {"Flow": q2}, "G1": {"Flow": g1},
                    "T1": {"CurrentVolume": t1.volume_m3}, "T2": {"CurrentVolume": t2.volume_m3}}
        st = pid_process.reference_step(cfg, st, readings, dt)
        assert st["tanks"]["T1"]["c"][0] == pytest.approx(t1.scalars["x"], rel=1e-12, abs=1e-12), k
        assert st["tanks"]["T2"]["c"][0] == pytest.approx(t2.scalars["x"], rel=1e-12, abs=1e-12), k
    assert st["steps"] == 400


def test_reference_zones_in_series_match_process_tanks():
    dt, zones, vol, q, c_in = 0.25, 3, 9.0, 0.01, 100.0
    chain = [process.Tank(f"Z{j}", 1.0, vol, volume_m3=vol / zones, scalars={"x": c_in}) for j in range(zones)]
    cfg2 = mini_config([tank_cfg("T", [inflow("F", 0.0)], zones=zones)], dt_s=dt)
    # start from a mixed tank at c_in and flush with c = 0: each zone is a well mixed tank fed by the one before
    st = {"steps": 0, "tanks": {"T": {"c": [c_in] * zones, "v_prev": vol, "lag": [None]}}, "analysers": {},
          "outputs": {}}
    for k in range(120):
        olds = [z.scalars["x"] for z in chain]
        chain[0].step(dt, q, q, {"x": q * 0.0})
        for j in range(1, zones):
            chain[j].step(dt, q, q, {"x": q * olds[j - 1]})
        st = pid_process.reference_step(cfg2, st, {"F": {"Flow": q}, "T": {"CurrentVolume": vol}}, dt)
        for j in range(zones):
            assert st["tanks"]["T"]["c"][j] == pytest.approx(chain[j].scalars["x"], rel=1e-12, abs=1e-12), (k, j)
    cs = st["tanks"]["T"]["c"]
    assert cs[0] < cs[1] < cs[2] < c_in  # the flush reaches the first zone first


def test_reference_dissolution_lag_matches_process_lag():
    dt, tau = 0.25, 20.0
    cfg = mini_config([tank_cfg("T", [inflow("F", 0.0, lag=tau), inflow("G", 50.0)])], dt_s=dt)
    lag = process.Lag(tau_s=tau, dt_s=dt)
    tank = process.Tank("T", 1.0, 10.0, volume_m3=5.0)
    st = None
    seen = []
    for k in range(80):
        conc = 0.0 if k < 20 else 1000.0  # the dosed stream's concentration steps up at k = 20: the lag follows
        cfg_k = copy.deepcopy(cfg)
        cfg_k["tanks"][0]["inflows"][0]["conc"] = conc
        y = lag.step(conc, dt)
        if k == 0:
            tank.scalars["x"] = (0.002 * y + 0.001 * 50.0) / 0.003
        tank.step(dt, 0.003, 0.003, {"x": 0.002 * y + 0.001 * 50.0})
        st = pid_process.reference_step(cfg_k, st, {"F": {"Flow": 0.002}, "G": {"Flow": 0.001},
                                                    "T": {"CurrentVolume": 5.0}}, dt)
        assert st["tanks"]["T"]["lag"][0] == pytest.approx(y, rel=1e-12, abs=1e-12), k
        assert st["tanks"]["T"]["c"][0] == pytest.approx(tank.scalars["x"], rel=1e-12, abs=1e-12), k
        seen.append(y)
    assert seen[19] == 0.0 and 0.0 < seen[21] < seen[60] < 1000.0  # a real lag, not a pass-through


AE = {"visual": "AE", "property": "PV", "tank": "T", "zone": 1, "tau_s": 6.0, "dead_s": 1.0,
      "curve": [[-10.0, 2.0], [-1.0, 3.0], [0.0, 7.0], [1.0, 11.0], [10.0, 12.0]], "eng_lo": 0.0, "eng_hi": 14.0}


def analyser_run(ae: Dict[str, Any], cs: List[float], dt: float = 0.25):
    """Drive a one-zone tank whose concentration follows ``cs`` (a tiny volume against a big inflow tracks the inflow)."""
    cfg = mini_config([tank_cfg("T", [inflow("F", cs[0])])], [ae], dt_s=dt)
    st, pv, xs = None, [], []
    for c in cs:
        cfg["tanks"][0]["inflows"][0]["conc"] = c
        st = pid_process.reference_step(cfg, st, {"F": {"Flow": 1.0}, "T": {"CurrentVolume": 1e-6}}, dt)
        pv.append(st["outputs"]["AE"]["PV"])
        xs.append(st["tanks"]["T"]["c"][0])
    return pv, xs


def test_reference_analyser_matches_process_lag():
    dt = 0.25
    cs = [-5.0] * 8 + [0.5] * 20 + [-0.5] * 20 + [3.0] * 30
    for tau, dead in ((6.0, 1.0), (6.0, 0.0), (0.0, 1.0), (0.0, 0.0), (30.0, 4.0)):
        ae = dict(AE, tau_s=tau, dead_s=dead)
        pv, xs = analyser_run(ae, cs, dt)
        lag = process.Lag(tau_s=tau, dead_s=dead, curve=ae["curve"], dt_s=dt)
        want = [process.clamp(lag.step(x, dt), 0.0, 14.0) for x in xs]
        assert pv == pytest.approx(want, rel=1e-12, abs=1e-12), (tau, dead)
    assert max(pv) <= 14.0 and min(pv) >= 0.0


def test_reference_analyser_clamps_to_engineering_range():
    ae = dict(AE, tau_s=0.0, dead_s=0.0, eng_lo=4.0, eng_hi=10.0)
    pv, _xs = analyser_run(ae, [-10.0, 0.0, 10.0])
    assert pv == [4.0, 7.0, 10.0]


def test_reference_curve_before_delay():
    """The curve is applied to the concentration, then the result is delayed and lagged."""
    dt = 0.25
    ae = dict(AE, tau_s=0.0, dead_s=1.0)  # four samples of delay
    n = 4
    cs = [-5.0] * 6 + [0.5] * 6 + [-0.5] * 6
    pv, xs = analyser_run(ae, cs, dt)
    curved = [process.interp_curve(ae["curve"], x) for x in xs]
    assert pv[:n] == [curved[0]] * n  # the line starts full of the first sample
    for k in range(n, len(cs)):
        assert pv[k] == pytest.approx(curved[k - n], abs=1e-12), k
    # with a first-order lag the order matters: the lag acts on the curved value (not on the concentration)
    lagged = dict(AE, tau_s=6.0, dead_s=0.0)
    pv2, xs2 = analyser_run(lagged, cs, dt)
    y, want = process.interp_curve(lagged["curve"], xs2[0]), []
    for x in xs2:
        y += (process.interp_curve(lagged["curve"], x) - y) * (1.0 - math.exp(-dt / 6.0))
        want.append(y)
    assert pv2 == pytest.approx(want, abs=1e-12)


def test_reference_zone_selects_the_zone_that_is_measured():
    dt = 0.25
    cfg = mini_config([tank_cfg("T", [inflow("F", 10.0)], zones=2)],
                      [dict(AE, tau_s=0.0, dead_s=0.0, zone=1), dict(AE, visual="AE2", tau_s=0.0, dead_s=0.0, zone=2)],
                      dt_s=dt)
    st = {"steps": 0, "tanks": {"T": {"c": [0.0, 0.0], "v_prev": 4.0, "lag": [None]}}, "analysers": {}, "outputs": {}}
    for _ in range(20):
        st = pid_process.reference_step(cfg, st, {"F": {"Flow": 0.01}, "T": {"CurrentVolume": 4.0}}, dt)
    c = st["tanks"]["T"]["c"]
    assert c[0] > c[1] > 0.0
    assert st["outputs"]["AE"]["PV"] == pytest.approx(process.interp_curve(AE["curve"], c[0]))
    assert st["outputs"]["AE2"]["PV"] == pytest.approx(process.interp_curve(AE["curve"], c[1]))


def test_reference_mirror_scale_offset():
    mirrors = [{"visual": "Reactor", "from": "CurrentLevel", "to": "LevelPct", "scale": 100.0, "offset": 0.0},
               {"visual": "Reactor", "from": "Temp", "to": "TempF", "scale": 1.8, "offset": 32.0},
               {"visual": "Pump", "from": "Speed", "to": "SpeedPct", "scale": -2.0, "offset": 5.0}]
    cfg = mini_config([tank_cfg("T", [inflow("F", 1.0)])], mirrors=mirrors)
    readings = {"F": {"Flow": 0.01}, "T": {"CurrentVolume": 2.0},
                "Reactor": {"CurrentLevel": 0.375, "Temp": 20.0}, "Pump": {"Speed": 0.5}}
    st = pid_process.reference_step(cfg, None, readings, 0.25)
    assert st["outputs"]["Reactor"]["LevelPct"] == pytest.approx(37.5)
    assert st["outputs"]["Reactor"]["TempF"] == pytest.approx(68.0)
    assert st["outputs"]["Pump"]["SpeedPct"] == pytest.approx(4.0)  # 0.5 * -2 + 5
    assert "PV" not in st["outputs"].get("Reactor", {})


def test_reference_is_deterministic():
    cfg, problems = build(options={"zones": {"R-201": 2}, "dissolution_tau_s": {"P-202": 12.0},
                                   "mirrors": [MIRROR]})
    assert problems == []
    steps = []
    for k in range(60):
        steps.append({"LimeSource": {"Flow": 0.0005}, "FeedMeter": {"Flow": 0.003 + 0.0001 * (k % 7)},
                      "DosePump": {"CurrentFlow": 0.00001 * (k % 5)},
                      "LimeTank": {"CurrentVolume": 8.0}, "Reactor": {"CurrentVolume": 18.0 + 0.01 * k, "CurrentLevel": 1.5}})
    cfg_before, steps_before = copy.deepcopy(cfg), copy.deepcopy(steps)
    a = drive(cfg, steps)
    b = drive(cfg, steps)
    assert a == b
    assert cfg == cfg_before and steps == steps_before  # inputs untouched
    # the state is plain JSON and an earlier state is never mutated by a later step
    json.dumps(a[-1])
    snap = copy.deepcopy(a[10])
    pid_process.reference_step(cfg, a[10], steps[10], cfg["dt_s"])
    assert a[10] == snap
    # resuming from a JSON round trip of the state gives the same next state
    resumed = pid_process.reference_step(cfg, json.loads(json.dumps(a[30])), steps[31], cfg["dt_s"])
    assert resumed == a[31]


def test_reference_no_inflow_keeps_concentration_and_empty_tank_takes_inflow():
    cfg = mini_config([tank_cfg("T", [inflow("F", 7.0)])])
    st = {"steps": 0, "tanks": {"T": {"c": [3.0], "v_prev": 5.0, "lag": [None]}}, "analysers": {}, "outputs": {}}
    st = pid_process.reference_step(cfg, st, {"F": {"Flow": 0.0}, "T": {"CurrentVolume": 5.0}}, 0.25)
    assert st["tanks"]["T"]["c"] == [3.0]
    st = pid_process.reference_step(cfg, st, {"F": {"Flow": 0.01}, "T": {"CurrentVolume": 0.0}}, 0.25)
    assert st["tanks"]["T"]["c"] == pytest.approx([7.0], rel=1e-12)  # no volume: the tank takes the inflow concentration as the Tank does


def test_reference_negative_flow_reads_as_no_flow():
    cfg = mini_config([tank_cfg("T", [inflow("F", 7.0)])])
    st = {"steps": 0, "tanks": {"T": {"c": [3.0], "v_prev": 5.0, "lag": [None]}}, "analysers": {}, "outputs": {}}
    st = pid_process.reference_step(cfg, st, {"F": {"Flow": -0.01}, "T": {"CurrentVolume": 5.0}}, 0.25)
    assert st["tanks"]["T"]["c"] == [3.0]


def test_reference_flow_scale_converts_to_si():
    cfg = mini_config([tank_cfg("T", [inflow("F", 10.0, scale=1.0 / 3600.0)])])
    cfg2 = mini_config([tank_cfg("T", [inflow("F", 10.0)])])
    start = {"steps": 0, "tanks": {"T": {"c": [0.0], "v_prev": 5.0, "lag": [None]}}, "analysers": {}, "outputs": {}}
    a = pid_process.reference_step(cfg, copy.deepcopy(start), {"F": {"Flow": 36.0}, "T": {"CurrentVolume": 5.0}}, 0.25)
    b = pid_process.reference_step(cfg2, copy.deepcopy(start), {"F": {"Flow": 0.01}, "T": {"CurrentVolume": 5.0}}, 0.25)
    assert a["tanks"]["T"]["c"] == pytest.approx(b["tanks"]["T"]["c"], rel=1e-12)


def test_reference_missing_reading_is_an_error():
    cfg = mini_config([tank_cfg("T", [inflow("F", 1.0)])])
    with pytest.raises(ValueError, match="CurrentVolume"):
        pid_process.reference_step(cfg, None, {"F": {"Flow": 0.01}}, 0.25)
    with pytest.raises(ValueError, match="F.Flow"):
        pid_process.reference_step(cfg, None, {"T": {"CurrentVolume": 1.0}}, 0.25)


# ---------------------------------------------------------------- installer


class FakeApp:
    """Duck-typed upstream with ``get_scripts``, ``create_c_sharp_project``, ``modify_source_within_project`` and a
    ``Config`` custom property that exists once the project has compiled (the script creates it)."""

    def __init__(self, scripts: str = "E3dBridge (Project)", compile_error: Optional[str] = None,
                 busy_hosts: Tuple[str, ...] = (), sticky: bool = False) -> None:
        self.scripts = scripts
        self.compile_error = compile_error
        self.busy_hosts = busy_hosts
        self.sticky = sticky
        self.config_text: Optional[str] = None
        self.compiled = False
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    def tools(self) -> List[str]:
        return [c[0] for c in self.calls]

    def call(self, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> UpstreamResult:
        self.calls.append((tool, args))
        if tool == "get_scripts":
            return UpstreamResult(ok=True, value=self.scripts)
        if tool == "create_c_sharp_project":
            host = args["options"]["Visual"]["Name"]
            if host in self.busy_hosts:
                return UpstreamResult(ok=False, error_message="Visual already has a script")
            self.scripts += f", {args['options']['Name']} (CSharp)"
            return UpstreamResult(ok=True, value={"Name": args["options"]["Name"]})
        if tool == "modify_source_within_project":
            if self.compile_error:
                text = f"PidProcess.cs(12,5): error CS1002: {self.compile_error}"
                return UpstreamResult(ok=False, error_message=text, raw_text=text)
            self.compiled = True
            return UpstreamResult(ok=True, value="Info: New assembly created for 'PidProcess' in cache.")
        if tool == "e3db_set_many":
            out = []
            for w in args["writes"]:
                results = []
                for p, text in w["properties"].items():
                    if not self.compiled:
                        return UpstreamResult(ok=False, error_message=f"unknown_property: no property '{p}' on {w['visual']}. Nothing was written.")
                    before = self.config_text
                    if not self.sticky:
                        self.config_text = text
                    results.append({"property": p, "before": before, "after": self.config_text, "written": True,
                                    "verified": self.config_text == text, "error": None})
                out.append({"visual": w["visual"], "results": results})
            return UpstreamResult(ok=True, value=json.dumps(out))
        if tool == "e3db_get_many":
            return UpstreamResult(ok=True, value=json.dumps([
                {"visual": r["visual"], "values": {p: self.config_text for p in r["properties"]}, "error": None}
                for r in args["reads"]]))
        return UpstreamResult(ok=False, error_message=f"unknown tool {tool}")


def good_config() -> Dict[str, Any]:
    cfg, problems = build()
    assert problems == []
    return cfg


def test_install_creates_project_once_and_writes_config():
    up = FakeApp()
    cfg = good_config()
    out = pid_process.install(up, "process_host", cfg)
    assert up.tools() == ["get_scripts", "create_c_sharp_project", "modify_source_within_project", "e3db_set_many",
                          "e3db_get_many"]
    assert up.calls[1][1] == {"options": {"Visual": {"Name": "process_host"}, "Name": "PidProcess", "CSharpType": 0}}
    script = up.calls[2][1]["script"]
    assert script["Name"] == "PidProcess" and script["Type"] == 0
    assert script["Sources"] == [{"Name": "PidProcess.cs", "Source": SCRIPT.read_text(encoding="utf-8")}]
    writes = up.calls[3][1]["writes"]
    assert len(writes) == 1 and writes[0]["visual"] == "process_host" and list(writes[0]["properties"]) == ["Config"]
    assert json.loads(writes[0]["properties"]["Config"]) == cfg
    assert up.calls[4][1] == {"reads": [{"visual": "process_host", "properties": ["Config"]}]}
    assert out["status"] == "ok" and out["host"] == "process_host" and out["created"] is True
    assert out["compiled"] is True and out["verified"] is True
    assert out["config_bytes"] == len(writes[0]["properties"]["Config"].encode("utf-8"))
    # a second install finds the project and does not create it again; the new Config replaces the old
    cfg2 = copy.deepcopy(cfg)
    cfg2["dt_s"] = 0.5
    again = pid_process.install(up, "process_host", cfg2)
    assert up.tools().count("create_c_sharp_project") == 1
    assert again["created"] is False and again["status"] == "ok" and json.loads(up.config_text)["dt_s"] == 0.5


def test_install_project_listed_under_any_script_type_is_not_created_again():
    for listing in ("E3dBridge (Project), PidProcess (Project)", "PidProcess (CSharp)"):
        up = FakeApp(scripts=listing)
        out = pid_process.install(up, "process_host", good_config())
        assert "create_c_sharp_project" not in up.tools() and out["created"] is False and out["status"] == "ok"


def test_install_empty_scripts_listing_creates_the_project():
    class Empty(FakeApp):
        def call(self, tool, args, timeout_s=None):
            if tool == "get_scripts":
                self.calls.append((tool, args))
                return UpstreamResult(ok=False, error_message="empty upstream result")
            return super().call(tool, args, timeout_s)
    up = Empty()
    out = pid_process.install(up, "process_host", good_config())
    assert out["created"] is True and out["status"] == "ok"


def test_install_compile_error_writes_nothing_else():
    up = FakeApp(compile_error="; expected")
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "bridge_compile_failed"
    assert "error CS1002" in ei.value.message
    assert ei.value.state["errors"] and "CS1002" in ei.value.state["errors"][0]
    assert "e3db_set_many" not in up.tools() and "e3db_get_many" not in up.tools()
    assert up.config_text is None


def test_install_refuses_a_bad_config_before_any_call():
    up = FakeApp()
    bad = good_config()
    bad["schema"] = "nope"
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", bad)
    assert ei.value.code == "invalid_value" and "Nothing was written" in ei.value.message
    assert up.calls == []
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "", good_config())
    assert ei.value.code == "invalid_value" and up.calls == []


def test_install_host_with_a_script_is_reported():
    up = FakeApp(busy_hosts=("process_host",))
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "invalid_value" and "already has a script" in ei.value.message
    assert up.tools() == ["get_scripts", "create_c_sharp_project"]


def test_install_unverified_when_the_read_back_differs():
    up = FakeApp(sticky=True)
    out = pid_process.install(up, "process_host", good_config())
    assert out["status"] == "unverified" and out["verified"] is False and out["compiled"] is True


def test_install_get_scripts_failure_stops_before_any_write():
    class Down(FakeApp):
        def call(self, tool, args, timeout_s=None):
            self.calls.append((tool, args))
            return UpstreamResult(ok=False, error_message="Emulate3D is busy")
    up = Down()
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "app_not_responding" and up.tools() == ["get_scripts"]


# ---------------------------------------------------------------- the script


def script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def code_only(text: str) -> str:
    """The source without comments and string literals (so a word in a comment is not mistaken for code)."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', text)


def test_script_has_no_dynamic_and_uses_wait_for_seconds():
    text = script_text()
    code = code_only(text)
    assert not re.search(r"\bdynamic\b", code)
    assert "Microsoft.CSharp" not in text and "ExpandoObject" not in code
    assert "Wait.ForSeconds(" in code
    assert "System.Text.Json" in text and "JsonDocument" in code
    assert re.search(r"namespace\s+Demo3D\.Components\b", code)
    assert re.search(r"class\s+PidProcess\b", code)
    assert "Newtonsoft" not in text
    assert "Thread.Sleep" not in code and "Task.Delay" not in code  # model time only


def test_script_property_names_match_config_schema():
    text = script_text()
    code = code_only(text)
    # the custom properties the script creates are the ones the service writes and reads
    assert pid_process.CONFIG_PROPERTY == "Config" and pid_process.STATUS_PROPERTY == "Status"
    assert pid_process.PV_PROPERTY == "PV" and pid_process.VOLUME_PROPERTY == "CurrentVolume"
    assert re.search(r"SimplePropertyValue<string>\s+Config\b", code)
    assert re.search(r"SimplePropertyValue<string>\s+Status\b", code)
    assert re.search(r"AddCustomProperty\(\s*PvProperty", code) and 'const string PvProperty = "PV"' in text
    assert f'const string VolumeProperty = "{pid_process.VOLUME_PROPERTY}"' in text
    assert f'"{pid_process.SCHEMA}"' in text
    # every key of the config schema is read by the script
    cfg = good_config()
    cfg["mirrors"] = [MIRROR]
    keys = set(cfg) | set(cfg["tanks"][0]) | set(cfg["tanks"][0]["inflows"][0]) | set(cfg["tanks"][0]["inflows"][0]["flow"]) \
        | set(cfg["analysers"][0]) | set(MIRROR)
    keys -= {"property"}  # analyser "property" is the fixed PV name, read for the check only
    for key in sorted(keys | {"property"}):
        assert f'"{key}"' in text, key
    # the zones, inflow lags and the delay line use the same arithmetic as the reference step
    assert "Math.Exp(" in code and "MidpointRounding.ToEven" in code


def test_script_uses_type_descriptor_and_sets_status():
    code = code_only(script_text())
    assert "TypeDescriptor.GetProperties" in code
    assert re.search(r"Status\.Value\s*=", code)
    assert "OnReset" in code and "OnInitialize" in code
    assert "[Auto]" in code


def test_script_is_bundled_for_the_installer():
    assert SCRIPT.is_file()
    src = bridge.load_bridge_sources(("PidProcess.cs",))
    assert src == [{"Name": "PidProcess.cs", "Source": script_text()}]
    pyproject = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert "PidProcess.cs" in pyproject
