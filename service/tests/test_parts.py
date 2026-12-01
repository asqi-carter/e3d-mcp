"""service.parts: schema validation, normalisation and the Parts builder."""
from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import parts  # noqa: E402
from service.errors import E3DError  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "parts" / "demo_cell.json"


def good() -> dict:
    return {
        "group": "Cell", "origin": [10, 0, 5],
        "materials": {"steel": {"color": [10, 20, 30], "reflectivity": 0.5, "luminosity": 0.25, "transparency": 0.1}},
        "parts": [
            {"kind": "box", "name": "a", "at": [1, 2, 3], "size": [1, 2, 3], "material": "steel"},
            {"kind": "cylinder", "name": "b", "at": [0, 0, 0], "radius": 0.1, "length": 2},
            {"kind": "sphere", "name": "c", "at": [0, 1, 0], "radius": 0.2, "visible": False},
            {"kind": "text", "name": "d", "at": [0, 2, 0], "text": "Hi", "height": 0.2, "billboard": True},
        ],
    }


def problems_of(data) -> list:
    return parts.validate(data)


def test_demo_cell_fixture_is_valid_and_has_a_few_dozen_parts():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    plan = parts.normalise(data)
    assert 24 <= len(plan.parts) <= 60
    assert set(plan.counts()) == {"box", "cylinder", "sphere", "text"}
    assert plan.counts()["cylinder"] >= 4 and len(data["materials"]) >= 5
    assert len({p.name for p in plan.parts}) == len(plan.parts)


def test_world_is_origin_plus_at_and_names_are_prefixed():
    plan = parts.normalise(good())
    assert [p.name for p in plan.parts] == ["Cell__a", "Cell__b", "Cell__c", "Cell__d"]
    assert plan.parts[0].world == (11.0, 2.0, 8.0)
    assert plan.group == "Cell" and plan.origin == (10.0, 0.0, 5.0)


def test_properties_per_kind_material_and_physics_off_on_every_part():
    plan = parts.normalise(good())
    a, b, c, d = (p.properties for p in plan.parts)
    assert (a["Width"], a["Height"], a["Depth"]) == (1.0, 2.0, 3.0)
    assert a["Material"] == {"Color": {"A": 255, "R": 10, "G": 20, "B": 30}, "Reflectivity": 0.5,
                             "Luminosity": 0.25, "Transparency": 0.1}
    assert (b["Radius"], b["Length"]) == (0.1, 2.0) and "Material" not in b
    assert c["Radius"] == 0.2 and c["Visible"] is False
    assert (d["Text"], d["LineHeight"], d["Billboard"]) == ("Hi", 0.2, True)
    assert all(p.properties["PhysicsEnabled"] is False for p in plan.parts)
    assert not any(k.startswith("_") for p in plan.parts for k in p.properties)


def test_cylinder_axis_sets_rotation_and_bounds_follow_the_axis():
    d = good()
    d["parts"] = [{"kind": "cylinder", "name": "x", "at": [0, 0, 0], "radius": 0.1, "length": 2, "axis": "x"}]
    plan = parts.normalise(d)
    assert plan.parts[0].rot == (0.0, 0.0, 90.0)
    b = plan.bounds()
    assert b["min"][0] == pytest.approx(9.0) and b["max"][0] == pytest.approx(11.0) and b["max"][1] == pytest.approx(0.1)


def test_axis_with_rotation_is_refused():
    d = good()
    d["parts"] = [{"kind": "cylinder", "name": "x", "at": [0, 0, 0], "radius": 0.1, "length": 2, "axis": "z", "rot": [0, 45, 0]}]
    assert any("cannot be combined" in p for p in problems_of(d))


def test_bounds_cover_every_part():
    b = parts.normalise(good()).bounds()
    # box at world (11,2,8) size (1,2,3); cylinder (10,0,5) r.1 len 2 upright; sphere (10,1,5); text (10,2,5)
    assert b["min"][0] == pytest.approx(9.8) and b["max"][0] == pytest.approx(11.5)
    assert b["min"][1] == pytest.approx(-1.0) and b["max"][1] == pytest.approx(3.0)
    assert b["min"][2] == pytest.approx(4.8) and b["max"][2] == pytest.approx(9.5)


