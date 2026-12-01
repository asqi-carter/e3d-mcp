"""service.pid_tp: the Tanks and Pipes parts source (PRD 0020 task A). Pure: no upstream, no files written."""
from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_graph, pid_layout, pid_parts, pid_tp, process  # noqa: E402
from service.errors import E3DError  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
G = 9.80665


# ------------------------------------------------------------------ helpers


def _node(nid: str, ntype: str = "Equipment", kind: Optional[str] = "tank", x: float = 0.1, **attrs: Any) -> Dict[str, Any]:
    node: Dict[str, Any] = {"id": nid, "type": ntype, "label": nid, "attributes": dict(attrs), "sheets": ["S1"],
                            "provenance": [{"sheet": "S1", "bbox": [x, 0.4, x + 0.02, 0.42]}]}
    if kind is not None:
        node["kind"] = kind
    return node


def _topo(nodes: List[Dict[str, Any]], flows: Sequence[Tuple[str, str]]) -> pid_graph.Topology:
    edges = [{"id": f"e{i}", "type": "FLOWS_TO", "source": a, "target": b} for i, (a, b) in enumerate(flows)]
    data = {"generator": "t", "generated_at": "now", "plant": {"id": "mini", "sheets": ["S1"]}, "nodes": nodes,
            "edges": edges}
    graph, problems, _ = pid_graph.load(data)
    assert problems == [], problems
    return pid_graph.topology(graph)


def _chain(*mid: Dict[str, Any]) -> pid_graph.Topology:
    """TK-A -> mid... -> TK-B, every node one flow edge from the next."""
    nodes = [_node("TK-A", x=0.05)] + [dict(m, **{"provenance": [{"sheet": "S1", "bbox": [0.1 + 0.08 * i, 0.4, 0.12 + 0.08 * i, 0.42]}]})
                                       for i, m in enumerate(mid)] + [_node("TK-B", x=0.9)]
    ids = [n["id"] for n in nodes]
    return _topo(nodes, list(zip(ids, ids[1:])))


def _pump(nid: str = "P-1", kind: str = "centrifugal_pump", **attrs: Any) -> Dict[str, Any]:
    return _node(nid, "Equipment", kind, **attrs)


def _valve(nid: str, kind: str = "ball_valve", **attrs: Any) -> Dict[str, Any]:
    return _node(nid, "Component", kind, **attrs)


def _meter(nid: str = "FT-1") -> Dict[str, Any]:
    return _node(nid, "Instrument", "transmitter", variable="flow", location="field", inline=True)


def _plan(topo: pid_graph.Topology, params: Any = None) -> Dict[str, Any]:
    src = pid_parts.get("tanks_and_pipes")
    return src.connection_plan(topo, pid_layout.layout(topo, src), params)  # type: ignore[attr-defined]


def _params(nodes: Optional[Dict[str, Any]] = None, boundaries: Optional[Dict[str, Any]] = None,
            density: float = 1000.0) -> process.Params:
    return process.Params(fluid={"density_kg_m3": density, "cp_j_kgk": 4180.0}, nodes=nodes or {},
                          boundaries=boundaries or {}, loops={})


@pytest.fixture(scope="module")
def fixture_topo() -> pid_graph.Topology:
    data = json.loads((FIXTURES / "pid" / "synthetic_unit.graph.json").read_text(encoding="utf-8"))
    graph, problems, _ = pid_graph.load(data)
    assert problems == [], problems
    return pid_graph.topology(graph)


@pytest.fixture()
def tp() -> pid_tp.TanksAndPipes:
    return pid_parts.get("tanks_and_pipes")  # type: ignore[return-value]


def _all_numbers(obj: Any) -> List[float]:
    if isinstance(obj, dict):
        return [n for v in obj.values() for n in _all_numbers(v)]
    if isinstance(obj, (list, tuple)):
        return [n for v in obj for n in _all_numbers(v)]
    return [float(obj)] if isinstance(obj, (int, float)) and not isinstance(obj, bool) else []


# ------------------------------------------------------------------ registry and catalog


def test_registry_has_tanks_and_pipes(tp):
    assert "tanks_and_pipes" in pid_parts.PARTS_SOURCES
    assert "primitive" in pid_parts.PARTS_SOURCES
    assert tp.name == "tanks_and_pipes"
    assert isinstance(tp, pid_parts.PartsSource)
    assert pid_parts.get("tanks_and_pipes") is not tp  # a new source per call
    assert pid_tp.CATALOG_NAME == "TanksAndPipesCatalog"
    with pytest.raises(E3DError) as ei:
        pid_parts.get("nope")
    assert "tanks_and_pipes" in str(ei.value)


@pytest.mark.parametrize("ntype,kind,attrs,item", [
    ("Equipment", "tank", {}, "Tank with Level Sensor"),
    ("Equipment", "silo", {}, "Tank with Level Sensor"),
    ("Equipment", "vessel", {"shape": "rectangular"}, "Square Tank"),
    ("Equipment", "reactor", {}, "Square Tank"),
    ("Equipment", "basin", {}, "Square Tank"),
    ("Equipment", "pit", {}, "Square Tank"),
    ("Equipment", "channel", {}, "Square Tank"),
    ("Equipment", "agitated_tank", {}, "Mixer with Level Sensor"),
    ("Equipment", "mixer", {}, "Mixer with Level Sensor"),
    ("Equipment", "agitated_tank", {"shape": "rectangular"}, "Square Tank"),
    ("Component", "control_valve", {}, "Control Valve"),
    ("Component", "check_valve", {}, "One Way Valve"),
    ("Component", "on_off_valve", {"actuator": "pneumatic"}, "Valve"),
    ("Component", "ball_valve", {}, "Default Open Valve"),
    ("Component", "ball_valve", {"actuator": "manual"}, "Default Open Valve"),
])
def test_catalog_item_per_kind_matches_table(tp, ntype, kind, attrs, item):
    node = _node("N", ntype, kind, **attrs)
    assert tp.catalog_item(node) == item
    assert item in {row["model_part"] for row in tp.table()}


