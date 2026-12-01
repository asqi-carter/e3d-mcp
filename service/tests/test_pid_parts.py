"""service.pid_parts: the parts source interface, the registry and the primitive kit (PRD 0018 task 2)."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import build, pid_parts  # noqa: E402
from service.errors import E3DError  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "pid"


def _fixture_nodes() -> dict:
    data = json.loads((FIXTURES / "synthetic_unit.graph.json").read_text(encoding="utf-8"))
    return {n["id"]: n for n in data["nodes"]}


@pytest.fixture(scope="module")
def nodes() -> dict:
    return _fixture_nodes()


@pytest.fixture()
def kit() -> pid_parts.PrimitiveKit:
    return pid_parts.get("primitive")


def _node(ntype: str, kind=None, label: str = "X-1", **attrs) -> dict:
    n = {"id": label, "type": ntype, "label": label, "attributes": dict(attrs)}
    if kind is not None:
        n["kind"] = kind
    return n


def _wrap(kit, parts: list) -> dict:
    return {"group": "PID_T", "origin": [0, 0, 0], "materials": kit.materials(), "parts": parts}


# One representative node per family.
def _per_family() -> dict:
    return {
        "vessel": _node("Equipment", "tank", "TK-1", diameter="2 m", height="3 m"),
        "pump": _node("Equipment", "centrifugal_pump", "P-1"),
        "exchanger": _node("Equipment", "heat_exchanger", "E-1"),
        "mounted": _node("Equipment", "agitator", "AG-1", part_of="TK-1"),
        "valve": _node("Component", "control_valve", "FV-1", actuator="pneumatic"),
        "check": _node("Component", "check_valve", "CV-1"),
        "fitting": _node("Component", "strainer", "S-1"),
        "inline_instrument": dict(_node("Instrument", "transmitter", "FT-1", location="field"), inline=True),
        "instrument": _node("Instrument", "transmitter", "LT-1", location="field"),
        "boundary": _node("Boundary", None, "BOUNDARY:RAW FEED", direction="source"),
        "connector": _node("OffPageConnector", None, "OPC-1", direction="out"),
        "placeholder": _node("Equipment", "flux_capacitor", "FC-1"),
    }


# ---------------------------------------------------------------- registry


def test_unknown_parts_source_refused():
    with pytest.raises(E3DError) as ei:
        pid_parts.get("nonesuch")
    assert ei.value.code == "invalid_value"
    assert "nonesuch" in ei.value.message
    assert "primitive" in ei.value.message


def test_non_string_parts_source_refused():
    with pytest.raises(E3DError) as ei:
        pid_parts.get(None)  # type: ignore[arg-type]
    assert ei.value.code == "invalid_value"


def test_primitive_is_the_default_registry_entry(kit):
    assert pid_parts.DEFAULT_PARTS_SOURCE == "primitive"
    assert "primitive" in pid_parts.PARTS_SOURCES
    assert kit.name == "primitive"
    assert isinstance(kit, pid_parts.PartsSource)


def test_a_stub_source_can_be_registered(monkeypatch):
    class Stub:
        name = "stub"

        def classify(self, node):
            return "vessel"

        def footprint(self, node):
            return (1.0, 1.0, 1.0)

        def parts(self, node, name, at):
            return [{"kind": "box", "name": name, "at": list(at), "size": [1, 1, 1]}]

        def port(self, node, side):
            return (0.0, 0.0, 0.0)

        def signal_property(self, node, signal):
            return "S_" + signal

        def table(self):
            return []

    monkeypatch.setitem(pid_parts.PARTS_SOURCES, "stub", Stub)
    src = pid_parts.get("stub")
    assert isinstance(src, Stub)
    assert isinstance(src, pid_parts.PartsSource)
    assert src.parts({"id": "a"}, "a", (1, 2, 3)) == [{"kind": "box", "name": "a", "at": [1, 2, 3], "size": [1, 1, 1]}]
    with pytest.raises(E3DError) as ei:
        pid_parts.get("other")
    assert "stub" in ei.value.message and "primitive" in ei.value.message


# ---------------------------------------------------------------- mapping table


def test_mapping_table_rows_cover_every_family(kit):
    rows = kit.table()
    assert {r["family"] for r in rows} == set(pid_parts.FAMILIES)
    assert len(pid_parts.FAMILIES) == 12
    for r in rows:
        assert set(r) == {"node_type", "kinds", "family", "model_part", "notes"}
        assert isinstance(r["kinds"], list)
        assert r["model_part"]
    # The table is a copy: editing it does not change the kit.
    rows[0]["family"] = "x"
    assert kit.table()[0]["family"] != "x"


@pytest.mark.parametrize("ntype,kind,family", [
    ("Equipment", "tank", "vessel"), ("Equipment", "agitated_tank", "vessel"), ("Equipment", "hopper", "vessel"),
    ("Equipment", "scrubber", "vessel"), ("Equipment", "Pressure Vessel", "vessel"),
    ("Equipment", "centrifugal_pump", "pump"), ("Equipment", "compressor", "pump"), ("Equipment", "fan", "pump"),
    ("Equipment", "heat_exchanger", "exchanger"), ("Equipment", "boiler", "exchanger"),
    ("Equipment", "agitator", "mounted"), ("Equipment", "motor", "mounted"),
    ("Component", "ball_valve", "valve"), ("Component", "control_valve", "valve"),
    ("Component", "pressure_regulator", "valve"), ("Component", "relief_valve", "valve"),
    ("Component", "check_valve", "check"),
    ("Component", "strainer", "fitting"), ("Component", "tee", "fitting"), ("Component", "steam_trap", "fitting"),
    ("Boundary", None, "boundary"), ("Boundary", "sink", "boundary"),
    ("OffPageConnector", None, "connector"),
    ("Equipment", None, "placeholder"), ("Equipment", "flux_capacitor", "placeholder"),
    ("Component", "mystery", "placeholder"), ("Widget", "tank", "placeholder"),
])
def test_classify_table(kit, ntype, kind, family):
    assert kit.classify(_node(ntype, kind)) == family


def test_classify_instruments(kit, nodes):
    assert kit.classify(nodes["LT-101"]) == "instrument"
    assert kit.classify(dict(nodes["FT-105"], inline=True)) == "inline_instrument"
    assert kit.classify(_node("Instrument", "transmitter", location="field", inline=True)) == "inline_instrument"
    assert kit.classify(nodes["LIC-101"]) is None  # plc: logic only
    assert kit.classify(_node("Instrument", "controller", location="Main Panel")) is None


def test_no_kit_parts_for_logic_pipes_and_loops(kit):
    for node in (_node("Instrument", "controller", "LIC-9", location="dcs"),
                 _node("ControlLoop", None, "LOOP-1"), _node("PipeSegment", None, "SEG-1"),
                 _node("Plant", None, "PL"), _node("Sheet", None, "SH")):
        assert kit.classify(node) is None
        assert kit.parts(node, "n", (0, 0, 0)) == []
        assert kit.footprint(node) == (0.0, 0.0, 0.0)


# ---------------------------------------------------------------- vessel sizing


def test_tank_maps_to_vessel_sized_from_attributes(kit, nodes):
    tk = nodes["TK-101"]  # diameter 2.0 m, height 3.2 m, capacity 10 m3: diameter and height win
    assert kit.classify(tk) == "vessel"
    assert kit.size_source(tk) == "attributes"
    w, d, h = kit.footprint(tk)
    assert w == d == pytest.approx(2.0)
    assert 3.2 <= h <= 3.5
    parts = kit.parts(tk, "TK-101", (10.0, 0.0, 5.0))
    shell = parts[0]
    assert shell["name"] == "TK-101" and shell["kind"] == "cylinder" and shell["axis"] == "y"
    assert shell["radius"] == pytest.approx(1.0) and shell["length"] == pytest.approx(3.2)
    assert shell["at"] == [10.0, pytest.approx(1.6), 5.0]
    assert any(p["kind"] == "cylinder" and p["name"].endswith("_cap") for p in parts)


def test_vessel_from_capacity_height_is_one_and_a_half_diameters(kit, nodes):
    tk = nodes["TK-102"]  # capacity 15 m3 only
    assert kit.size_source(tk) == "attributes"
    shell = kit.parts(tk, "TK-102", (0, 0, 0))[0]
    d = shell["radius"] * 2
    assert shell["length"] == pytest.approx(1.5 * d)
    assert math.pi / 4 * d * d * shell["length"] == pytest.approx(15.0, rel=1e-3)


def test_vessel_diameter_only_derives_height(kit):
    shell = kit.parts(_node("Equipment", "tank", diameter="2 m"), "T", (0, 0, 0))[0]
    assert shell["radius"] == pytest.approx(1.0) and shell["length"] == pytest.approx(3.0)


def test_vessel_without_size_uses_default_and_says_so(kit):
    node = _node("Equipment", "tank", "TK-9")
    assert kit.size_source(node) == "default"
    w, d, h = kit.footprint(node)
    assert (w, d) == (pid_parts.DEFAULT_VESSEL_DIAMETER_M,) * 2
    assert h >= pid_parts.DEFAULT_VESSEL_HEIGHT_M
    # An unparsable size is not "attributes".
    for bad in ({"diameter": "big", "height": "tall"}, {"diameter": "2 ft", "height": "3 ft"}, {"capacity": "10 gal"},
                {"diameter": "-2 m", "height": "-3 m"}, {"capacity": "0 m3"}):
        assert kit.size_source(_node("Equipment", "tank", **bad)) == "default", bad


def test_size_source_is_default_for_fixed_size_families(kit):
    for family, node in _per_family().items():
        if family != "vessel":
            assert kit.size_source(node) == "default", family


# ---------------------------------------------------------------- families


def test_pump_maps_to_pump(kit, nodes):
    p = nodes["P-101"]
    assert kit.classify(p) == "pump"
    parts = kit.parts(p, "P-101", (0, 0, 0))
    kinds = [x["kind"] for x in parts]
    assert kinds.count("box") == 1 and kinds.count("cylinder") == 2 and kinds.count("text") == 1
    assert parts[0]["name"] == "P-101" and parts[0]["kind"] == "box"
    assert {x["axis"] for x in parts if x["kind"] == "cylinder"} == {"x"}


def test_exchanger_maps_to_exchanger(kit, nodes):
    e = nodes["E-101"]
    assert kit.classify(e) == "exchanger"
    parts = kit.parts(e, "E-101", (0, 0, 0))
    shell = parts[0]
    assert shell["name"] == "E-101" and shell["kind"] == "cylinder" and shell["axis"] == "x"
    assert len([x for x in parts if x["kind"] == "cylinder"]) == 3  # shell and two heads


def test_control_valve_has_actuator_part(kit, nodes):
    parts = kit.parts(nodes["FV-105"], "FV-105", (0, 0, 0))
    names = [p["name"] for p in parts]
    assert parts[0]["kind"] == "sphere" and parts[0]["name"] == "FV-105"
    assert "FV-105_actuator" in names
    assert "FV-105_handwheel" not in names
    assert next(p for p in parts if p["name"] == "FV-105_actuator")["kind"] == "box"


def test_manual_valve_has_handwheel_part(kit, nodes):
    parts = kit.parts(nodes["P01.V1"], "V1", (0, 0, 0))
    names = [p["name"] for p in parts]
    assert "V1_handwheel" in names and "V1_actuator" not in names
    assert next(p for p in parts if p["name"] == "V1_handwheel")["kind"] == "cylinder"
    # "manual" and "none" are not actuators.
    for act in ("manual", "none", ""):
        n = [p["name"] for p in kit.parts(_node("Component", "ball_valve", actuator=act), "V", (0, 0, 0))]
        assert "V_handwheel" in n, act


def test_unknown_kind_is_placeholder(kit):
    node = _node("Equipment", "flux_capacitor", "FC-1")
    assert kit.classify(node) == "placeholder"
    assert kit.is_placeholder(node)
    parts = kit.parts(node, "FC-1", (0, 0, 0))
    assert parts[0]["kind"] == "box" and parts[0]["size"] == [0.5, 0.5, 0.5]
    assert parts[0]["material"] == "pid_placeholder"
    assert any(p["kind"] == "text" for p in parts)
    assert kit.footprint(node) == (0.5, 0.5, 0.5)
    assert not kit.is_placeholder(_node("Equipment", "tank"))


def test_labels_are_billboard_text_above_the_part(kit):
    for family, node in _per_family().items():
        parts = kit.parts(node, "N1", (1.0, 0.5, 2.0))
        labels = [p for p in parts if p["kind"] == "text"]
        assert len(labels) == 1, family
        lab = labels[0]
        assert lab["text"] == node["label"] and lab["billboard"] is True, family
        assert lab["at"][0] == 1.0 and lab["at"][2] == 2.0, family
        assert lab["at"][1] >= 0.5 + kit.footprint(node)[2] - 1e-9, family


def test_each_family_has_a_fixed_palette_colour(kit):
    mats = kit.materials()
    colours = set()
    for family in pid_parts.FAMILIES:
        spec = mats["pid_" + family]
        colours.add(tuple(spec["color"]))
    assert len(colours) == len(pid_parts.FAMILIES)
    assert "pid_label" in mats
    assert kit.materials() == kit.materials()


def test_every_part_uses_a_palette_material(kit):
    mats = kit.materials()
    for family, node in _per_family().items():
        for p in kit.parts(node, "N1", (0, 0, 0)):
            assert p["material"] in mats, (family, p)


# ---------------------------------------------------------------- build compatibility


def test_parts_validate_with_e3d_build_check(kit):
    per_family = _per_family()
    assert set(per_family) == set(pid_parts.FAMILIES)
    for family, node in per_family.items():
        parts = kit.parts(node, "N1", (3.0, 0.0, -2.0))
        result = build.check(_wrap(kit, parts))
        assert result["problems"] == [], (family, result["problems"])
        assert result["status"] == "ok", family
    # ...and all of them together under distinct names.
    allp = []
    for i, (family, node) in enumerate(per_family.items()):
        allp.extend(kit.parts(node, f"N{i}", (i * 5.0, 0.0, 0.0)))
    result = build.check(_wrap(kit, allp))
    assert result["problems"] == []


def test_fixture_nodes_validate_with_e3d_build_check(kit, nodes):
    allp = []
    for i, nid in enumerate(sorted(nodes)):
        n = nodes[nid]
        if n["type"] not in ("Equipment", "Component", "Instrument", "Boundary", "OffPageConnector"):
            continue
        allp.extend(kit.parts(n, f"n{i}", (i * 3.0, 0.0, 0.0)))
    result = build.check(_wrap(kit, allp))
    assert result["problems"] == []


def test_anchor_part_has_the_given_name(kit):
    for family, node in _per_family().items():
        parts = kit.parts(node, "ANCHOR_1", (0, 0, 0))
        assert sum(1 for p in parts if p["name"] == "ANCHOR_1") == 1, family
        names = [p["name"] for p in parts]
        assert len(names) == len(set(names)), family
        assert all(n == "ANCHOR_1" or n.startswith("ANCHOR_1_") for n in names), family


def test_parts_follow_at(kit):
    for family, node in _per_family().items():
        a = kit.parts(node, "N", (0.0, 0.0, 0.0))
        b = kit.parts(node, "N", (4.0, 0.0, -7.0))
        assert [p["name"] for p in a] == [p["name"] for p in b]
        for pa, pb in zip(a, b):
            assert pb["at"][0] == pytest.approx(pa["at"][0] + 4.0), family
            assert pb["at"][1] == pytest.approx(pa["at"][1]), family
            assert pb["at"][2] == pytest.approx(pa["at"][2] - 7.0), family


def test_parts_are_deterministic_and_json_clean(kit):
    for family, node in _per_family().items():
        a = json.dumps(kit.parts(node, "N", (1.5, 0.0, 2.5)), sort_keys=True)
        b = json.dumps(kit.parts(node, "N", (1.5, 0.0, 2.5)), sort_keys=True)
        assert a == b, family


def test_parts_stay_inside_the_footprint(kit):
    for family, node in _per_family().items():
        w, d, h = kit.footprint(node)
        assert w > 0 and d > 0 and h > 0, family
        for p in kit.parts(node, "N", (0, 0, 0)):
            if p["kind"] == "text":
                continue
            assert abs(p["at"][0]) <= w / 2 + 1e-6 and abs(p["at"][2]) <= d / 2 + 1e-6, (family, p)
            assert p["at"][1] <= h + 1e-6, (family, p)


def test_parts_refuse_a_bad_at(kit):
    for bad in ((0, 0), "abc", (0, 0, float("nan")), None):
        with pytest.raises(E3DError) as ei:
            kit.parts(_node("Equipment", "tank"), "T", bad)
        assert ei.value.code == "invalid_value"


# ---------------------------------------------------------------- ports


def test_ports_in_is_west_and_out_is_east(kit):
    for family, node in _per_family().items():
        if family in ("mounted", "instrument"):
            continue
        pin, pout = kit.port(node, "in"), kit.port(node, "out")
        w = kit.footprint(node)[0]
        assert len(pin) == 3 and len(pout) == 3
        assert pin[0] < pout[0], family
        assert abs(pin[0]) <= w / 2 + 1e-6 and abs(pout[0]) <= w / 2 + 1e-6, family


def test_port_refuses_unknown_side(kit):
    with pytest.raises(E3DError) as ei:
        kit.port(_node("Equipment", "tank"), "left")
    assert ei.value.code == "invalid_value"


def test_vessel_ports_sit_on_the_shell(kit):
    node = _node("Equipment", "tank", diameter="2 m", height="3 m")
    assert kit.port(node, "in")[0] == pytest.approx(-1.0)
    assert kit.port(node, "out")[0] == pytest.approx(1.0)


# ---------------------------------------------------------------- signals


@pytest.mark.parametrize("signal,prop", [
    ("pv", "PV"), ("sw", "Sw"), ("cmd", "Cmd"), ("out", "Out"), ("run", "Run"), ("run_fb", "RunFb"),
    ("open_fb", "OpenFb"), ("closed_fb", "ClosedFb"), ("speed", "Speed"),
])
def test_signal_property_names(kit, signal, prop):
    assert kit.signal_property(_node("Component", "control_valve"), signal) == prop


def test_signal_property_covers_exactly_the_documented_signals():
    assert set(pid_parts.SIGNAL_PROPERTIES) == {"pv", "sw", "cmd", "out", "run", "run_fb", "open_fb", "closed_fb",
                                                "speed"}


def test_unknown_signal_refused(kit):
    with pytest.raises(E3DError) as ei:
        kit.signal_property(_node("Component", "control_valve"), "bogus")
    assert ei.value.code == "invalid_value"
    assert "pv" in ei.value.message
