"""service.pid_layout: layout in metres, pipe routing and the e3d_build parts list (PRD 0018 task 3)."""
from __future__ import annotations

import copy
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import build, parts as parts_mod, pid_graph, pid_layout, pid_parts  # noqa: E402
from service.errors import E3DError  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "pid"
WIDTH = 40.0
DEPTH = WIDTH * 0.7
GAP = 10.0


def _fixture_data() -> Dict[str, Any]:
    return json.loads((FIXTURES / "synthetic_unit.graph.json").read_text(encoding="utf-8"))


def _topo(data: Dict[str, Any]) -> pid_graph.Topology:
    graph, problems, _ = pid_graph.load(data)
    assert problems == [], problems
    return pid_graph.topology(graph)


def _kit() -> pid_parts.PrimitiveKit:
    return pid_parts.get("primitive")  # type: ignore[return-value]


@pytest.fixture(scope="module")
def fixture_layout() -> pid_layout.Layout:
    return pid_layout.layout(_topo(_fixture_data()), _kit())


# ------------------------------------------------------------------ small graphs


def _n(nid: str, ntype: str = "Equipment", kind: Optional[str] = "tank", sheet: str = "S1",
       bbox: Optional[Sequence[float]] = None, tag: Optional[str] = None, **attrs: Any) -> Dict[str, Any]:
    node: Dict[str, Any] = {"id": nid, "type": ntype, "label": nid, "attributes": dict(attrs), "sheets": [sheet],
                            "provenance": [{"sheet": sheet, "bbox": list(bbox) if bbox else None}]}
    if kind is not None:
        node["kind"] = kind
    if tag is not None:
        node["tag"] = tag
    return node


def _at(cx: float, cy: float, half: float = 0.01) -> List[float]:
    return [cx - half, cy - half, cx + half, cy + half]


def _e(i: int, etype: str, a: str, b: str) -> Dict[str, Any]:
    return {"id": f"e{i}", "type": etype, "source": a, "target": b}


def _mini(nodes: List[Dict[str, Any]], flows: Sequence[Tuple[str, str]] = (), sheets: Sequence[str] = ("S1",),
          extra_edges: Sequence[Tuple[str, str, str]] = ()) -> pid_graph.Topology:
    edges = [_e(i, "FLOWS_TO", a, b) for i, (a, b) in enumerate(flows)]
    edges += [_e(100 + i, t, a, b) for i, (t, a, b) in enumerate(extra_edges)]
    data = {"generator": "t", "generated_at": "now", "plant": {"id": "mini", "sheets": list(sheets)},
            "nodes": nodes, "edges": edges}
    return _topo(data)


class StubSource:
    """A minimal parts source: one 1 m box per node, ports half a metre either side at 1 m."""

    name = "stub"

    def classify(self, node):
        return "stub"

    def footprint(self, node):
        return (1.0, 1.0, 1.0)

    def parts(self, node, name, at):
        return [{"kind": "box", "name": name, "at": [at[0], at[1] + 0.5, at[2]], "size": [1, 1, 1],
                 "material": "stub_mat"}]

    def port(self, node, side):
        return (-0.5 if side == "in" else 0.5, 1.0, 0.0)

    def signal_property(self, node, signal):
        return "Sig"

    def table(self):
        return []

    def materials(self):
        return {"stub_mat": {"color": [1, 2, 3], "reflectivity": 0.1}}


# ------------------------------------------------------------------ placement


def test_bbox_centre_maps_to_metres_page_top_is_north(fixture_layout):
    tk = fixture_layout.nodes["TK-101"]
    assert tk["placement"] == "bbox"
    assert tk["at"][0] == pytest.approx(0.17 * WIDTH)  # x = sheet_x0 + cx * width, sheet 1 starts at 0
    assert tk["at"][2] == pytest.approx((1 - 0.425) * DEPTH)  # z = (1 - cy) * depth
    assert tk["at"][1] == 0.0
    # A node higher on the page is further north.
    assert fixture_layout.nodes["TV-107"]["at"][2] > fixture_layout.nodes["P-101"]["at"][2]