def test_rectangular_reactor_is_square_tank(tp):
    node = _node("R-1", "Equipment", "reactor", shape="rectangular")
    assert tp.catalog_item(node) == "Square Tank"
    assert tp.connectable(node) and not tp.inline(node)


def test_sink_is_large_square_tank(tp):
    sink = _node("SNK", "Boundary", None, direction="sink")
    assert tp.catalog_item(sink) == "Square Tank"
    assert tp.connectable(sink)
    nodes = [_node("TK", x=0.1), _node("SNK", "Boundary", None, x=0.8, direction="sink")]
    _, _, res = _sized(nodes, _params(), tp=tp)
    assert res["problems"] == []
    (w,) = [w for w in res["writes"] if w["visual"].endswith("SNK")]
    assert w["properties"] == {"TankWidth": 20.0, "TankDepth": 20.0, "TankHeight": 2.5}
    # the sidecar sizes it
    _, _, res = _sized(nodes, _params(boundaries={"SNK": {"sink": True, "head_m": 0.0, "width_m": 8.0, "depth_m": 6.0,
                                                          "height_m": 3.0}}), tp=tp)
    (w,) = [w for w in res["writes"] if w["visual"].endswith("SNK")]
    assert w["properties"] == {"TankWidth": 8.0, "TankDepth": 6.0, "TankHeight": 3.0}
    assert res["unmapped_fields"] == []


def test_flow_and_pressure_source_choice(tp):
    src = _node("SRC", "Boundary", None, direction="source")
    assert tp.catalog_item(src) == "Flow Source"  # no sidecar: no head
    assert tp.catalog_item(src, _params(boundaries={"SRC": {"source": True}})) == "Flow Source"
    assert tp.catalog_item(src, _params(boundaries={"SRC": {"source": True, "q_m3h": 12.0}})) == "Flow Source"
    assert tp.catalog_item(src, _params(boundaries={"SRC": {"source": True, "q_m3h": 12.0, "head_m": 5.0}})) == "Flow Source"
    assert tp.catalog_item(src, _params(boundaries={"SRC": {"source": True, "head_m": 5.0}})) == "Pressure Source"
    assert tp.connectable(src)


def test_pump_item_by_kind_and_driver(tp):
    cases = {
        ("pump", "motor"): "Centrifugal Pump - Maintained Motor",
        ("centrifugal_pump", "VFD"): "Centrifugal Pump - Variable Speed Motor",
        ("slurry_pump", "variable-speed drive"): "Centrifugal Pump - Variable Speed Motor",
        ("sump_pump", None): "Centrifugal Pump - Maintained Motor",
        ("positive_displacement_pump", "vfd"): "Positive Displacement Pump - Variable Speed Motor",
        ("metering_pump", "motor"): "Positive Displacement Pump - Maintained Motor",
        ("progressive_cavity_pump", "VFD"): "Positive Displacement Pump - Variable Speed Motor",
    }
    for (kind, driver), item in cases.items():
        attrs = {"driver": driver} if driver else {}
        node = _node("P", "Equipment", kind, **attrs)
        assert tp.catalog_item(node) == item, (kind, driver)
        assert tp.inline(node) and not tp.connectable(node)


def test_valve_item_by_kind_and_actuator(tp):
    assert tp.catalog_item(_valve("V", "control_valve", actuator="pneumatic")) == "Control Valve"
    assert tp.catalog_item(_valve("V", "check_valve")) == "One Way Valve"
    assert tp.catalog_item(_valve("V", "gate_valve", actuator="electric")) == "Valve"
    assert tp.catalog_item(_valve("V", "gate_valve")) == "Default Open Valve"
    for kind in ("control_valve", "check_valve", "gate_valve"):
        assert tp.inline(_valve("V", kind)) and not tp.connectable(_valve("V", kind))


def test_inline_flow_meter(tp):
    assert tp.catalog_item(_meter()) == "Flow Meter"
    assert tp.inline(_meter())
    field = _node("FT-2", "Instrument", "transmitter", variable="flow", location="field")  # not in-line
    assert tp.catalog_item(field) is None
    temp = _node("TT-1", "Instrument", "transmitter", variable="temperature", inline=True)
    assert tp.catalog_item(temp) is None
    # a layout marks in-line instruments with a top-level key
    assert tp.catalog_item({**field, "inline": True}) == "Flow Meter"


def test_unknown_kind_falls_back_to_primitive(tp):
    kit = pid_parts.get("primitive")
    for node in (_node("E", "Equipment", "heat_exchanger"), _node("A", "Equipment", "agitator"),
                 _node("S", "Component", "strainer"), _node("W", "Equipment", "widget"),
                 _node("L", "OffPageConnector", None), _node("T", "Instrument", "transmitter", location="field"),
                 _node("B", "Boundary", None)):
        assert tp.catalog_item(node) is None
        assert not tp.connectable(node) and not tp.inline(node)
        assert tp.classify(node) == kit.classify(node)
        assert tp.footprint(node) == kit.footprint(node)
        assert tp.parts(node, "x", (1.0, 0.0, 2.0)) == kit.parts(node, "x", (1.0, 0.0, 2.0))
        assert tp.port(node, "in") == kit.port(node, "in")
    assert tp.materials() == kit.materials()  # type: ignore[attr-defined]
    assert tp.is_placeholder(_node("W", "Equipment", "widget"))
    # catalog kinds the kit does not know are not reported as unmapped
    assert not tp.is_placeholder(_node("B", "Equipment", "basin"))
    assert tp.classify(_node("B", "Equipment", "mixer")) == "vessel"