@pytest.mark.parametrize("mutate, needle", [
    (lambda d: d["parts"].append(dict(d["parts"][0])), "duplicate name"),
    (lambda d: d["parts"][0].update(kind="cone"), "kind 'cone'"),
    (lambda d: d["parts"][0].update(colour="red"), "unknown field 'colour'"),
    (lambda d: d.update(extra=1), "unknown field 'extra'"),
    (lambda d: d["parts"][0].update(material="gold"), "material 'gold'"),
    (lambda d: d["parts"][0].update(at=[1, math.nan, 3]), "finite"),
    (lambda d: d["parts"][0].update(size=[1, math.inf, 3]), "finite"),
    (lambda d: d["parts"][0].update(at=[1, 2]), "three numbers"),
    (lambda d: d["parts"][0].update(at=[True, 2, 3]), "finite"),
    (lambda d: d.update(parts=[]), "non-empty list"),
    (lambda d: d.pop("parts"), "non-empty list"),
    (lambda d: d.update(origin=[0, 0]), "origin"),
    (lambda d: d["parts"][0].pop("size"), "needs size"),
    (lambda d: d["parts"][0].update(size=[1, 0, 1]), "greater than 0"),
    (lambda d: d["parts"][1].update(axis="w"), "axis"),
    (lambda d: d["parts"][1].pop("length"), "needs length"),
    (lambda d: d["parts"][2].pop("radius"), "needs radius"),
    (lambda d: d["parts"][3].update(text=""), "non-empty text"),
    (lambda d: d["parts"][3].pop("height"), "needs height"),
    (lambda d: d["parts"][0].update(visible="yes"), "visible"),
    (lambda d: d["parts"][0].update(name="bad name"), "name"),
    (lambda d: d["parts"][0].update(radius=1), "unknown field 'radius'"),
    (lambda d: d["materials"]["steel"].update(shine=1), "unknown field 'shine'"),
    (lambda d: d["materials"]["steel"].update(color=[1, 2, 300]), "color"),
    (lambda d: d["materials"]["steel"].update(transparency=2), "transparency"),
    (lambda d: d.update(group="a__b"), "group"),
    (lambda d: d.update(group="E3D_BuildKit_x"), "group"),
    (lambda d: d.pop("group"), "group"),
    (lambda d: d.update(parent=3), "parent"),
])
def test_refusals_name_the_problem(mutate, needle):
    d = good()
    mutate(d)
    probs = problems_of(d)
    assert any(needle in p for p in probs), probs
    with pytest.raises(E3DError) as ei:
        parts.normalise(d)
    assert ei.value.code == "invalid_value" and "Nothing was written." in ei.value.message
    assert ei.value.state["problems"] == probs


def test_every_problem_is_listed_not_just_the_first():
    d = good()
    d["parts"][0]["kind"] = "cone"
    d["parts"][1]["radius"] = -1
    d["parts"][2]["material"] = "nope"
    d["parts"].append(dict(d["parts"][3]))
    assert len(problems_of(d)) >= 4


def test_not_an_object_is_one_problem():
    assert len(problems_of([1, 2])) == 1 and len(problems_of(None)) == 1


def test_validate_does_not_modify_its_input():
    d = good()
    before = copy.deepcopy(d)
    parts.validate(d)
    assert d == before


def test_builder_round_trips_through_validation():
    p = (parts.Parts("B", origin=(1, 0, 0))
         .material("m", (1, 2, 3), reflectivity=0.2)
         .box("a", (0, 0, 0), (1, 1, 1), material="m")
         .cylinder("b", (0, 1, 0), 0.1, 1, axis="x")
         .sphere("c", (0, 2, 0), 0.1)
         .text("d", (0, 3, 0), "x", 0.1, billboard=True))
    d = p.to_dict()
    assert d["group"] == "B" and d["origin"] == [1, 0, 0] and "parent" not in d
    assert [x["kind"] for x in d["parts"]] == ["box", "cylinder", "sphere", "text"]
    assert d["parts"][1]["axis"] == "x" and "rot" not in d["parts"][0]
    assert parts.validate(d) == []
    json.dumps(d)
    p.sphere("late", (0, 0, 0), 1)
    assert len(d["parts"]) == 4  # to_dict is a copy


def test_builder_parent_and_duplicate_are_caught_by_validation():
    d = parts.Parts("B", parent="Line1").sphere("a", (0, 0, 0), 1).sphere("a", (1, 0, 0), 1).to_dict()
    assert d["parent"] == "Line1"
    assert any("duplicate" in p for p in parts.validate(d))


# ---- lamp kind (PRD 0016) ----