def test_second_sheet_is_east_of_first(fixture_layout):
    x0 = WIDTH + GAP
    tk2 = fixture_layout.nodes["TK-102"]
    assert tk2["at"][0] == pytest.approx(x0 + 0.48 * WIDTH)
    on_sheet = {n["id"]: n["sheets"][0] for n in _fixture_data()["nodes"] if n["id"] in fixture_layout.nodes}
    first = [v["at"][0] for k, v in fixture_layout.nodes.items() if on_sheet[k] == "SHEET:PID-001"]
    second = [v["at"][0] for k, v in fixture_layout.nodes.items() if on_sheet[k] == "SHEET:PID-002"]
    assert max(first) < x0 <= min(second)
    assert [s["id"] for s in fixture_layout.sheets] == ["SHEET:PID-001", "SHEET:PID-002"]
    assert fixture_layout.sheets[1]["x0"] == pytest.approx(x0)


def test_sheet_parameters_scale_the_layout():
    lay = pid_layout.layout(_topo(_fixture_data()), _kit(), sheet_width_m=20.0, sheet_aspect=0.5, sheet_gap_m=4.0)
    assert lay.nodes["TK-101"]["at"][0] == pytest.approx(0.17 * 20.0)
    assert lay.nodes["TK-101"]["at"][2] == pytest.approx(0.575 * 10.0)
    assert lay.nodes["TK-102"]["at"][0] == pytest.approx(24.0 + 0.48 * 20.0)


def test_node_on_two_sheets_uses_first_sheet_with_bbox():
    both = _n("T1", sheet="S1", bbox=_at(0.2, 0.5))
    both["sheets"] = ["S2", "S1"]
    both["provenance"] = [{"sheet": "S2", "bbox": _at(0.8, 0.5)}, {"sheet": "S1", "bbox": _at(0.2, 0.5)}]
    lay = pid_layout.layout(_mini([both], sheets=("S1", "S2")), _kit())
    assert lay.nodes["T1"]["at"][0] == pytest.approx(0.2 * WIDTH)  # S1 is first in sheet order
    only_second = copy.deepcopy(both)
    only_second["provenance"][1]["bbox"] = None
    lay = pid_layout.layout(_mini([only_second], sheets=("S1", "S2")), _kit())
    assert lay.nodes["T1"]["at"][0] == pytest.approx(WIDTH + GAP + 0.8 * WIDTH)  # the first sheet *with a bbox*


def test_instrument_without_bbox_placed_by_measures(fixture_layout):
    ti, tk = fixture_layout.nodes["TI-110"], fixture_layout.nodes["TK-102"]
    assert ti["placement"] == "measures"
    assert ti["family"] == "instrument"
    assert abs(ti["at"][0] - tk["at"][0]) < 3.0 and abs(ti["at"][2] - tk["at"][2]) < 4.0
    assert (ti["at"][0], ti["at"][2]) != (tk["at"][0], tk["at"][2])


def test_mounted_agitator_sits_on_tank_top():
    data = _fixture_data()
    for n in data["nodes"]:
        if n["id"] == "AG-101":
            n["provenance"][0]["bbox"] = None
    lay = pid_layout.layout(_topo(data), _kit())
    ag, tk = lay.nodes["AG-101"], lay.nodes["TK-101"]
    assert ag["placement"] == "parent"
    assert ag["at"][0] == pytest.approx(tk["at"][0]) and ag["at"][2] == pytest.approx(tk["at"][2])
    assert ag["at"][1] == pytest.approx(tk["footprint"][2])  # the tank's height
    assert lay.nudged == []  # stacked on its parent is not an overlap


def test_flow_fallback_between_neighbours():
    a = _n("A", bbox=_at(0.1, 0.5))
    b = _n("B", "Component", "ball_valve")
    c = _n("C", bbox=_at(0.5, 0.3))
    lay = pid_layout.layout(_mini([a, b, c], flows=[("A", "B"), ("B", "C")]), _kit())
    assert lay.nodes["B"]["placement"] == "flow"
    assert lay.nodes["B"]["at"][0] == pytest.approx((0.1 * WIDTH + 0.5 * WIDTH) / 2)
    assert lay.nodes["B"]["at"][2] == pytest.approx((0.5 * DEPTH + 0.7 * DEPTH) / 2)