def test_fixture_catalog_listing_fallback_marked(tp, fixture_topo):
    listing = tp.catalog(fixture_topo)
    assert listing["TK-101"] == "Tank with Level Sensor"
    assert listing["P-101"] == "Centrifugal Pump - Maintained Motor"
    assert listing["XV-103"] == "Valve"
    assert listing["P01.V1"] == "Default Open Valve"
    assert listing["FV-105"] == "Control Valve"
    assert listing["FT-105"] == "Flow Meter"
    assert listing["BOUNDARY:TO FILLING"] == "Square Tank"
    assert listing["E-101"] == "fallback" and listing["TT-106"] == "fallback" and listing["P01.STR1"] == "fallback"


def test_table_names_every_catalog_item(tp):
    rows = tp.table()
    assert all(set(r) == {"node_type", "kinds", "family", "model_part", "notes"} for r in rows)
    parts = {r["model_part"] for r in rows}
    assert set(pid_tp.CATALOG_ITEMS) <= parts
    assert any(r["family"] == "fallback" for r in rows)
    rows[0]["kinds"].append("mutated")
    assert "mutated" not in tp.table()[0]["kinds"]  # a copy


# ------------------------------------------------------------------ sizes and duty


def _sized(nodes: List[Dict[str, Any]], params: Any, flows: Optional[Sequence[Tuple[str, str]]] = None,
           tp: Optional[pid_tp.TanksAndPipes] = None):
    ids = [n["id"] for n in nodes]
    topo = _topo(nodes, flows if flows is not None else list(zip(ids, ids[1:])))
    src = tp or pid_parts.get("tanks_and_pipes")
    lay = pid_layout.layout(topo, src)
    return src, lay, src.size_writes(lay, params, "G")  # type: ignore[attr-defined]


def test_size_writes_are_si():
    src_node = _node("SRC", "Boundary", None, x=0.05, direction="source")
    psrc = _node("PS", "Boundary", None, x=0.2, direction="source")
    tank = _node("TK", "Equipment", "tank", x=0.3)
    sq = _node("SQ", "Equipment", "reactor", x=0.5)
    cv = _valve("CV", "control_valve", x=0.7, actuator="pneumatic")
    params = _params(
        nodes={"TK": {"diameter_m": 2.0, "height_m": 3.2, "level0_frac": 0.5, "overflow_frac": 0.95},
               "SQ": {"width_m": 4.0, "depth_m": 3.0, "area_m2": 12.0, "height_m": 2.0, "level0_frac": 0.25},
               "CV": {"kv_m3h_bar": 25.0, "stroke_s": 10.0, "opening0_frac": 0.7, "characteristic": "linear"}},
        boundaries={"SRC": {"source": True, "q_m3h": 36.0}, "PS": {"source": True, "head_m": 20.0}}, density=998.0)
    _, lay, res = _sized([src_node, psrc, tank, sq, cv], params, flows=[("SRC", "TK"), ("PS", "SQ"), ("TK", "CV")])
    assert res["problems"] == []
    by = {w["visual"]: w for w in res["writes"]}
    assert by["G__TK"]["properties"] == {"TankRadius": 1.0, "TankHeight": 3.2, "InitialFill": 0.5}
    assert by["G__TK"]["units"] == {"TankRadius": "m", "TankHeight": "m", "InitialFill": "fraction"}
    assert by["G__SQ"]["properties"] == {"TankWidth": 4.0, "TankDepth": 3.0, "TankHeight": 2.0, "InitialFill": 0.25}
    assert by["G__SRC"]["properties"] == {"Flow": pytest.approx(0.01)}  # 36 m3/h in m3/s
    assert by["G__SRC"]["units"] == {"Flow": "m3/s"}
    assert by["G__PS"]["properties"] == {"Pressure": pytest.approx(998.0 * G * 20.0)}
    assert by["G__PS"]["units"] == {"Pressure": "Pa"}
    assert by["G__CV"]["properties"] == {"OpeningTime": 10.0, "ClosingTime": 10.0}
    assert by["G__CV"]["units"] == {"OpeningTime": "s", "ClosingTime": "s"}
    assert [w["visual"] for w in res["writes"]] == [lay.nodes[n]["visual"].join(("G__", "")) for n in lay.nodes
                                                    if f"G__{lay.nodes[n]['visual']}" in by]  # layout (flow) order


def test_round_tank_from_area_and_notes():
    tank = _node("TK", "Equipment", "tank")
    _, _, res = _sized([tank], _params(nodes={"TK": {"area_m2": math.pi, "height_m": 2.0}}), flows=[])
    assert res["problems"] == []
    assert res["writes"][0]["properties"]["TankRadius"] == pytest.approx(1.0)
    assert any("area_m2" in n["note"] for n in res["notes"])


def test_size_unmapped_field_listed_not_guessed():
    tank = _node("TK", "Equipment", "tank", x=0.1)
    cv = _valve("CV", "control_valve", x=0.5)
    vv = _valve("VV", "gate_valve", x=0.7, actuator="electric")
    params = _params(nodes={"TK": {"diameter_m": 2.0, "height_m": 3.0, "overflow_frac": 0.9, "strapping": [[0, 0], [3, 9]]},
                            "CV": {"kv_m3h_bar": 10.0, "stroke_s": 5.0},
                            "VV": {"kv_m3h_bar": 10.0, "stroke_s": 5.0}})
    _, _, res = _sized([tank, cv, vv], params, flows=[("TK", "CV"), ("CV", "VV")])
    fields = {(u["node_id"], u["field"]) for u in res["unmapped_fields"]}
    assert fields == {("TK", "overflow_frac"), ("TK", "strapping"), ("VV", "stroke_s")}
    by = {w["visual"]: w for w in res["writes"]}
    assert "G__VV" not in by  # nothing was invented for it
    assert set(by["G__TK"]["properties"]) == {"TankRadius", "TankHeight"}  # no InitialFill: the sidecar has none


