"""service.pid_graph: graph import/validation (load) and process topology (topology)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_graph  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "pid"
SCRATCH = Path(__file__).resolve().parents[2] / "scratch" / "0018"


def _raw() -> dict:
    return json.loads((FIXTURES / "synthetic_unit.graph.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def graph():
    g, problems, _warnings = pid_graph.load(_raw())
    assert problems == []
    return g


@pytest.fixture(scope="module")
def topo(graph):
    return pid_graph.topology(graph)


def _mini(nodes=None, edges=None, **extra) -> dict:
    d = {"generator": "t", "generated_at": "2026-01-01T00:00:00+00:00", "plant": {"id": "p"},
         "nodes": nodes if nodes is not None else [], "edges": edges if edges is not None else []}
    d.update(extra)
    return d


def _n(id, type="Equipment", label=None, **kw) -> dict:
    d = {"id": id, "type": type, "label": label or id}
    d.update(kw)
    return d


def _e(id, source, target, type="FLOWS_TO", **kw) -> dict:
    d = {"id": id, "source": source, "target": target, "type": type}
    d.update(kw)
    return d


# ---------------------------------------------------------------- fixtures


def test_fixtures_are_byte_for_byte_copies_with_underscore_names():
    for suffix in ("graph.json", "plc_tags.csv", "tagmap.csv"):
        copy_ = FIXTURES / f"synthetic_unit.{suffix}"
        assert copy_.is_file()
        staged = SCRATCH / f"synthetic-unit.{suffix}"
        if staged.is_file():  # scratch may be cleaned up later
            assert copy_.read_bytes() == staged.read_bytes()


def test_fixture_readme_has_provenance_and_no_local_paths():
    text = (FIXTURES / "README.md").read_text(encoding="utf-8")
    assert "MIT" in text and "pid-to-kg" in text and "invented" in text
    assert "/project" not in text and "scratch" not in text and "/home/" not in text and "/opt/" not in text


# ---------------------------------------------------------------- load: happy path


def test_fixture_loads_clean():
    g, problems, warnings = pid_graph.load(_raw())
    assert g is not None and problems == [] and warnings == []
    assert g.plant["id"] == "synthetic-unit"
    assert len(g.nodes) == 52 and len(g.edges) == 75
    assert g.node("TK-101")["type"] == "Equipment"
    assert g.node("nope") is None


def test_missing_schema_version_means_1_0():
    d = _raw()
    del d["schema_version"]
    g, problems, _ = pid_graph.load(d)
    assert g is not None and problems == []


def test_minimal_graph_loads():
    g, problems, warnings = pid_graph.load(_mini())
    assert g is not None and problems == [] and warnings == []


# ---------------------------------------------------------------- load: problems


@pytest.mark.parametrize("bad", [[], "x", 3, None])
def test_not_an_object(bad):
    g, problems, _ = pid_graph.load(bad)
    assert g is None and len(problems) == 1 and "object" in problems[0]


def test_every_missing_required_key_is_a_problem_and_all_are_collected():
    g, problems, _ = pid_graph.load({})
    assert g is None
    for key in ("generator", "generated_at", "plant", "nodes", "edges"):
        assert any(key in p for p in problems), key
    assert len(problems) == 5


@pytest.mark.parametrize("version", ["2.0", "0.9", 2, "x", "2"])
def test_schema_major_not_1_refuses(version):
    g, problems, _ = pid_graph.load(_mini(schema_version=version))
    assert g is None and any("schema" in p for p in problems)


@pytest.mark.parametrize("version", ["1.0", "1.7", 1, 1.0, "1"])
def test_schema_major_1_accepted(version):
    g, problems, _ = pid_graph.load(_mini(schema_version=version))
    assert g is not None and problems == []


def test_bad_node_fields_are_all_collected():
    nodes = [_n("ok"), {"type": "Equipment", "label": "a"}, _n(""), _n(5), {"id": "b", "label": "b"},
             {"id": "c", "type": 4, "label": "c"}, {"id": "d", "type": "Equipment"},
             {"id": "e", "type": "Equipment", "label": ""}, "notadict"]
    g, problems, _ = pid_graph.load(_mini(nodes=nodes))
    assert g is None
    assert len(problems) >= 8
    assert any("nodes[1]" in p and "id" in p for p in problems)
    assert any("nodes[4]" in p and "type" in p for p in problems)
    assert any("nodes[6]" in p and "label" in p for p in problems)
    assert any("nodes[8]" in p for p in problems)


def test_duplicate_node_id():
    g, problems, _ = pid_graph.load(_mini(nodes=[_n("A"), _n("A")]))
    assert g is None and any("duplicate" in p and "A" in p for p in problems)


def test_bad_edge_fields_and_dangling_endpoints_collected_together():
    nodes = [_n("A"), _n("B")]
    edges = [_e("", "A", "B"), _e("e2", "", "B"), _e("e3", "A", 7), _e("e4", "A", "B", type=""),
             _e("e5", "A", "GHOST"), _e("e6", "GHOST", "B"), "x"]
    g, problems, _ = pid_graph.load(_mini(nodes=nodes, edges=edges))
    assert g is None
    assert any("edges[0]" in p and "id" in p for p in problems)
    assert any("edges[1]" in p and "source" in p for p in problems)
    assert any("edges[2]" in p and "target" in p for p in problems)
    assert any("edges[3]" in p and "type" in p for p in problems)
    assert any("e5" in p and "GHOST" in p for p in problems)
    assert any("e6" in p and "GHOST" in p for p in problems)
    assert any("edges[6]" in p for p in problems)


def test_problems_across_sections_are_all_reported():
    d = _mini(nodes=[_n("A"), _n("A")], edges=[_e("e1", "A", "Z")], schema_version="3.0")
    del d["generator"]
    g, problems, _ = pid_graph.load(d)
    assert g is None and len(problems) == 4


def test_nodes_and_edges_must_be_lists():
    g, problems, _ = pid_graph.load(_mini(nodes={}, edges="x"))
    assert g is None and len(problems) == 2


def test_warnings_are_still_returned_when_refused():
    g, problems, warnings = pid_graph.load(_mini(nodes=[_n("A"), _n("A")], extra_key=1))
    assert g is None and problems and any("extra_key" in w for w in warnings)


# ---------------------------------------------------------------- load: warnings


def test_unknown_top_level_keys_warn_and_are_kept():
    g, problems, warnings = pid_graph.load(_mini(zeta=1, alpha=2))
    assert g is not None and problems == []
    assert len(warnings) == 2 and "alpha" in warnings[0] and "zeta" in warnings[1]


def test_unknown_node_and_edge_types_warn_and_are_kept():
    d = _mini(nodes=[_n("A", type="Gizmo"), _n("B")], edges=[_e("e1", "A", "B", type="WIBBLES")])
    g, problems, warnings = pid_graph.load(d)
    assert g is not None and problems == []
    assert any("Gizmo" in w for w in warnings) and any("WIBBLES" in w for w in warnings)
    assert g.node("A") is not None and len(g.edges) == 1


def test_graph_qa_issues_error_and_warning_only():
    issues = [{"severity": "error", "message": "bad thing"}, {"severity": "warning", "message": "meh"},
              {"severity": "info", "message": "fyi"}]
    g, problems, warnings = pid_graph.load(_mini(issues=issues))
    assert g is not None and problems == []
    assert len(warnings) == 2
    assert all(w.startswith("graph QA:") for w in warnings)
    assert "bad thing" in warnings[0] and "meh" in warnings[1]


def test_low_confidence_nodes_warn():
    d = _mini(nodes=[_n("A", confidence=0.49), _n("B", confidence=0.5), _n("C", confidence=1.0), _n("D")])
    g, problems, warnings = pid_graph.load(d)
    assert g is not None and problems == []
    assert len(warnings) == 1 and "A" in warnings[0] and "confidence" in warnings[0]


def test_load_does_not_mutate_input():
    d = _raw()
    before = copy.deepcopy(d)
    pid_graph.load(d)
    assert d == before


# ---------------------------------------------------------------- size_in


@pytest.mark.parametrize("line,size", [('3"-PF-102', 3.0), ('1"-CD-105', 1.0), ('1-1/2"-PF-1', 1.5),
                                       ('1/2"-AIR-2', 0.5), ('2.5"-X-1', 2.5), ("PF-102", None), ("", None),
                                       (None, None)])
def test_parse_size_in(line, size):
    assert pid_graph.parse_size_in(line) == size


# ---------------------------------------------------------------- topology on the fixture


def test_items_cover_process_types_and_inline_instruments(topo):
    ids = {i["id"] for i in topo.items}
    assert {"TK-101", "P-101", "E-101", "AG-101", "TK-102"} <= ids  # equipment
    assert {"P01.V1", "P01.STR1", "XV-103", "P01.V2", "FV-105", "TV-107", "HV-109"} <= ids  # components
    assert {"FT-105", "TT-106"} <= ids  # in-line instruments
    assert {"BOUNDARY:RAW FEED", "BOUNDARY:TO FILLING", "P01.OPC1", "P02.OPC1"} <= ids
    assert len(ids) == 5 + 7 + 2 + 4 + 2
    assert not any(i["type"] in ("PipeSegment", "Sheet", "Plant", "ControlLoop") for i in topo.items)
    assert not ({"LT-101", "LIC-101", "PT-104", "TI-110", "LT-108", "LSL-102"} & ids)


def test_pipe_runs_collapse_segment_chains(topo):
    by_pair = {(r["from"], r["to"]): r for r in topo.runs}
    r = by_pair[("TK-101", "P01.V1")]
    assert r["segments"] == ["P01.L2.1"] and r["line_number"] == '3"-PF-102' and r["size_in"] == 3.0
    assert set(r) >= {"id", "from", "to", "segments", "line_number", "size_in"}
    assert by_pair[("BOUNDARY:RAW FEED", "XV-103")]["segments"] == ["P01.L1.1"]
    assert by_pair[("XV-103", "TK-101")]["segments"] == ["P01.L1.2"]
    assert by_pair[("BOUNDARY:LP STEAM", "TV-107")]["size_in"] == 2.0
    assert by_pair[("E-101", "BOUNDARY:CONDENSATE RETURN")]["size_in"] == 1.0
    assert by_pair[("P01.V2", "FT-105")]["segments"] == ["P01.L2.5"]
    assert len([r for r in topo.runs if not r.get("off_page")]) == 17  # 34 on-sheet FLOWS_TO edges - 17 segments
    assert all(isinstance(r["id"], str) for r in topo.runs)
    assert len({r["id"] for r in topo.runs}) == len(topo.runs)


def test_every_pipe_segment_is_in_exactly_one_run(topo, graph):
    seen = [s for r in topo.runs for s in r["segments"]]
    segs = [n["id"] for n in graph.nodes if n["type"] == "PipeSegment"]
    assert sorted(seen) == sorted(segs)


def test_off_page_pair_forms_one_run(topo):
    off = [r for r in topo.runs if r.get("off_page")]
    assert len(off) == 1
    assert (off[0]["from"], off[0]["to"]) == ("P01.OPC1", "P02.OPC1")
    assert off[0]["segments"] == [] and off[0]["line_number"] == '3"-PF-103' and off[0]["size_in"] == 3.0
    assert topo.unpaired_connectors == []
    # the raw FLOWS_TO edge between the connectors does not produce a second run
    assert len([r for r in topo.runs if {r["from"], r["to"]} == {"P01.OPC1", "P02.OPC1"}]) == 1


def test_attachments_for_instruments_and_mounted_equipment(topo):
    att = {(a["id"], a["target"]): a for a in topo.attachments}
    assert att[("LT-101", "TK-101")]["target_kind"] == "item"
    assert att[("LSL-102", "TK-101")]["kind"] == "instrument"
    assert att[("LT-108", "TK-102")]["target_kind"] == "item"
    assert att[("TI-110", "TK-102")]["target_kind"] == "item"
    pt = [a for a in topo.attachments if a["id"] == "PT-104"]
    assert len(pt) == 1 and pt[0]["target_kind"] == "run"
    run = next(r for r in topo.runs if r["id"] == pt[0]["target"])
    assert run["segments"] == ["P01.L2.5"]
    ag = att[("AG-101", "TK-101")]
    assert ag["kind"] == "mounted" and ag["target_kind"] == "item"
    # in-line instruments and logic-only ones are not attached
    assert not {"FT-105", "TT-106", "LIC-101", "FIC-105", "TIC-106"} & {a["id"] for a in topo.attachments}
    assert len(topo.attachments) == 6


def test_logic_only_instruments(topo):
    assert sorted(i["id"] for i in topo.logic_only) == ["FIC-105", "LIC-101", "TIC-106"]
    assert all(i["location"] == "plc" for i in topo.logic_only)


def test_flow_order_is_deterministic_and_sources_first(graph, topo):
    order = topo.flow_order
    assert sorted(order) == sorted(i["id"] for i in topo.items)
    assert pid_graph.topology(graph).flow_order == order
    pos = {i: n for n, i in enumerate(order)}
    assert pos["BOUNDARY:LP STEAM"] < pos["BOUNDARY:RAW FEED"] < min(
        v for k, v in pos.items() if not k.startswith("BOUNDARY:LP") and k != "BOUNDARY:RAW FEED")
    for r in topo.runs:
        if r["from"] and r["to"]:
            assert pos[r["from"]] < pos[r["to"]], r
    assert [i["id"] for i in topo.items] == order


def test_control_loops_pass_through(topo):
    loops = {l["id"]: l for l in topo.loops}
    assert set(loops) == {"LOOP:F-105", "LOOP:L-101", "LOOP:L-102", "LOOP:T-106"}
    f = loops["LOOP:F-105"]
    assert f["sensors"] == ["FT-105"] and f["controllers"] == ["FIC-105"] and f["final_elements"] == ["FV-105"]
    assert loops["LOOP:L-102"]["controllers"] == []
    assert loops["LOOP:L-102"]["loop_type"] == "interlock"


# ---------------------------------------------------------------- topology on small graphs


def _topo(nodes, edges):
    g, problems, _ = pid_graph.load(_mini(nodes=nodes, edges=edges))
    assert problems == []
    return pid_graph.topology(g)


def test_cycle_is_broken_by_node_id():
    nodes = [_n("C"), _n("A"), _n("B")]
    edges = [_e("1", "A", "B"), _e("2", "B", "C"), _e("3", "C", "A")]
    assert _topo(nodes, edges).flow_order == ["A", "B", "C"]
    edges = [_e("1", "C", "B"), _e("2", "B", "A"), _e("3", "A", "C")]
    assert _topo(nodes, edges).flow_order == ["A", "C", "B"]


def test_source_boundary_goes_first_even_with_incoming_edge_and_low_ids_elsewhere():
    nodes = [_n("A"), _n("Z", "Boundary", attributes={"direction": "source"}), _n("B")]
    edges = [_e("1", "A", "B"), _e("2", "B", "Z")]
    assert _topo(nodes, edges).flow_order[0] == "Z"


def test_ties_broken_by_id():
    nodes = [_n("S2"), _n("S1"), _n("T")]
    edges = [_e("1", "S2", "T"), _e("2", "S1", "T")]
    assert _topo(nodes, edges).flow_order == ["S1", "S2", "T"]


def test_direct_item_to_item_run_and_branching_segments():
    nodes = [_n("A"), _n("B"), _n("C"), _n("D"), _n("s1", "PipeSegment", attributes={"line_number": '2"-X-1'}),
             _n("s2", "PipeSegment"), _n("s3", "PipeSegment")]
    edges = [_e("e1", "A", "B", attributes={"line_number": '4"-Y-2'}),
             _e("e2", "B", "s1"), _e("e3", "s1", "s2"), _e("e4", "s1", "s3"),
             _e("e5", "s2", "C"), _e("e6", "s3", "D")]
    t = _topo(nodes, edges)
    runs = {(r["from"], r["to"]): r for r in t.runs}
    assert runs[("A", "B")]["segments"] == [] and runs[("A", "B")]["size_in"] == 4.0
    assert runs[("B", "C")]["segments"] == ["s1", "s2"] and runs[("B", "C")]["size_in"] == 2.0
    assert runs[("B", "D")]["segments"] == ["s1", "s3"]
    assert len({r["id"] for r in t.runs}) == 3


def test_unpaired_connectors():
    nodes = [_n("O1", "OffPageConnector", attributes={"linked_to": "O2"}), _n("O2", "OffPageConnector"),
             _n("O3", "OffPageConnector"), _n("O4", "OffPageConnector", attributes={"linked_to": "GHOST"}),
             _n("X5", attributes={})]
    t = _topo(nodes, [])
    assert [r for r in t.runs if r.get("off_page")][0]["from"] == "O1"
    assert t.unpaired_connectors == ["O3", "O4"]


def test_mutual_linked_to_forms_one_pair_and_direction_orders_it():
    nodes = [_n("A", "OffPageConnector", attributes={"linked_to": "B", "direction": "in"}),
             _n("B", "OffPageConnector", attributes={"linked_to": "A", "direction": "out"})]
    t = _topo(nodes, [])
    off = [r for r in t.runs if r.get("off_page")]
    assert len(off) == 1 and (off[0]["from"], off[0]["to"]) == ("B", "A")


def test_part_of_edge_and_attribute_both_attach_once():
    nodes = [_n("T"), _n("AG1", attributes={"part_of": "T"}), _n("AG2"), _n("AG3", attributes={"part_of": "T"})]
    edges = [_e("1", "AG1", "T", type="PART_OF"), _e("2", "AG2", "T", type="PART_OF")]
    t = _topo(nodes, edges)
    mounted = sorted(a["id"] for a in t.attachments if a["kind"] == "mounted")
    assert mounted == ["AG1", "AG2", "AG3"]


def test_instrument_measuring_a_pipe_segment_attaches_to_its_run():
    nodes = [_n("A"), _n("B"), _n("s1", "PipeSegment"), _n("PI-1", "Instrument", attributes={"location": "field"})]
    edges = [_e("1", "A", "s1"), _e("2", "s1", "B"), _e("3", "PI-1", "s1", type="MEASURES")]
    t = _topo(nodes, edges)
    (a,) = t.attachments
    assert a["target_kind"] == "run" and a["target"] == t.runs[0]["id"]


@pytest.mark.parametrize("loc", ["dcs", "plc", "scada", "sis", "computer", "main_panel", "behind_panel",
                                 "PLC", "Main Panel"])
def test_logic_only_locations(loc):
    t = _topo([_n("C", "Instrument", attributes={"location": loc})], [])
    assert [i["id"] for i in t.logic_only] == ["C"] and t.attachments == []


def test_field_instrument_is_not_logic_only_and_inline_logic_location_is_a_process_item():
    nodes = [_n("A"), _n("B"), _n("F", "Instrument", attributes={"location": "field"}),
             _n("L", "Instrument", attributes={"location": "plc"})]
    edges = [_e("1", "A", "F"), _e("2", "F", "B"), _e("3", "B", "L")]
    t = _topo(nodes, edges)
    assert t.logic_only == []
    assert {"F", "L"} <= {i["id"] for i in t.items}


def test_unattached_instrument_is_reported_not_dropped():
    t = _topo([_n("PI", "Instrument", attributes={"location": "field"})], [])
    assert t.attachments == [] and t.logic_only == [] and t.unattached == ["PI"]


def test_empty_graph_topology():
    t = _topo([], [])
    assert t.items == [] and t.runs == [] and t.flow_order == [] and t.loops == []