def test_row_fallback_when_nothing_else():
    a, b = _n("A"), _n("B", kind="pump")
    lay = pid_layout.layout(_mini([a, b]), _kit())
    assert lay.nodes["A"]["placement"] == "row" and lay.nodes["B"]["placement"] == "row"
    za, zb = lay.nodes["A"]["at"][2], lay.nodes["B"]["at"][2]
    assert za == pytest.approx(zb) and za < 3.0  # along the south edge
    assert lay.nodes["A"]["at"][0] < lay.nodes["B"]["at"][0]  # in flow (id) order, west to east
    assert lay.nudged == []


def test_row_is_per_sheet():
    a, b = _n("A", sheet="S1"), _n("B", sheet="S2")
    lay = pid_layout.layout(_mini([a, b], sheets=("S1", "S2")), _kit())
    assert lay.nodes["B"]["at"][0] > WIDTH + GAP  # inside the second sheet


def test_every_fixture_item_is_placed(fixture_layout):
    topo = _topo(_fixture_data())
    for item in topo.items:
        assert fixture_layout.nodes[item["id"]]["placement"] in pid_layout.PLACEMENTS
    counts: Dict[str, int] = {}
    for v in fixture_layout.nodes.values():
        counts[v["placement"]] = counts.get(v["placement"], 0) + 1
    assert counts["bbox"] > 20 and counts["measures"] == 1


# ------------------------------------------------------------------ overlap


def test_overlap_is_nudged_and_reported():
    a = _n("A", bbox=_at(0.5, 0.5), diameter="2 m", height="3 m")
    b = _n("B", bbox=_at(0.5, 0.5), diameter="2 m", height="3 m")
    c = _n("C", bbox=_at(0.5, 0.5), diameter="2 m", height="3 m")
    lay = pid_layout.layout(_mini([a, b, c], flows=[("A", "B"), ("B", "C")]), _kit())
    assert [m["node_id"] for m in lay.nudged][0:2] == ["B", "C"]
    xs = [lay.nodes[k]["at"][0] for k in "ABC"]
    assert xs[0] == pytest.approx(0.5 * WIDTH)  # the earlier node does not move
    assert xs[1] > xs[0] + 2.0 and xs[2] > xs[1] + 2.0  # east, clear of each other (2 m tanks)
    assert all(lay.nodes[k]["at"][2] == pytest.approx(0.5 * DEPTH) for k in "ABC")
    move = lay.nudged[0]
    assert move["to"][0] > move["from"][0] and move["from"][1] == move["to"][1]
    assert move["against"] == "A"
    _assert_no_overlaps(lay)


def test_overlap_nudge_clears_a_node_west_of_the_blocker():
    a = _n("A", bbox=_at(0.5, 0.5), diameter="2 m", height="3 m")
    b = _n("B", bbox=_at(0.49, 0.5), diameter="2 m", height="3 m")  # later, slightly west, overlapping
    lay = pid_layout.layout(_mini([a, b], flows=[("A", "B")]), _kit())
    assert lay.nodes["B"]["at"][0] >= lay.nodes["A"]["at"][0] + 2.0
    _assert_no_overlaps(lay)


def test_fixture_has_no_overlaps_left(fixture_layout):
    _assert_no_overlaps(fixture_layout)


def _assert_no_overlaps(lay: pid_layout.Layout) -> None:
    items = [(k, v) for k, v in lay.nodes.items() if v["placement"] != "parent" and v["footprint"][0] > 0]
    for i, (ka, a) in enumerate(items):
        for kb, b in items[i + 1:]:
            ox = (a["footprint"][0] + b["footprint"][0]) / 2 - abs(a["at"][0] - b["at"][0])
            oz = (a["footprint"][1] + b["footprint"][1]) / 2 - abs(a["at"][2] - b["at"][2])
            assert not (ox > 1e-6 and oz > 1e-6), f"{ka} overlaps {kb}"


# ------------------------------------------------------------------ names