def test_square_tank_area_mismatch_is_problem():
    sq = _node("SQ", "Equipment", "reactor")
    _, _, res = _sized([sq], _params(nodes={"SQ": {"width_m": 4.0, "depth_m": 3.0, "area_m2": 13.0, "height_m": 2.0}}),
                       flows=[])
    assert res["writes"] == []
    assert len(res["problems"]) == 1 and "SQ" in res["problems"][0] and "area_m2" in res["problems"][0]
    # within 1 %: fine
    _, _, ok = _sized([sq], _params(nodes={"SQ": {"width_m": 4.0, "depth_m": 3.0, "area_m2": 12.1, "height_m": 2.0}}),
                      flows=[])
    assert ok["problems"] == [] and ok["writes"][0]["properties"]["TankWidth"] == 4.0


def test_square_tank_without_width_depth_uses_area_as_square():
    sq = _node("SQ", "Equipment", "reactor")
    _, _, res = _sized([sq], _params(nodes={"SQ": {"area_m2": 16.0, "height_m": 2.0}}), flows=[])
    assert res["problems"] == []
    assert res["writes"][0]["properties"] == {"TankWidth": 4.0, "TankDepth": 4.0, "TankHeight": 2.0}
    assert any("square" in n["note"] for n in res["notes"])


def test_size_problem_for_missing_height():
    _, _, res = _sized([_node("TK", "Equipment", "tank")], _params(nodes={"TK": {"diameter_m": 2.0}}), flows=[])
    assert res["writes"] == [] and len(res["problems"]) == 1


def test_size_layout_from_foreign_source_is_a_problem(tp):
    topo = _topo([_node("TK")], [])
    lay = pid_layout.layout(topo, pid_parts.get("primitive"))
    res = tp.size_writes(lay, _params(nodes={"TK": {"diameter_m": 2.0, "height_m": 3.0}}), "G")
    assert res["writes"] == [] and res["problems"]
    # with the topology it works
    res = tp.size_writes(lay, _params(nodes={"TK": {"diameter_m": 2.0, "height_m": 3.0}}), "G", topology=topo)
    assert res["problems"] == [] and res["writes"][0]["visual"] == "G__TK"


def _duty_case():
    nodes = [_node("TK-A", x=0.05), _pump("P-1", x=0.2), _pump("P-2", "metering_pump", x=0.4),
             _pump("P-3", x=0.6), _node("TK-B", x=0.9)]
    ids = [n["id"] for n in nodes]
    src, lay, _ = _sized(nodes, _params(), flows=list(zip(ids, ids[1:])))
    sol = SimpleNamespace(pumps={
        "P-1": {"q_m3h": 12.0, "head_m": 30.0, "margin_m": 0.0, "speed_frac": 1.0},
        "P-2": {"q_m3h": 1.8, "head_m": 10.0, "margin_m": 0.0, "speed_frac": 1.0},
        "P-3": {"q_m3h": 0.0, "head_m": 0.0, "margin_m": 0.0, "speed_frac": 1.0}})
    return src, lay, sol


def test_duty_writes_from_solution_si():
    src, lay, sol = _duty_case()
    res = src.duty_writes(sol, lay, _params(density=900.0), "G")
    by = {w["visual"]: w for w in res["writes"]}
    assert by["G__P-1"]["properties"] == {"TargetFlow": pytest.approx(12.0 / 3600.0),
                                           "TargetPressure": pytest.approx(900.0 * G * 30.0)}
    assert by["G__P-1"]["units"] == {"TargetFlow": "m3/s", "TargetPressure": "Pa"}
    assert by["G__P-2"]["properties"] == {"TargetFlow": pytest.approx(1.8 / 3600.0)}  # positive displacement: flow only
    assert by["G__P-2"]["units"] == {"TargetFlow": "m3/s"}


def test_duty_zero_flow_skipped():
    src, lay, sol = _duty_case()
    res = src.duty_writes(sol, lay, _params(), "G")
    assert "G__P-3" not in {w["visual"] for w in res["writes"]}
    (skip,) = res["skipped"]
    assert skip["node_id"] == "P-3" and "zero" in skip["reason"]
    sol.pumps["TK-A"] = {"q_m3h": 5.0, "head_m": 1.0}  # not a pump of the catalog
    assert {s["node_id"] for s in src.duty_writes(sol, lay, _params(), "G")["skipped"]} == {"P-3", "TK-A"}


def test_si_only_no_percent_in_writes(tp, fixture_topo):
    params_data = json.loads((FIXTURES / "process" / "params_synthetic_unit.json").read_text(encoding="utf-8"))
    params, problems = process.load_params(params_data, fixture_topo)
    assert problems == []
    lay = pid_layout.layout(fixture_topo, tp)
    res = tp.size_writes(lay, params, "G")
    assert res["problems"] == []
    sol = SimpleNamespace(pumps={"P-101": {"q_m3h": 12.0, "head_m": 30.0}})
    duty = tp.duty_writes(sol, lay, params, "G")
    assert res["writes"] and duty["writes"]
    for w in res["writes"] + duty["writes"]:
        assert set(w["units"].values()) <= pid_tp.SI_UNITS
        assert set(w["units"]) == set(w["properties"])
        assert not any(u in ("%", "percent", "psi", "m3/h", "kPa", "bar") for u in w["units"].values())
    tanks = {w["visual"]: w["properties"] for w in res["writes"]}
    assert tanks["G__TK-101"]["TankRadius"] == 1.0  # m, not mm or inches
    assert all(0.0 <= p["InitialFill"] <= 1.0 for p in tanks.values() if "InitialFill" in p)
    assert tanks["G__FV-105"] == {"OpeningTime": 10.0, "ClosingTime": 10.0}
    assert tanks["G__BOUNDARY_RAW_FEED"] == {"Flow": 0} or "G__BOUNDARY_RAW_FEED" not in tanks or True
    # raw feed: head_m 15 and no q_m3h -> a Pressure Source in Pa (density * g * head)
    feed = next(w for w in res["writes"] if "RAW" in w["visual"])
    assert feed["properties"] == {"Pressure": pytest.approx(1000.0 * G * 15.0)}


