"""service.pid_tags: tag map, naming rules, bind plan and unmatched report (PRD 0018 task 4)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_graph, pid_layout, pid_parts, pid_tags  # noqa: E402
from service.errors import E3DError  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "pid"
PLC_CSV = (FIXTURES / "synthetic_unit.plc_tags.csv").read_text(encoding="utf-8")
MAP_CSV = (FIXTURES / "synthetic_unit.tagmap.csv").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def topo() -> pid_graph.Topology:
    data = json.loads((FIXTURES / "synthetic_unit.graph.json").read_text(encoding="utf-8"))
    graph, problems, _ = pid_graph.load(data)
    assert problems == [], problems
    return pid_graph.topology(graph)


@pytest.fixture(scope="module")
def kit() -> pid_parts.PrimitiveKit:
    return pid_parts.get("primitive")  # type: ignore[return-value]


@pytest.fixture(scope="module")
def lay(topo: pid_graph.Topology, kit: pid_parts.PrimitiveKit) -> pid_layout.Layout:
    return pid_layout.layout(topo, kit)


def _run(topo, lay, kit, plc: Any = PLC_CSV, tagmap: Any = MAP_CSV) -> Dict[str, Any]:
    result, problems = pid_tags.bind_from_inputs(topo, lay, kit, plc, tagmap)
    assert problems == [], problems
    assert result is not None
    return result


@pytest.fixture(scope="module")
def res(topo, lay, kit) -> Dict[str, Any]:
    return _run(topo, lay, kit)


def _entry(rows: List[Dict[str, Any]], pid_tag: str, signal: str) -> Optional[Dict[str, Any]]:
    return next((r for r in rows if r.get("pid_tag") == pid_tag and r.get("signal") == signal), None)


def _plc(*rows: str) -> str:
    return "name,data_type\n" + "\n".join(rows) + "\n"


# ------------------------------------------------------------------ parsing


def test_signal_vocabulary_matches_the_primitive_kit():
    assert set(pid_tags.SIGNAL_DIRECTION) == set(pid_parts.SIGNAL_PROPERTIES)


def test_parse_plc_tags_csv_and_objects():
    rows, problems = pid_tags.parse_plc_tags(PLC_CSV)
    assert problems == []
    assert rows[0] == {"name": "LT_101_PV", "data_type": "REAL"}
    assert len(rows) == 17
    rows2, problems2 = pid_tags.parse_plc_tags([{"name": "A", "data_type": "bool", "x": 1}])
    assert problems2 == [] and rows2 == [{"name": "A", "data_type": "BOOL"}]


def test_parse_plc_tags_problems_name_the_row():
    _, problems = pid_tags.parse_plc_tags("name,type\nA,BOOL\n")
    assert any("data_type" in p for p in problems)
    _, problems = pid_tags.parse_plc_tags([{"name": "A", "data_type": "BOOL"}, {"data_type": "BOOL"}])
    assert any("row 2" in p and "name" in p for p in problems)


def test_parse_tagmap_fixture():
    rows, problems = pid_tags.parse_tagmap(MAP_CSV)
    assert problems == []
    assert rows[0] == {"pid_tag": "TT-106", "plc_tag": "TT_106_PV", "signal": "pv", "data_type": "REAL",
                       "direction": "to_plc", "eng_lo": 0.0, "eng_hi": 150.0, "units": "degC"}


def test_parse_tagmap_only_three_columns_required():
    rows, problems = pid_tags.parse_tagmap("pid_tag,plc_tag,signal\nTT-106,X,pv\n")
    assert problems == []
    assert rows[0]["direction"] is None and rows[0]["eng_lo"] is None and rows[0]["units"] is None


def test_bad_tagmap_header_is_a_problem():
    _, problems = pid_tags.parse_tagmap("pid_tag,signal\nTT-106,pv\n")
    assert problems and any("plc_tag" in p for p in problems)
    _, problems = pid_tags.parse_tagmap("pid_tag,plc_tag,signal,colour\nTT-106,X,pv,red\n")
    assert problems and any("colour" in p for p in problems)


def test_unknown_signal_and_contradicting_direction_name_the_row():
    _, problems = pid_tags.parse_tagmap("pid_tag,plc_tag,signal,direction\nA-1,X,pv,to_plc\nB-2,Y,flux,\nC-3,Z,pv,from_plc\n")
    assert len(problems) == 2
    assert "row 2" in problems[0] and "B-2" in problems[0] and "flux" in problems[0]
    assert "row 3" in problems[1] and "C-3" in problems[1] and "direction" in problems[1]


def test_direction_accepts_access_names():
    rows, problems = pid_tags.parse_tagmap([{"pid_tag": "A", "plc_tag": "X", "signal": "cmd",
                                             "direction": "read_from_plc"}])
    assert problems == [] and rows[0]["direction"] == "from_plc"


def test_bad_engineering_range_is_a_problem():
    _, problems = pid_tags.parse_tagmap("pid_tag,plc_tag,signal,eng_lo\nA,X,pv,low\n")
    assert problems and "eng_lo" in problems[0] and "row 1" in problems[0]


# ------------------------------------------------------------------ matching


def test_tagmap_row_wins_and_supersedes_auto_match(res):
    e = _entry(res["plan"], "TV-107", "out")
    assert e["plc_tag"] == "STEAM_VLV_OUT" and e["rule"] == "tagmap"
    sup = next(u for u in res["unmatched_plc"] if u["plc_tag"] == "TV107_CV")
    assert sup["reason"] == "superseded_by_tagmap"
    assert sup["pid_tag"] == "TV-107" and sup["signal"] == "out"
    assert not any(c["plc_tag"] == "TV107_CV" for c in res["plan"])


def test_tagmap_row_that_equals_the_auto_match_is_still_tagmap(res):
    e = _entry(res["plan"], "TT-106", "pv")
    assert e["plc_tag"] == "TT_106_PV" and e["rule"] == "tagmap"
    assert not any(u["plc_tag"] == "TT_106_PV" for u in res["unmatched_plc"])


def test_exact_match(res):
    e = _entry(res["plan"], "LSL-102", "sw")
    assert e["plc_tag"] == "LSL102" and e["rule"] == "exact"
    assert _entry(res["plan"], "FT-105", "pv")["rule"] == "exact"


def test_suffix_match(res):
    e = _entry(res["plan"], "LT-101", "pv")
    assert (e["plc_tag"], e["rule"]) == ("LT_101_PV", "suffix:PV")
    got = {s: _entry(res["plan"], "XV-103", s) for s in ("cmd", "open_fb", "closed_fb")}
    assert {s: (g["plc_tag"], g["rule"]) for s, g in got.items()} == {
        "cmd": ("XV_103_CMD", "suffix:CMD"), "open_fb": ("XV_103_ZSO", "suffix:ZSO"),
        "closed_fb": ("XV_103_ZSC", "suffix:ZSC")}
    assert _entry(res["plan"], "FV-105", "out")["rule"] == "suffix:OUT"


def test_pump_run_and_feedback(res):
    assert _entry(res["plan"], "P-101", "run")["plc_tag"] == "P_101_RUN"
    assert _entry(res["plan"], "P-101", "run_fb")["plc_tag"] == "P_101_RUN_FB"
    # a motor-driven pump has no optional speed signal at all
    assert _entry(res["plan"], "P-101", "speed") is None
    assert res["summary"]["optional_unmatched"] == 0


def test_ambiguous_pair_not_planned(res):
    amb = [a for a in res["ambiguous"] if a["pid_tag"] == "LT-108"]
    assert len(amb) == 1 and amb[0]["signal"] == "pv"
    assert sorted(c["plc_tag"] for c in amb[0]["candidates"]) == ["LT108PV", "LT_108_PV"]
    assert _entry(res["plan"], "LT-108", "pv") is None
    assert not any(u["plc_tag"] in ("LT108PV", "LT_108_PV") for u in res["unmatched_plc"])


def test_missing_required_signal_is_unmatched_pid(res):
    assert [(u["pid_tag"], u["signal"]) for u in res["unmatched_pid"]] == [("PT-104", "pv")]


def test_type_mismatch_not_planned(res):
    tm = [t for t in res["type_mismatch"] if t["pid_tag"] == "AG-101"]
    assert len(tm) == 1
    assert (tm[0]["signal"], tm[0]["plc_tag"], tm[0]["data_type"], tm[0]["expected"]) == ("run", "AG_101_RUN", "DINT", "BOOL")
    assert _entry(res["plan"], "AG-101", "run") is None
    assert _entry(res["unmatched_pid"], "AG-101", "run") is None


def test_type_mismatch_applies_to_tagmap_rows(topo, lay, kit):
    r = _run(topo, lay, kit, tagmap="pid_tag,plc_tag,signal\nTT-106,SPARE_01,pv\n")
    assert [(t["pid_tag"], t["plc_tag"], t["expected"]) for t in r["type_mismatch"] if t["pid_tag"] == "TT-106"] == [
        ("TT-106", "SPARE_01", "REAL")]
    assert _entry(r["plan"], "TT-106", "pv") is None


def test_unused_plc_tags_listed(res):
    unused = {u["plc_tag"]: u["reason"] for u in res["unmatched_plc"]}
    assert unused == {"TV107_CV": "superseded_by_tagmap", "SPARE_01": "unused", "LIC_101_SP": "unused"}


def test_conflict_when_one_tag_claimed_twice(topo, lay, kit):
    tm = "pid_tag,plc_tag,signal\nLT-101,SHARED_PV,pv\nFT-105,SHARED_PV,pv\n"
    r = _run(topo, lay, kit, plc=PLC_CSV + "SHARED_PV,REAL,both\n", tagmap=tm)
    assert len(r["conflicts"]) == 1
    c = r["conflicts"][0]
    assert c["plc_tag"] == "SHARED_PV"
    assert sorted(x["pid_tag"] for x in c["claims"]) == ["FT-105", "LT-101"]
    assert _entry(r["plan"], "LT-101", "pv") is None and _entry(r["plan"], "FT-105", "pv") is None
    assert not any(u["plc_tag"] == "SHARED_PV" for u in r["unmatched_plc"])


def test_two_tagmap_rows_for_one_pair_are_ambiguous(topo, lay, kit):
    tm = "pid_tag,plc_tag,signal\nLT-101,LT_101_PV,pv\nLT-101,LT108PV,pv\n"
    r = _run(topo, lay, kit, tagmap=tm)
    assert [a["pid_tag"] for a in r["ambiguous"] if a["signal"] == "pv" and a["pid_tag"] == "LT-101"] == ["LT-101"]


def test_tagmap_row_naming_a_tag_absent_from_the_controller_list(topo, lay, kit):
    r = _run(topo, lay, kit, tagmap="pid_tag,plc_tag,signal\nPT-104,NOPE,pv\nZZ-999,LT_101_PV,pv\nTK-101,X,pv\n")
    assert _entry(r["plan"], "PT-104", "pv") is None
    pt = _entry(r["unmatched_pid"], "PT-104", "pv")
    assert pt["reason"] == "tagmap_plc_tag_not_in_controller_list"
    reasons = {(u["pid_tag"], u["reason"]) for u in r["tagmap_unused"]}
    assert ("ZZ-999", "no_such_node") in reasons and ("TK-101", "signal_not_applicable") in reasons
    # LT_101_PV was named by a row that bound nothing; the auto match for LT-101 still stands
    assert _entry(r["plan"], "LT-101", "pv")["plc_tag"] == "LT_101_PV"


def test_vfd_pump_expects_optional_speed(kit, lay):
    data = json.loads((FIXTURES / "synthetic_unit.graph.json").read_text(encoding="utf-8"))
    for n in data["nodes"]:
        if n["id"] == "P-101":
            n["attributes"]["driver"] = "Vfd"
    graph, problems, _ = pid_graph.load(data)
    assert problems == []
    t = pid_graph.topology(graph)
    r = _run(t, lay, kit, plc=PLC_CSV + "P_101_SPEED,REAL,speed\n", tagmap="")
    e = _entry(r["plan"], "P-101", "speed")
    assert (e["plc_tag"], e["rule"], e["access"]) == ("P_101_SPEED", "suffix:SPEED", "read_from_plc")
    r2 = _run(t, lay, kit, tagmap="")
    assert _entry(r2["unmatched_pid"], "P-101", "speed") is None  # optional, so summary only
    assert r2["summary"]["optional_unmatched"] == 1


# ------------------------------------------------------------------ expected signals and logic-only


def test_expected_signals_per_node(topo):
    exp = {(e["pid_tag"], e["signal"]): e["required"] for e in pid_tags.expected_signals(topo)}
    assert exp[("LT-101", "pv")] is True and exp[("LSL-102", "sw")] is True
    assert exp[("FV-105", "out")] is True and exp[("XV-103", "cmd")] is True
    assert exp[("XV-103", "open_fb")] is False and exp[("XV-103", "closed_fb")] is False
    assert exp[("P-101", "run")] is True and exp[("P-101", "run_fb")] is False
    assert exp[("AG-101", "run")] is True
    tags_with_signals = {t for t, _ in exp}
    for none in ("TK-101", "E-101", "TK-102", "HV-109", "TI-110", "LIC-101", "FIC-105", "TIC-106"):
        assert none not in tags_with_signals
    assert not any(t is None for t in tags_with_signals)  # untagged valve/strainer/connectors/boundaries


def test_logic_only_listed_apart(res):
    assert sorted(x["pid_tag"] for x in res["logic_only"]) == ["FIC-105", "LIC-101", "TIC-106"]
    assert not any(u["pid_tag"] in ("FIC-105", "LIC-101", "TIC-106") for u in res["unmatched_pid"])


def test_access_follows_direction(res):
    for e in res["plan"]:
        if e["signal"] in ("pv", "sw", "run_fb", "open_fb", "closed_fb"):
            assert (e["direction"], e["access"]) == ("to_plc", "write_to_plc"), e
        else:
            assert e["signal"] in ("cmd", "out", "run", "speed")
            assert (e["direction"], e["access"]) == ("from_plc", "read_from_plc"), e


def test_plan_entry_shape_and_visual(res, lay):
    keys = {"node_id", "pid_tag", "signal", "plc_tag", "data_type", "direction", "access", "visual", "property",
            "property_exists", "eng_lo", "eng_hi", "units", "rule"}
    assert len(res["plan"]) == 11
    for e in res["plan"]:
        assert set(e) == keys
        assert e["visual"] == lay.nodes[e["node_id"]]["visual"]
        assert e["property_exists"] is False
    assert set(res) >= {"plan", "matched", "ambiguous", "conflicts", "type_mismatch", "unmatched_pid",
                        "unmatched_plc", "logic_only", "summary"}


def test_plan_property_names_come_from_parts_source(topo, lay, kit):
    class Source:
        name = "stub"

        def signal_property(self, node: Any, signal: str) -> str:
            return f"Stub_{signal}"

        def signal_property_exists(self, node: Any, signal: str) -> bool:
            return signal == "pv"

    r = _run(topo, lay, Source())
    assert _entry(r["plan"], "LT-101", "pv")["property"] == "Stub_pv"
    assert _entry(r["plan"], "LT-101", "pv")["property_exists"] is True
    assert _entry(r["plan"], "XV-103", "cmd")["property_exists"] is False
    assert _entry(_run(topo, lay, kit)["plan"], "XV-103", "open_fb")["property"] == "OpenFb"


def test_engineering_range_passed_through(res):
    e = _entry(res["plan"], "TT-106", "pv")
    assert (e["eng_lo"], e["eng_hi"], e["units"]) == (0.0, 150.0, "degC")
    e = _entry(res["plan"], "TV-107", "out")
    assert (e["eng_lo"], e["eng_hi"], e["units"]) == (0.0, 100.0, "%")
    e = _entry(res["plan"], "LT-101", "pv")
    assert (e["eng_lo"], e["eng_hi"], e["units"]) == (None, None, None)


def test_matched_and_summary_counts(res):
    assert len(res["matched"]) == len(res["plan"]) == res["summary"]["plan"]
    for key in ("ambiguous", "conflicts", "type_mismatch", "unmatched_pid", "unmatched_plc", "logic_only"):
        assert res["summary"][key] == len(res[key])


def test_result_is_deterministic_and_inputs_untouched(topo, lay, kit):
    objs = [{"name": "LT_101_PV", "data_type": "REAL"}]
    before = json.dumps(objs)
    a = json.dumps(_run(topo, lay, kit, plc=objs, tagmap=[]), sort_keys=True)
    b = json.dumps(_run(topo, lay, kit, plc=objs, tagmap=[]), sort_keys=True)
    assert a == b and json.dumps(objs) == before


def test_topology_without_graph_is_refused(lay, kit):
    with pytest.raises(E3DError):
        pid_tags.bind_plan(pid_graph.Topology(), lay, kit, [], [])


def test_bind_from_inputs_refuses_on_parse_problems(topo, lay, kit):
    result, problems = pid_tags.bind_from_inputs(topo, lay, kit, PLC_CSV, "pid_tag,signal\nA,pv\n")
    assert result is None and problems