def test_safe_names_and_clash_suffix():
    assert pid_layout.safe('3"-PF-102') == "3_-PF-102"
    assert pid_layout.safe("  --P 101/a") == "P_101_a"
    assert pid_layout.safe("BOUNDARY:RAW FEED") == "BOUNDARY_RAW_FEED"
    nodes = [_n("n1", tag='3"-PF-102', bbox=_at(0.1, 0.1)), _n("n2", tag="3'-PF-102", bbox=_at(0.3, 0.1)),
             _n("n3", tag="3/-PF-102", bbox=_at(0.5, 0.1)), _n("3_-PF-102_2", bbox=_at(0.7, 0.1))]
    lay = pid_layout.layout(_mini(nodes, flows=[("n1", "n2"), ("n2", "n3")]), _kit())
    names = [lay.nodes[k]["visual"] for k in ("n1", "n2", "n3", "3_-PF-102_2")]
    assert names[0] == "3_-PF-102"
    assert names[1] == "3_-PF-102_2" or names[1].startswith("3_-PF-102_")
    assert len(set(names)) == 4  # a literal "..._2" id is never shadowed
    assert [r["node_id"] for r in lay.renamed][0] == "n2"
    assert lay.renamed[0]["from"] == "3_-PF-102" and lay.renamed[0]["to"] == lay.nodes["n2"]["visual"]
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]*", names[0])


def test_clash_suffixes_follow_flow_order():
    nodes = [_n("zz", tag="X", bbox=_at(0.1, 0.1)), _n("aa", tag="X", bbox=_at(0.4, 0.1))]
    lay = pid_layout.layout(_mini(nodes, flows=[("zz", "aa")]), _kit())  # zz is upstream of aa
    assert lay.nodes["zz"]["visual"] == "X" and lay.nodes["aa"]["visual"] == "X_2"


def test_tag_wins_over_id_and_sheet_scoped_ids_are_safe(fixture_layout):
    assert fixture_layout.nodes["TK-101"]["visual"] == "TK-101"
    assert fixture_layout.nodes["P01.V1"]["visual"] == "P01_V1"
    assert fixture_layout.nodes["BOUNDARY:RAW FEED"]["visual"] == "BOUNDARY_RAW_FEED"
    assert fixture_layout.renamed == []


def test_visual_names_never_collide_with_another_nodes_part_names():
    nodes = [_n("TK-1", bbox=_at(0.2, 0.5)), _n("TK-1_label", bbox=_at(0.6, 0.5))]
    lay = pid_layout.layout(_mini(nodes), _kit())
    out = pid_layout.parts_list(lay)
    names = [p["name"] for p in out["parts"]]
    assert len(names) == len(set(names))


# ------------------------------------------------------------------ pipes


def _route_for(lay: pid_layout.Layout, frm: str, to: str) -> Dict[str, Any]:
    return next(r for r in lay.pipes if r["from"] == frm and r["to"] == to)


def test_pipes_are_axis_aligned_and_connected(fixture_layout):
    kit = _kit()
    topo = _topo(_fixture_data())
    graph_nodes = {n["id"]: n for n in _fixture_data()["nodes"]}
    assert len(fixture_layout.pipes) >= 8
    for route in fixture_layout.pipes:
        legs = route["legs"]
        assert legs, route["run_id"]
        for leg in legs:
            diff = [abs(leg["end"][i] - leg["start"][i]) for i in range(3)]
            assert sum(1 for d in diff if d > 1e-9) == 1  # axis aligned, never zero length
            assert diff["xyz".index(leg["axis"])] > 1e-9
        for prev, nxt in zip(legs, legs[1:]):
            assert prev["end"] == nxt["start"]
        src = _view(graph_nodes, topo, route["from"])
        dst = _view(graph_nodes, topo, route["to"])
        p0 = [fixture_layout.nodes[route["from"]]["at"][i] + kit.port(src, "out")[i] for i in range(3)]
        p1 = [fixture_layout.nodes[route["to"]]["at"][i] + kit.port(dst, "in")[i] for i in range(3)]
        assert legs[0]["start"] == pytest.approx(p0, abs=1e-5)
        assert legs[-1]["end"] == pytest.approx(p1, abs=1e-5)


def _view(graph_nodes: Dict[str, Any], topo: pid_graph.Topology, nid: str) -> Dict[str, Any]:
    node = dict(graph_nodes[nid])
    if node["type"] == "Instrument":
        node["inline"] = True
    return node