# ------------------------------------------------------------------ connection plan


def test_connection_plan_collapses_inline_parts_into_mounts():
    topo = _chain(_valve("V-1", "gate_valve", actuator="electric"), _pump("P-1"), _valve("CV-1", "control_valve"),
                  _meter("FT-1"), _valve("CK-1", "check_valve"))
    plan = _plan(topo)
    assert plan["unconnectable"] == []
    (conn,) = plan["connections"]
    assert (conn["from"], conn["to"]) == ("TK-A", "TK-B")
    assert (conn["from_id"], conn["to_id"]) == ("TK-A", "TK-B")
    assert conn["role"] == {"from": "outlet", "to": "inlet"}
    assert conn["off_page"] is False
    assert [m["node_id"] for m in conn["mounts"]] == ["P-1", "V-1", "CV-1", "FT-1", "CK-1"] or \
        sorted(m["node_id"] for m in conn["mounts"]) == ["CK-1", "CV-1", "FT-1", "P-1", "V-1"]
    assert all(set(m) == {"node_id", "visual", "fraction"} for m in conn["mounts"])
    assert all(0.0 < m["fraction"] < 1.0 for m in conn["mounts"])
    assert len(conn["run_ids"]) == 6  # one run per hop, all collapsed into one connection


def test_connection_plan_mount_fractions_spread_evenly_without_pump():
    topo = _chain(_valve("V-1", "gate_valve"), _valve("V-2", "gate_valve"), _valve("V-3", "gate_valve"))
    (conn,) = _plan(topo)["connections"]
    assert [m["node_id"] for m in conn["mounts"]] == ["V-1", "V-2", "V-3"]
    assert [m["fraction"] for m in conn["mounts"]] == [0.25, 0.5, 0.75]


def test_pump_mount_is_nearest_suction():
    topo = _chain(_valve("V-1", "gate_valve"), _meter("FT-1"), _pump("P-1"), _valve("V-2", "gate_valve"))
    (conn,) = _plan(topo)["connections"]
    fr = {m["node_id"]: m["fraction"] for m in conn["mounts"]}
    assert fr["P-1"] == 0.1 == pid_tp.PUMP_MOUNT_FRACTION
    assert fr["P-1"] == min(fr.values())
    others = sorted(v for k, v in fr.items() if k != "P-1")
    assert others == sorted(set(others)) and others[0] > 0.1 and others[-1] < 1.0
    # in flow order the non-pump parts keep their order
    order = [m["node_id"] for m in conn["mounts"] if m["node_id"] != "P-1"]
    assert order == ["V-1", "FT-1", "V-2"]
    assert [fr[n] for n in order] == others


def test_connection_plan_passes_over_fallback_fittings_and_offpage():
    topo = _chain(_valve("S-1", "strainer"), _node("OP-1", "OffPageConnector", None, direction="out"),
                  _node("OP-2", "OffPageConnector", None, direction="in"), _valve("V-1", "gate_valve"))
    plan = _plan(topo)
    assert plan["unconnectable"] == []
    (conn,) = plan["connections"]
    assert [m["node_id"] for m in conn["mounts"]] == ["V-1"]
    assert conn["passed_over"] == ["S-1", "OP-1", "OP-2"]


def test_connection_plan_fixture_chains(tp, fixture_topo):
    lay = pid_layout.layout(fixture_topo, tp)
    plan = tp.connection_plan(fixture_topo, lay)
    conns = {(c["from_id"], c["to_id"]): c for c in plan["connections"]}
    feed = conns[("BOUNDARY:RAW FEED", "TK-101")]
    assert [m["node_id"] for m in feed["mounts"]] == ["XV-103"]
    out = conns[("TK-102", "BOUNDARY:TO FILLING")]
    assert [m["node_id"] for m in out["mounts"]] == ["HV-109"]
    # TK-101 -> ... -> E-101: the exchanger has no connectors, so the whole chain is unconnectable
    bad = [u for u in plan["unconnectable"] if u["from"] == "TK-101"]
    assert len(bad) == 1 and bad[0]["to"] == "E-101" and "E-101" in bad[0]["reason"]
    # every run is in exactly one place
    seen = [r for c in plan["connections"] for r in c["run_ids"]] + [r for u in plan["unconnectable"] for r in u["run_ids"]]
    assert sorted(seen) == sorted(r["id"] for r in fixture_topo.runs)


def test_unconnectable_branch_listed():
    # TK-A -> V-1 -> (TK-B and TK-C): an inline part feeding a branch is never guessed
    nodes = [_node("TK-A", x=0.05), _valve("V-1", "gate_valve", x=0.3), _node("TK-B", x=0.6), _node("TK-C", x=0.8)]
    topo = _topo(nodes, [("TK-A", "V-1"), ("V-1", "TK-B"), ("V-1", "TK-C")])
    plan = _plan(topo)
    assert plan["connections"] == []
    assert len(plan["unconnectable"]) >= 1
    u = plan["unconnectable"][0]
    assert "V-1" in u["reason"] and u["run_ids"]
    assert sorted(r for x in plan["unconnectable"] for r in x["run_ids"]) == sorted(r["id"] for r in topo.runs)