def lamp_list(**over) -> dict:
    part = {"kind": "lamp", "name": "run", "at": [1, 2, 3], "radius": 0.05, "length": 0.1, "axis": "z", "color": [0, 255, 0]}
    part.update(over)
    return {"group": "Panel", "origin": [10, 0, 0], "parts": [part]}


def test_lamp_part_validates_and_expands_to_body_and_lit():
    assert problems_of(lamp_list()) == []
    plan = parts.normalise(lamp_list())
    assert [p.name for p in plan.parts] == ["Panel__run", "Panel__run_lit"]
    body, lit = plan.parts
    assert body.kind == lit.kind == "cylinder" and body.axis == lit.axis == "z"
    assert body.world == lit.world == (11.0, 2.0, 3.0) and body.rot == lit.rot == (90.0, 0.0, 0.0)
    assert body.properties["Material"]["Color"] == {"A": 255, "R": 40, "G": 40, "B": 40}  # default dark grey
    assert body.properties["Material"]["Luminosity"] == 0 and "Visible" not in body.properties
    assert lit.properties["Material"]["Color"] == {"A": 255, "R": 0, "G": 255, "B": 0}
    assert lit.properties["Material"]["Luminosity"] > 0 and lit.properties["Visible"] is False
    assert lit.properties["Radius"] > body.properties["Radius"] and lit.properties["Length"] > body.properties["Length"]
    assert body.properties["PhysicsEnabled"] is False and lit.properties["PhysicsEnabled"] is False
    assert [(lp.name, lp.lit) for lp in plan.lamps] == [("Panel__run", "Panel__run_lit")]


def test_lamp_dark_colour_is_optional_and_used_for_the_body():
    plan = parts.normalise(lamp_list(dark=[1, 2, 3]))
    assert plan.parts[0].properties["Material"]["Color"] == {"A": 255, "R": 1, "G": 2, "B": 3}


def test_lamp_counts_as_one_lamp_and_bounds_use_the_lit_size():
    plan = parts.normalise(lamp_list(axis="y"))
    assert plan.counts() == {"lamp": 1}
    lit = plan.parts[1].properties
    b = plan.bounds()
    assert b["max"][1] == pytest.approx(2.0 + lit["Length"] / 2) and b["max"][0] == pytest.approx(11.0 + lit["Radius"])
    assert b["max"][1] > 2.0 + 0.05


@pytest.mark.parametrize("over,needle", [
    ({"radius": 0}, "radius"), ({"length": -1}, "length"), ({"axis": "w"}, "axis"),
    ({"color": [0, 255]}, "color"), ({"color": [0, 256, 0]}, "color"), ({"color": [0.5, 1, 1]}, "color"),
    ({"dark": [1, 2]}, "dark"), ({"dark": "grey"}, "dark"), ({"material": "m"}, "material"), ({"size": [1, 1, 1]}, "size"),
])
def test_lamp_refusals_name_the_problem(over, needle):
    probs = problems_of(lamp_list(**over))
    assert probs and any(needle in p for p in probs), probs


@pytest.mark.parametrize("color", [[0, 255], [0, 256, 0], [-1, 0, 0], [0.5, 1, 1], "green", None, [0, 0, 0, 0]])
def test_lamp_part_rejects_bad_color(color):
    probs = problems_of(lamp_list(color=color))
    assert probs and any("color" in p for p in probs), probs


def test_lamp_needs_its_fields():
    d = lamp_list()
    for key in ("radius", "length", "color"):
        broken = copy.deepcopy(d)
        del broken["parts"][0][key]
        assert any(key in p for p in problems_of(broken)), key


def test_lamp_lit_name_collides_with_a_part_called_name_lit():
    d = lamp_list()
    d["parts"].append({"kind": "sphere", "name": "run_lit", "at": [0, 0, 0], "radius": 1})
    assert any("duplicate" in p and "run_lit" in p for p in problems_of(d))


def test_builder_lamp():
    d = parts.Parts("Panel").lamp("run", (0, 1, 0), 0.05, 0.1, color=(0, 255, 0), axis="z", dark=(10, 10, 10)).to_dict()
    assert d["parts"][0] == {"kind": "lamp", "name": "run", "at": [0, 1, 0], "radius": 0.05, "length": 0.1, "axis": "z",
                             "color": [0, 255, 0], "dark": [10, 10, 10]}
    assert parts.validate(d) == []
    d2 = parts.Parts("Panel").lamp("run", (0, 1, 0), 0.05, 0.1, color=(0, 255, 0)).to_dict()
    assert "dark" not in d2["parts"][0] and "axis" not in d2["parts"][0] and parts.validate(d2) == []