def test_pipe_parts_match_the_routes_and_are_named_by_run_and_leg(fixture_layout):
    out = pid_layout.parts_list(fixture_layout)
    by_name = {p["name"]: p for p in out["parts"]}
    for k, route in enumerate(fixture_layout.pipes):
        assert route["name"] == f"pipe_{k}"
        assert route["parts"], route["run_id"]
        for j, pname in enumerate(route["parts"]):
            assert pname == f"pipe_{k}_{j}"
            assert pname in by_name
        cyls = [by_name[n] for n in route["parts"] if by_name[n]["kind"] == "cylinder"]
        assert len(cyls) == len(route["legs"])
        for cyl, leg in zip(cyls, route["legs"]):
            mid = [(leg["start"][i] + leg["end"][i]) / 2 for i in range(3)]
            length = sum(abs(leg["end"][i] - leg["start"][i]) for i in range(3))
            assert cyl["axis"] == leg["axis"]
            assert cyl["at"] == pytest.approx(mid, abs=1e-5) and cyl["length"] == pytest.approx(length, abs=1e-5)
        spheres = [by_name[n] for n in route["parts"] if by_name[n]["kind"] == "sphere"]
        assert len(spheres) == len(route["legs"]) - 1  # one per corner
        for sph, leg in zip(spheres, route["legs"]):
            assert sph["at"] == pytest.approx(leg["end"], abs=1e-5)


def test_riser_x_z_drop_order_and_zero_length_legs_skipped():
    a = _n("A", "Equipment", "tank", bbox=_at(0.1, 0.5), diameter="2 m", height="3 m")
    b = _n("B", "Equipment", "centrifugal_pump", bbox=_at(0.6, 0.2))
    c = _n("C", "Equipment", "tank", bbox=_at(0.9, 0.2), diameter="2 m", height="3 m")
    lay = pid_layout.layout(_mini([a, b, c], flows=[("A", "B"), ("B", "C")]), _kit())
    ab = _route_for(lay, "A", "B")
    assert [leg["axis"] for leg in ab["legs"]] == ["y", "x", "z", "y"]
    assert ab["legs"][0]["end"][1] == pytest.approx(1.0)  # the riser reaches pipe_elevation_m
    assert ab["legs"][1]["start"][1] == pytest.approx(1.0)
    bc = _route_for(lay, "B", "C")
    assert all(leg["axis"] != "z" for leg in bc["legs"])  # same z: the z leg is skipped
    custom = pid_layout.layout(_mini([a, b, c], flows=[("A", "B"), ("B", "C")]), _kit(), pipe_elevation_m=2.5)
    assert _route_for(custom, "A", "B")["legs"][1]["start"][1] == pytest.approx(2.5)


def test_straight_run_at_the_pipe_elevation_is_one_leg():
    nodes = [_n("V1", "Component", "ball_valve", bbox=_at(0.2, 0.5)), _n("V2", "Component", "ball_valve", bbox=_at(0.6, 0.5))]
    lay = pid_layout.layout(_mini(nodes, flows=[("V1", "V2")]), _kit())
    route = _route_for(lay, "V1", "V2")
    assert [leg["axis"] for leg in route["legs"]] == ["x"]
    assert route["parts"] == ["pipe_0_0"]  # no corner, so no sphere


def test_pipe_radius_from_size_in_else_default(fixture_layout):
    out = pid_layout.parts_list(fixture_layout)
    by_name = {p["name"]: p for p in out["parts"]}
    sized = next(r for r in fixture_layout.pipes if r["size_in"] == 3.0)
    assert sized["radius"] == pytest.approx(3.0 * 0.0254 / 2)
    assert by_name[sized["parts"][0]]["radius"] == pytest.approx(3.0 * 0.0254 / 2, abs=1e-6)
    thin = next(r for r in fixture_layout.pipes if r["size_in"] == 1.0)
    assert thin["radius"] == pytest.approx(0.0127)
    nodes = [_n("V1", "Component", "ball_valve", bbox=_at(0.2, 0.5)), _n("V2", "Component", "ball_valve", bbox=_at(0.6, 0.5))]
    lay = pid_layout.layout(_mini(nodes, flows=[("V1", "V2")]), _kit())
    assert lay.pipes[0]["size_in"] is None and lay.pipes[0]["radius"] == pid_layout.DEFAULT_PIPE_RADIUS_M