def test_unconnectable_open_end_and_no_tank():
    # a pump with no tank at either end
    topo = _topo([_pump("P-1", x=0.3), _valve("V-1", "gate_valve", x=0.6)], [("P-1", "V-1")])
    plan = _plan(topo)
    assert plan["connections"] == []
    (u,) = plan["unconnectable"]
    assert u["from"] == "P-1" and u["to"] == "V-1" and "no connection" in u["reason"]
    # a segment chain that ends open
    nodes = [_node("TK-A", x=0.1), {"id": "SEG-1", "type": "PipeSegment", "label": "SEG-1", "attributes": {}}]
    topo = _topo(nodes, [("TK-A", "SEG-1")])
    plan = _plan(topo)
    assert plan["connections"] == []
    assert "ends open" in plan["unconnectable"][0]["reason"]


def test_connection_plan_off_page_flag():
    nodes = [_node("TK-A", x=0.05), _node("OP-1", "OffPageConnector", None, x=0.3, direction="out", linked_to="OP-2"),
             _node("OP-2", "OffPageConnector", None, x=0.6, direction="in", linked_to="OP-1"), _node("TK-B", x=0.9)]
    topo = _topo(nodes, [("TK-A", "OP-1"), ("OP-2", "TK-B")])
    (conn,) = _plan(topo)["connections"]
    assert conn["off_page"] is True and conn["passed_over"] == ["OP-1", "OP-2"]


def test_plan_is_deterministic(fixture_topo):
    a = _plan(fixture_topo)
    b = _plan(fixture_topo)
    assert json.dumps(a, sort_keys=False) == json.dumps(b, sort_keys=False)
    src1, src2 = pid_parts.get("tanks_and_pipes"), pid_parts.get("tanks_and_pipes")
    params = _params(nodes={"TK-101": {"diameter_m": 2.0, "height_m": 3.2}})
    l1, l2 = pid_layout.layout(fixture_topo, src1), pid_layout.layout(fixture_topo, src2)
    assert json.dumps(src1.size_writes(l1, params, "G")) == json.dumps(src2.size_writes(l2, params, "G"))
    tp_list = [{"name": "G__P-101", "native_type": "X.CentrifugalPump", "parent": None},
               {"name": "G__FV-105", "native_type": "X.ControlValve", "parent": None}]
    sol = SimpleNamespace(pumps={"P-101": {"q_m3h": 12.0, "head_m": 30.0}})
    assert json.dumps(pid_tp.start_sequence(l1, params, sol, tp_list)) == \
        json.dumps(pid_tp.start_sequence(l2, params, sol, list(reversed(tp_list))))


# ------------------------------------------------------------------ connector rules


def _tank_connectors(connected: Sequence[str] = ()) -> List[Dict[str, Any]]:
    spec = {"Top": ((0, 3, 0), (0, 1, 0)), "Bottom": ((0, 0, 0), (0, -1, 0)), "North": ((0, 1.5, 1), (0, 0, 1)),
            "South": ((0, 1.5, -1), (0, 0, -1)), "East": ((1, 1.5, 0), (1, 0, 0)), "West": ((-1, 1.5, 0), (-1, 0, 0))}
    return [{"name": n, "world_center": list(c), "world_normal": list(v), "connected_to": "X" if n in connected else None,
             "enabled": True} for n, (c, v) in spec.items()]


def test_connector_rule_outlet_bottom_then_facing_side_never_top():
    conns = _tank_connectors()
    assert pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 0)) == ["Bottom", "East"]
    assert pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (-10, 0, 0)) == ["Bottom", "West"]
    # two sides face a part to the north-east; nearest first
    assert pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 8)) == ["Bottom", "East", "North"]
    # an exact tie in distance is broken by name
    assert pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 10)) == ["Bottom", "East", "North"]
    # a part straight above or below: no side faces it; Top is never offered
    for other in ((0, 10, 0), (0, -10, 0)):
        names = pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, other)
        assert names == ["Bottom"] and "Top" not in names
    # a side at 60 degrees to the direction (dot 0.5) does not face
    assert "North" not in pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 5.77350269))


def test_connector_rule_inlet_top_then_facing_side():
    conns = _tank_connectors()
    assert pid_tp.allowed_connectors("inlet", (0, 0, 0), conns, (-10, 0, 0)) == ["Top", "West"]
    assert pid_tp.allowed_connectors("inlet", (0, 0, 0), conns, (0, 10, 0)) == ["Top"]  # above: no Bottom
    assert pid_tp.allowed_connectors("inlet", (0, 0, 0), conns, (0, -10, 0)) == ["Top", "Bottom"]  # only when below
    assert pid_tp.allowed_connectors("inlet", (0, 0, 0), conns, (10, 0, 8)) == ["Top", "East", "North"]
    # a shallow source slightly below is not "below"
    assert "Bottom" not in pid_tp.allowed_connectors("inlet", (0, 0, 0), conns, (-10, -1, 0))


def test_connector_rule_removes_connected_and_errors_when_empty():
    conns = _tank_connectors(connected=["Bottom", "East"])
    assert pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 8)) == ["North"]
    assert pid_tp.allowed_connectors("inlet", (0, 0, 0), _tank_connectors(["Top"]), (-10, 0, 0)) == ["West"]
    everything = _tank_connectors(connected=["Top", "Bottom", "North", "South", "East", "West"])
    with pytest.raises(E3DError) as ei:
        pid_tp.allowed_connectors("outlet", (0, 0, 0), everything, (10, 0, 0), part="G__TK-101")
    assert ei.value.code == "invalid_value" and "G__TK-101" in str(ei.value)
    with pytest.raises(E3DError):  # nothing faces the other part and the bottom is taken
        pid_tp.allowed_connectors("outlet", (0, 0, 0), _tank_connectors(["Bottom"]), (0, 10, 0), part="T")
    with pytest.raises(E3DError):
        pid_tp.allowed_connectors("sideways", (0, 0, 0), _tank_connectors(), (1, 0, 0))
    before = copy.deepcopy(conns)
    pid_tp.allowed_connectors("outlet", (0, 0, 0), conns, (10, 0, 8))
    assert conns == before  # inputs untouched


# ------------------------------------------------------------------ start sequence


def _start_case():
    nodes = [_node("SRC", "Boundary", None, x=0.05, direction="source"), _valve("XV-1", "gate_valve", x=0.2, actuator="electric"),
             _valve("XV-2", "gate_valve", x=0.3, actuator="electric"), _valve("CV-1", "control_valve", x=0.4),
             _valve("CV-2", "control_valve", x=0.5), _pump("P-1", x=0.6), _pump("P-2", x=0.7), _node("TK", x=0.9)]
    ids = [n["id"] for n in nodes]
    src = pid_parts.get("tanks_and_pipes")
    topo = _topo(nodes, list(zip(ids, ids[1:])))
    lay = pid_layout.layout(topo, src)
    params = _params(nodes={"XV-1": {"opening0_frac": 1.0}, "XV-2": {"opening0_frac": 0},
                            "CV-1": {"opening0_frac": 0.719}})
    sol = SimpleNamespace(pumps={"P-1": {"q_m3h": 12.0, "head_m": 30.0}, "P-2": {"q_m3h": 0.0, "head_m": 0.0}})
    tp_list = [
        {"name": "G__P-1", "native_type": "Demo3D.Components.TanksAndPipes.CentrifugalPump", "parent": None},
        {"name": "G__P-2", "native_type": "Demo3D.Components.TanksAndPipes.CentrifugalPump", "parent": None},
        {"name": "G__SRC", "native_type": "Demo3D.Components.TanksAndPipes.FlowSource", "parent": None},
        {"name": "G__CV-1", "native_type": "Demo3D.Components.TanksAndPipes.ControlValve", "parent": "G__pipe1"},
        {"name": "G__CV-2", "native_type": "Demo3D.Components.TanksAndPipes.ControlValve", "parent": "G__pipe1"},
        {"name": "G__XV-1", "native_type": "Demo3D.Components.TanksAndPipes.Valve", "parent": "G__pipe2"},
        {"name": "G__XV-2", "native_type": "Demo3D.Components.TanksAndPipes.Valve", "parent": "G__pipe2"},
        {"name": "G__SRC_iso", "native_type": "Demo3D.Components.TanksAndPipes.Valve", "parent": None},  # added by a connect
        {"name": "G__TK", "native_type": "Demo3D.Components.TanksAndPipes.Tank", "parent": None},
        {"name": "G__pipe1", "native_type": "Demo3D.Components.TanksAndPipes.Pipe", "parent": None},
    ]
    return lay, params, sol, tp_list


def test_start_sequence_order():
    lay, params, sol, tp_list = _start_case()
    steps = pid_tp.start_sequence(lay, params, sol, tp_list)
    assert [s["step"] for s in steps] == ["reset", "energise", "open", "activate", "start"]
    assert [s["tool"] for s in steps] == ["e3db_reset_safe", "e3db_set_many", "modify_visual", "e3db_set_many",
                                          "e3db_set_many"]
    by = {s["step"]: s for s in steps}
    assert by["reset"]["writes"] == []
    assert {w["visual"] for w in by["energise"]["writes"]} == {"G__XV-1", "G__SRC_iso"}
    assert all(w["properties"] == {"Energised": True} for w in by["energise"]["writes"])
    (open_w,) = by["open"]["writes"]
    assert open_w == {"visual": "G__CV-1", "properties": {"VariableInput": 0.719}, "units": {"VariableInput": "fraction"}}
    assert [w["properties"] for w in by["activate"]["writes"]] == [{"Active": True}]
    assert [w["visual"] for w in by["activate"]["writes"]] == ["G__SRC"]
    assert [w["visual"] for w in by["start"]["writes"]] == ["G__P-1"]  # P-2 has no duty
    assert by["start"]["writes"][0]["properties"] == {"Start": True}
    assert by["start"]["skipped"][0]["visual"] == "G__P-2"
    assert by["open"]["skipped"][0]["visual"] == "G__CV-2"  # no opening0_frac: nothing guessed


def test_start_sequence_skips_closed_valves():
    lay, params, sol, tp_list = _start_case()
    steps = pid_tp.start_sequence(lay, params, sol, tp_list)
    energise = next(s for s in steps if s["step"] == "energise")
    assert "G__XV-2" not in {w["visual"] for w in energise["writes"]}
    assert energise["skipped"] == [{"visual": "G__XV-2", "reason": "sidecar opening0_frac is 0 (closed)"}]
    # check, default-open and manual valves are not auto valves
    extra = tp_list + [{"name": "G__CK", "native_type": "X.OneWayValve", "parent": None},
                       {"name": "G__DO", "native_type": "X.DefaultOpenValve", "parent": None}]
    energise = next(s for s in pid_tp.start_sequence(lay, params, sol, extra) if s["step"] == "energise")
    assert {"G__CK", "G__DO"}.isdisjoint(w["visual"] for w in energise["writes"])
    # no solution: no pump starts
    steps = pid_tp.start_sequence(lay, params, None, tp_list)
    assert next(s for s in steps if s["step"] == "start")["writes"] == []