def test_offpage_run_routed_high(fixture_layout):
    off = next(r for r in fixture_layout.pipes if r["run_id"].startswith("OFFPAGE:"))
    heights = {leg["start"][1] for leg in off["legs"] if leg["axis"] == "x"}
    assert heights == {2.0}  # twice the default pipe elevation
    normal = _route_for(fixture_layout, "TK-101", "P01.V1")
    assert all(leg["start"][1] <= 1.0 + 1e-9 for leg in normal["legs"] if leg["axis"] == "x")
    lay = pid_layout.layout(_topo(_fixture_data()), _kit(), pipe_elevation_m=1.5)
    off = next(r for r in lay.pipes if r["run_id"].startswith("OFFPAGE:"))
    assert {leg["start"][1] for leg in off["legs"] if leg["axis"] == "x"} == {3.0}


def test_open_ended_runs_are_listed_not_routed():
    nodes = [_n("A", bbox=_at(0.5, 0.5))]
    seg = {"id": "S.1", "type": "PipeSegment", "label": "seg", "sheets": ["S1"], "attributes": {}}
    topo = _mini(nodes + [seg], extra_edges=[("FLOWS_TO", "A", "S.1")])
    lay = pid_layout.layout(topo, _kit())
    assert lay.pipes == [] and lay.unrouted == [r["id"] for r in topo.runs] and lay.unrouted


# ------------------------------------------------------------------ reports


def test_logic_only_and_unmapped_are_reported(fixture_layout):
    assert {x["id"] for x in fixture_layout.logic_only} == {"LIC-101", "FIC-105", "TIC-106"}
    assert not {"LIC-101", "FIC-105", "TIC-106"} & set(fixture_layout.nodes)
    nodes = [_n("X1", "Equipment", "flux_capacitor", bbox=_at(0.5, 0.5))]
    lay = pid_layout.layout(_mini(nodes), _kit())
    assert [u["node_id"] for u in lay.unmapped] == ["X1"]
    assert lay.nodes["X1"]["family"] == "placeholder"


def test_node_entries_carry_the_documented_keys(fixture_layout):
    for nid, entry in fixture_layout.nodes.items():
        assert set(entry) == {"visual", "family", "placement", "at", "footprint", "size_source"}, nid
        assert len(entry["at"]) == 3 and len(entry["footprint"]) == 3
    assert fixture_layout.nodes["TK-101"]["size_source"] == "attributes"
    assert fixture_layout.nodes["P-101"]["size_source"] == "default"
    assert fixture_layout.nodes["TK-101"]["family"] == "vessel"
    assert fixture_layout.nodes["FT-105"]["family"] == "inline_instrument"


def test_bounds_cover_every_node(fixture_layout):
    lo, hi = fixture_layout.bounds["min"], fixture_layout.bounds["max"]
    for v in fixture_layout.nodes.values():
        assert lo[0] <= v["at"][0] - v["footprint"][0] / 2 + 1e-6 and hi[0] >= v["at"][0] + v["footprint"][0] / 2 - 1e-6
        assert lo[2] <= v["at"][2] - v["footprint"][1] / 2 + 1e-6 and hi[2] >= v["at"][2] + v["footprint"][1] / 2 - 1e-6
    assert lo[1] <= 0.0 <= hi[1]


def test_bad_parameters_are_refused():
    topo = _topo(_fixture_data())
    for kw in ({"sheet_width_m": 0}, {"sheet_aspect": -1}, {"sheet_gap_m": -1}, {"pipe_elevation_m": 0},
               {"sheet_width_m": float("nan")}):
        with pytest.raises(E3DError) as err:
            pid_layout.layout(topo, _kit(), **kw)
        assert err.value.code == "invalid_value"


# ------------------------------------------------------------------ parts list


def test_parts_list_passes_e3d_build_check(fixture_layout):
    out = pid_layout.parts_list(fixture_layout)
    result = build.check(out)
    assert result["problems"] == [] and result["status"] == "ok"
    assert out["origin"] == [0, 0, 0]
    assert set(out) == {"group", "origin", "materials", "parts"}
    assert result["parts"] == len(out["parts"]) > 50
    kinds = {p["kind"] for p in out["parts"]}
    assert {"box", "cylinder", "sphere", "text"} <= kinds
    assert "pid_vessel" in out["materials"] and pid_layout.PIPE_MATERIAL in out["materials"]


def test_plan_is_deterministic():
    runs = []
    for _ in range(2):
        lay = pid_layout.layout(_topo(_fixture_data()), _kit())
        runs.append(json.dumps({"layout": lay.to_dict(), "parts": pid_layout.parts_list(lay)}, sort_keys=False))
    assert runs[0] == runs[1]
    assert "TK-101" in runs[0]