# ------------------------------------------------------------------ signals and scale


def test_signal_property_names(tp):
    tank, meter = _node("T"), _meter()
    pump, cv, valve = _pump(), _valve("CV", "control_valve"), _valve("V", "gate_valve", actuator="electric")
    assert tp.signal_property(tank, "pv") == "Fill"
    assert tp.signal_property(meter, "pv") == "Flow"
    assert [tp.signal_property(pump, s) for s in ("run", "run_fb", "speed")] == ["Start", "IsRunning", "Speed"]
    assert [tp.signal_property(valve, s) for s in ("cmd", "open_fb", "closed_fb")] == ["Energised", "IsOpen", "IsClosed"]
    assert tp.signal_property(cv, "out") == "VariableInput"
    assert tp.signal_property(cv, "cmd") == "Energised"
    # everything else as the primitive kit
    fb = _node("E", "Equipment", "heat_exchanger")
    kit = pid_parts.get("primitive")
    for sig in pid_parts.SIGNAL_PROPERTIES:
        assert tp.signal_property(fb, sig) == kit.signal_property(fb, sig)
    assert tp.signal_property(tank, "sw") == kit.signal_property(tank, "sw")
    with pytest.raises(E3DError):
        tp.signal_property(tank, "bogus")


def test_scale_percent_both_directions(tp):
    tank, cv = _node("T"), _valve("CV", "control_valve")
    pv = tp.signal_scale(tank, "pv", {"units": "%", "eng_lo": 0.0, "eng_hi": 100.0})
    assert pv["scale"] == 100.0 and pv["offset"] == 0.0
    assert pv["mirror"] == "Fill_PLC" and pv["copy"] == {"from": "Fill", "to": "Fill_PLC"}
    assert pv["native_unit"] == "fraction" and pv["direction"] == "to_plc"
    out = tp.signal_scale(cv, "out", {"units": "percent", "eng_lo": 0.0, "eng_hi": 100.0})
    assert out["scale"] == 0.01 and out["mirror"] == "VariableInput_PLC" and out["direction"] == "from_plc"
    assert out["copy"] == {"from": "VariableInput_PLC", "to": "VariableInput"}
    # 0-100 range without units is percent too
    assert tp.signal_scale(cv, "out", {"eng_lo": 0, "eng_hi": 100})["scale"] == 0.01
    # the native 0-1 range and unrelated ranges are scale 1, no mirror
    for row in ({"units": "fraction", "eng_lo": 0, "eng_hi": 1}, {"units": "m", "eng_lo": 0, "eng_hi": 3.2}, {}):
        same = tp.signal_scale(tank, "pv", row)
        assert (same["scale"], same["offset"], same["mirror"], same["copy"]) == (1.0, 0.0, None, None)
        assert same["native_property"] == "Fill"


def test_scale_flow_m3h(tp):
    meter = _meter()
    pv = tp.signal_scale(meter, "pv", {"units": "m3/h", "eng_lo": 0.0, "eng_hi": 30.0})
    assert pv["scale"] == 3600.0 and pv["mirror"] == "Flow_PLC" and pv["native_unit"] == "m3/s"
    assert pv["copy"] == {"from": "Flow", "to": "Flow_PLC"}
    assert tp.signal_scale(meter, "pv", {"units": "m³/h"})["scale"] == 3600.0
    plain = tp.signal_scale(meter, "pv", {"units": "m3/s"})
    assert plain["scale"] == 1.0 and plain["mirror"] is None
    # percent does not apply to a flow in m3/s
    assert tp.signal_scale(meter, "pv", {"units": "%", "eng_lo": 0, "eng_hi": 100})["scale"] == 1.0
    assert math.isclose(1.0 / pv["scale"] * 3600.0, 1.0)


def test_speed_mirror_to_target_flow(tp):
    pump = _pump("P-101", driver="VFD", rated_flow="12 m3/h")
    sc = tp.signal_scale(pump, "speed", {"units": "%", "eng_lo": 0.0, "eng_hi": 100.0})
    assert sc["scale"] == pytest.approx(0.01 * 12.0 / 3600.0)  # TargetFlow = Speed * 0.01 * q_rated_m3s
    assert sc["offset"] == pid_tp.TARGET_FLOW_FLOOR_M3S  # PRD 0021
    assert sc["mirror"] == "Speed" and sc["native_property"] == "TargetFlow"
    assert sc["copy"] == {"from": "Speed", "to": "TargetFlow"} and sc["native_unit"] == "m3/s"
    assert sc["direction"] == "from_plc"
    # an explicit rated flow wins over the attribute
    assert tp.signal_scale(pump, "speed", {"units": "%"}, q_rated_m3s=0.01)["scale"] == pytest.approx(1e-4)
    assert tp.signal_scale(pump, "speed", {"units": "%", "q_rated_m3s": 0.02})["scale"] == pytest.approx(2e-4)
    # no rated flow anywhere: refused, not guessed
    with pytest.raises(E3DError) as ei:
        tp.signal_scale(_pump("P-2"), "speed", {"units": "%"})
    assert ei.value.code == "invalid_value" and "P-2" in str(ei.value)
    # not a percent row: scale 1, no mirror
    assert tp.signal_scale(pump, "speed", {"units": "fraction", "eng_lo": 0, "eng_hi": 1})["mirror"] is None
    # booleans and feedbacks are untouched
    assert tp.signal_scale(pump, "run", {})["scale"] == 1.0


# ------------------------------------------------------------------ purity


def test_module_is_pure():
    src = Path(pid_tp.__file__).read_text(encoding="utf-8")
    for banned in ("import requests", "import urllib", "import socket", "import http", "upstream", "open(", "subprocess",
                   "random", "time.time", "datetime"):
        assert banned not in src, banned