def test_group_name_is_valid_for_e3d_build(fixture_layout):
    out = pid_layout.parts_list(fixture_layout)
    assert out["group"] == "PID_synthetic_unit"
    assert out["group"] == pid_layout.default_group(fixture_layout)
    for plant_id in ("my plant--x.1", "a__b", "9lives", "", "  ", "ünï"):
        lay = copy.copy(fixture_layout)
        lay.plant_id = plant_id
        g = pid_layout.default_group(lay)
        assert g.startswith("PID_") and "__" not in g, (plant_id, g)
        assert parts_mod._GROUP_RE.match(g), (plant_id, g)
        assert build.check({**out, "group": g})["problems"] == []


def test_explicit_group_is_used_and_checked(fixture_layout):
    assert pid_layout.parts_list(fixture_layout, "Cell")["group"] == "Cell"
    for bad in ("a__b", "1abc", "has space", "E3D_BuildKit_x"):
        with pytest.raises(E3DError) as err:
            pid_layout.parts_list(fixture_layout, bad)
        assert err.value.code == "invalid_value"


def test_parts_list_does_not_alias_the_layout(fixture_layout):
    out = pid_layout.parts_list(fixture_layout)
    out["parts"][0]["name"] = "changed"
    out["materials"].clear()
    again = pid_layout.parts_list(fixture_layout)
    assert again["parts"][0]["name"] != "changed" and again["materials"]


def test_parts_list_over_the_limit_is_a_problem_not_a_truncation():
    class Big(StubSource):
        def parts(self, node, name, at):
            return [{"kind": "box", "name": name if i == 0 else f"{name}_{i}", "at": list(at), "size": [1, 1, 1],
                     "material": "stub_mat"} for i in range(parts_mod.MAX_PARTS // 2 + 1)]

    nodes = [_n("A", bbox=_at(0.2, 0.5)), _n("B", bbox=_at(0.6, 0.5))]
    lay = pid_layout.layout(_mini(nodes), Big())
    with pytest.raises(E3DError) as err:
        pid_layout.parts_list(lay)
    assert err.value.code == "invalid_value"
    assert str(parts_mod.MAX_PARTS) in str(err.value)
    assert err.value.state["problems"]


def test_stub_source_parts_are_used():
    nodes = [_n("A", "Equipment", "tank", bbox=_at(0.2, 0.5)), _n("B", "Equipment", "tank", bbox=_at(0.6, 0.5))]
    lay = pid_layout.layout(_mini(nodes, flows=[("A", "B")]), StubSource())
    out = pid_layout.parts_list(lay)
    boxes = [p for p in out["parts"] if p["kind"] == "box"]
    assert [p["name"] for p in boxes] == ["A", "B"]
    assert boxes[0]["at"] == pytest.approx([0.2 * WIDTH, 0.5, 0.5 * DEPTH])
    assert "stub_mat" in out["materials"]
    route = lay.pipes[0]
    assert route["legs"][0]["start"] == pytest.approx([0.2 * WIDTH + 0.5, 1.0, 0.5 * DEPTH])  # the stub's out port
    assert route["legs"][-1]["end"] == pytest.approx([0.6 * WIDTH - 0.5, 1.0, 0.5 * DEPTH])
    assert build.check(out)["problems"] == []


def test_a_source_without_materials_or_size_source_still_works():
    class Bare(StubSource):
        materials = None  # type: ignore[assignment]

    lay = pid_layout.layout(_mini([_n("A", bbox=_at(0.5, 0.5))]), Bare())
    assert lay.nodes["A"]["size_source"] == "default"
    out = pid_layout.parts_list(lay)
    assert pid_layout.PIPE_MATERIAL in out["materials"]


def test_layout_needs_a_topology_from_a_graph():
    with pytest.raises(E3DError) as err:
        pid_layout.layout(pid_graph.Topology(), _kit())
    assert err.value.code == "invalid_value"


def test_topology_still_compares_and_prints_without_the_graph():
    topo = _topo(_fixture_data())
    assert topo.graph is not None
    assert "graph=" not in repr(topo)
    assert math.isfinite(len(topo.flow_order))
