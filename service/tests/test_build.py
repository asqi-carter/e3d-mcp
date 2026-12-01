"""e3d_build against a stateful fake of the modelling catalog, copy_visual, delete_visual and the census."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import build, guard, mcp_app  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.parts import Parts  # noqa: E402
from service.upstream import UpstreamResult  # noqa: E402
from fake_upstream import lamp_wire_reply  # noqa: E402

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "parts"
VEC = re.compile(r"[-+0-9.eE]+")


def vec(text: str):
    return tuple(float(x) for x in VEC.findall(text))


class FakeModel:
    """Models just enough of Emulate3D: catalog, enumerate, find, modify, copy (with parents), delete (with children)
    and the bridge's group census. Records every call. Failure switches are plain attributes."""

    def __init__(self) -> None:
        self.visuals: Dict[str, Dict[str, Any]] = {}
        self.calls: List[tuple] = []
        self.parent_ignored = False       # copy_visual drops ParentId: parts land at top level
        self.delete_keeps_children = False  # delete_visual leaves children behind (orphans)
        self.fail_copy_batch: Optional[int] = None
        self.skip_names: set = set()      # copies that silently do not happen
        self.offset = (0.0, 0.0, 0.0)     # error added to every copied part's location
        self.copy_batches: List[int] = []
        self.fail_lamp_wire: Optional[str] = None  # bridge error text for e3db_lamp_wire
        self.wired: Dict[str, str] = {}            # visual -> lit shell, as e3db_lamp_wire records it
        self.add("Line3", "ConveyorVisual", (1, 2, 3))

    def add(self, name, vtype, loc=(0, 0, 0), parent=None) -> str:
        vid = str(uuid.uuid4())
        self.visuals[vid] = {"Name": name, "type": vtype, "loc": tuple(loc), "rot": (0, 0, 0), "parent": parent, "props": {}}
        return vid

    def named(self, name: str) -> List[str]:
        return [i for i, v in self.visuals.items() if v["Name"] == name]

    def children_of(self, vid: str) -> List[str]:
        return [i for i, v in self.visuals.items() if v["parent"] == vid]

    def count(self, tool: str) -> int:
        return sum(1 for c in self.calls if c[0] == tool)

    # -- upstream interface --
    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, timeout_s: float = 30.0) -> UpstreamResult:
        args = args or {}
        self.calls.append((tool, json.loads(json.dumps(args))))
        fn = getattr(self, "t_" + tool, None)
        if fn is None:
            return UpstreamResult(ok=False, error_message=f"Unknown tool: {tool}", is_error=True)
        try:
            value = fn(args)
        except KeyError as exc:
            return UpstreamResult(ok=False, error_message=f"no such visual {exc}", is_error=True)
        if isinstance(value, UpstreamResult):
            return value
        return UpstreamResult(ok=True, value=value, raw_text=str(value))

    def t_enumerate_document(self, a):
        return [{"Name": v["Name"], "Id": i, "WorldLocation": "(%g, %g, %g)" % v["loc"], "WorldRotationDegrees": "(0, 0, 0)"}
                for i, v in self.visuals.items()]

    def t_find_visual(self, a):
        key = a["idOrName"]
        ids = [key] if key in self.visuals else self.named(key)
        if not ids:
            return UpstreamResult(ok=False, error_message="Visual not found", is_error=False)
        v = self.visuals[ids[0]]
        return {"Name": v["Name"], "Id": ids[0], "WorldLocation": "(%g, %g, %g)" % v["loc"]}

    def t_add_catalog_item(self, a):
        for item in a["items"]:
            assert item["CatalogName"] == "_e3d_Basics"
            for _ in range(item.get("Count", 1)):
                self.add(item["CatalogItemName"], item["CatalogItemName"], (0, 0, 0))
        return "Success"

    def t_modify_visual(self, a):
        for info in a["visualInfos"]:
            v = self.visuals[info["Id"]]
            if "Name" in info:
                v["Name"] = info["Name"]
            if "WorldLocation" in info:
                v["loc"] = vec(info["WorldLocation"])
        return "Success"

    def t_copy_visual(self, a):
        items = a["copyVisuals"]
        self.copy_batches.append(len(items))
        if self.fail_copy_batch is not None and len(self.copy_batches) == self.fail_copy_batch:
            return UpstreamResult(ok=False, error_message="ArgumentException: CopyVisual { ... }", is_error=True)
        for it in items:
            src = self.visuals[it["Id"]] if it.get("Id") else self.visuals[self.named(it["Name"])[0]]
            assert src["Name"] == it["Name"], "Name and Id must agree"
            mod = it["CopyModifier"]
            if mod["Name"] in self.skip_names:
                continue
            vid = self.add(mod["Name"], src["type"], src["loc"])
            v = self.visuals[vid]
            loc = vec(mod["WorldLocation"])
            v["loc"] = tuple(loc[i] + self.offset[i] for i in range(3)) if mod["Name"].count("__") else loc
            if "WorldRotationDegrees" in mod:
                v["rot"] = vec(mod["WorldRotationDegrees"])
            if mod.get("ParentId") and not self.parent_ignored:
                assert mod["ParentId"] in self.visuals, "ParentId must be an existing visual"
                v["parent"] = mod["ParentId"]
            v["props"] = mod.get("Properties") or {}
        return "Success"

    def t_delete_visual(self, a):
        ids = self.named(a["visualName"])
        if not ids:
            return UpstreamResult(ok=False, error_message="Visual not found", is_error=True)
        doomed = [ids[0]]
        if not self.delete_keeps_children:
            i = 0
            while i < len(doomed):
                doomed.extend(self.children_of(doomed[i]))
                i += 1
        for d in doomed:
            self.visuals.pop(d, None)
        for v in self.visuals.values():
            if v["parent"] in doomed:
                v["parent"] = None
        return "Success"

    def t_e3db_lamp_wire(self, a):
        if self.fail_lamp_wire:
            return UpstreamResult(ok=False, error_message=self.fail_lamp_wire, is_error=True)
        assert self.named(a["visual"]) and self.named(a["lit"]), "both visuals must exist when the wire is made"
        self.wired[a["visual"]] = a["lit"]
        # same envelope the live bridge gives: the payload JSON the service reads back through core._call_bridge
        return json.loads(lamp_wire_reply(a["visual"], a["lit"])["content"][0]["text"])["result"]

    def t_e3db_group_census(self, a):
        g = a["group"]
        gid = next(iter(self.named(g)), None)
        prefix = g + "__"
        kids = self.children_of(gid) if gid else []
        children = [{"name": self.visuals[k]["Name"], "type": self.visuals[k]["type"],
                     "location": "(%g,%g,%g)" % self.visuals[k]["loc"]} for k in kids]
        foreign = [c["name"] for c in children if not c["name"].startswith(prefix)]
        orphans = [v["Name"] for i, v in self.visuals.items() if v["Name"].startswith(prefix) and (gid is None or v["parent"] != gid)]
        return json.dumps({"group": g, "exists": gid is not None, "id": gid, "children": children,
                           "foreign": foreign, "orphans": orphans})


def small(group: str = "G", n: int = 3) -> Dict[str, Any]:
    p = Parts(group, origin=(1, 0, 2)).material("m", (1, 2, 3))
    for i in range(n):
        p.box(f"b{i:03d}", (i * 0.5, 0.1, 0), (0.2, 0.2, 0.2), material="m")
    return p.to_dict()


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    (data / "parts").mkdir(parents=True)
    shutil.copy(FIXTURE_DIR / "demo_cell.json", data / "parts" / "demo_cell.json")
    model = FakeModel()
    cfg = Config(state_dir=tmp_path / "state", data_dir=data)
    audit = AuditLog(cfg.state_dir)
    return model, cfg, audit


def run(env, action, **kw):
    model, cfg, audit = env
    return build.run_build(model, audit, cfg, action, **kw)


# ---- check ----

def test_check_reports_counts_bounds_and_writes_nothing(env):
    out = run(env, "check", parts_file="demo_cell")
    assert out["status"] == "ok" and out["problems"] == [] and out["group"] == "DemoCell"
    assert out["parts"] == sum(out["counts"].values()) >= 24
    assert set(out["counts"]) == {"box", "cylinder", "sphere", "text"}
    assert len(out["bounds"]["min"]) == 3 and out["bounds"]["min"][0] < out["bounds"]["max"][0]
    assert env[0].calls == []


def test_check_lists_problems_without_raising(env):
    d = small()
    d["parts"].append(dict(d["parts"][0]))
    d["parts"][1]["kind"] = "cone"
    out = run(env, "check", parts=d)
    assert out["status"] == "invalid" and len(out["problems"]) == 2 and out["counts"] == {}
    assert env[0].calls == []


def test_parts_file_with_or_without_json_suffix_and_exactly_one_source(env):
    assert run(env, "check", parts_file="demo_cell.json")["status"] == "ok"
    for kw in ({}, {"parts": small(), "parts_file": "demo_cell"}):
        with pytest.raises(E3DError) as ei:
            run(env, "check", **kw)
        assert ei.value.code == "invalid_value"


@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "nope", "C:\\x.json"])
def test_parts_file_outside_the_folder_or_missing_is_refused(env, name):
    with pytest.raises(E3DError) as ei:
        run(env, "push", parts_file=name)
    assert ei.value.code == "invalid_value" and env[0].calls == []


def test_group_argument_overrides_the_list_group(env):
    out = run(env, "check", parts=small("G"), group="Other")
    assert out["group"] == "Other"


# ---- push ----

def test_push_builds_the_group_and_verifies_it(env):
    model = env[0]
    out = run(env, "push", parts=small(n=3))
    assert out["status"] == "ok" and out["group"] == "G" and out["parts"] == 3 and out["batches"] == 1
    assert out["missing"] == [] and out["misplaced"] == [] and out["orphans"] == [] and out["wall_ms"] >= 0
    gid = model.named("G")[0]
    kids = {model.visuals[k]["Name"]: model.visuals[k] for k in model.children_of(gid)}
    assert sorted(kids) == ["G__b000", "G__b001", "G__b002"]
    assert kids["G__b001"]["loc"] == (1.5, 0.1, 2.0)  # origin + at
    p = kids["G__b001"]["props"]
    assert p["PhysicsEnabled"] is False and p["Width"] == 0.2 and p["Material"]["Color"] == {"A": 255, "R": 1, "G": 2, "B": 3}
    assert model.visuals[gid]["loc"] == (1.0, 0.0, 2.0)
    assert model.visuals[gid]["type"] == "Visual"  # container is a copy of the Visual template


def test_push_twice_gives_the_same_census_and_creates_templates_once(env):
    model = env[0]
    run(env, "push", parts=small(n=4))
    first = run(env, "census", group="G")
    adds_after_first = model.count("add_catalog_item")
    out = run(env, "push", parts=small(n=4))
    second = run(env, "census", group="G")
    assert out["status"] == "ok"
    strip = lambda c: sorted((x["name"], x["type"], x["location"]) for x in c["children"])  # noqa: E731
    assert strip(first) == strip(second) and len(first["children"]) == 4
    assert model.count("add_catalog_item") == adds_after_first == 2  # Box and Visual, once each
    assert len(model.named("E3D_BuildKit_Box")) == 1 and len(model.named("E3D_BuildKit_Visual")) == 1
    assert len(model.named("G")) == 1


def test_templates_are_created_from_the_basics_catalog_and_parked_below_the_floor(env):
    model = env[0]
    d = Parts("G").box("a", (0, 0, 0), (1, 1, 1)).cylinder("b", (0, 1, 0), 0.1, 1).sphere("c", (0, 2, 0), 0.1) \
        .text("d", (0, 3, 0), "x", 0.1).to_dict()
    run(env, "push", parts=d)
    added = [c[1]["items"][0] for c in model.calls if c[0] == "add_catalog_item"]
    assert [i["CatalogItemName"] for i in added] == ["BoxVisual", "CylinderVisual", "SphereVisual", "TextVisual", "Visual"]
    assert all(i["CatalogName"] == "_e3d_Basics" for i in added)
    for kind in ("Box", "Cylinder", "Sphere", "Text", "Visual"):
        (tid,) = model.named(f"E3D_BuildKit_{kind}")
        assert model.visuals[tid]["loc"][1] < 0
    # a second kind added later reuses the earlier templates
    run(env, "push", parts=Parts("H").box("a", (0, 0, 0), (1, 1, 1)).to_dict())
    assert model.count("add_catalog_item") == 5


def test_templates_only_for_the_kinds_used(env):
    run(env, "push", parts=Parts("G").sphere("a", (0, 0, 0), 1).to_dict())
    names = {v["Name"] for v in env[0].visuals.values()}
    assert "E3D_BuildKit_Sphere" in names and "E3D_BuildKit_Box" not in names


def test_batching_splits_a_long_list_at_sixty(env):
    model = env[0]
    out = run(env, "push", parts=small(n=125))
    assert out["status"] == "ok" and out["batches"] == 3 and out["parts"] == 125
    assert model.copy_batches == [1, 60, 60, 5]  # container, then three part batches
    assert build.BATCH_SIZE == 60
    out = run(env, "push", parts=small(n=60))
    assert out["batches"] == 1


def test_each_copy_carries_name_location_rotation_parent_and_properties(env):
    model = env[0]
    d = Parts("G").box("a", (0, 1, 0), (1, 1, 1), rot=(0, 45, 0)).to_dict()
    run(env, "push", parts=d)
    last = [c for c in model.calls if c[0] == "copy_visual"][-1][1]["copyVisuals"][0]
    mod = last["CopyModifier"]
    assert set(mod) == {"Name", "WorldLocation", "WorldRotationDegrees", "ParentId", "Properties"}
    assert mod["Name"] == "G__a" and mod["WorldLocation"] == "(0,1,0)" and mod["WorldRotationDegrees"] == "(0,45,0)"
    assert mod["ParentId"] == model.named("G")[0] and last["Name"] == "E3D_BuildKit_Box"


def test_parent_is_resolved_and_given_to_the_container(env):
    model = env[0]
    d = small()
    d["parent"] = "Line3"
    assert run(env, "push", parts=d)["status"] == "ok"
    assert model.visuals[model.named("G")[0]]["parent"] == model.named("Line3")[0]
    d["parent"] = "NoSuchVisual"
    n = len(model.calls)
    with pytest.raises(E3DError) as ei:
        run(env, "push", parts=d)
    assert ei.value.code == "invalid_value" and not any(c[0] in ("delete_visual", "copy_visual", "add_catalog_item") for c in model.calls[n:])


def test_foreign_children_refuse_then_replace_succeeds(env):
    model = env[0]
    run(env, "push", parts=small(n=2))
    gid = model.named("G")[0]
    model.add("Hand_made", "BoxVisual", (5, 5, 5), parent=gid)
    snapshot = {i: dict(v) for i, v in model.visuals.items()}
    n = len(model.calls)
    with pytest.raises(E3DError) as ei:
        run(env, "push", parts=small(n=2))
    err = ei.value
    assert err.code == "invalid_value" and "Hand_made" in err.message and "replace=True" in err.hint
    assert err.state == {"foreign": ["Hand_made"]}
    assert {i: dict(v) for i, v in model.visuals.items()} == snapshot
    assert not any(c[0] in ("delete_visual", "copy_visual", "add_catalog_item") for c in model.calls[n:])
    out = run(env, "push", parts=small(n=2), replace=True)
    assert out["status"] == "ok"
    assert not model.named("Hand_made")
    assert run(env, "census", group="G")["foreign"] == []


def test_a_copy_that_lands_at_top_level_is_an_orphan_and_the_result_unverified(env):
    model = env[0]
    model.parent_ignored = True
    out = run(env, "push", parts=small(n=3))
    assert out["status"] == "unverified"
    assert sorted(out["orphans"]) == ["G__b000", "G__b001", "G__b002"]
    assert sorted(out["missing"]) == ["G__b000", "G__b001", "G__b002"]
    # a later correct push cleans the orphans before it rebuilds
    model.parent_ignored = False
    out = run(env, "push", parts=small(n=3))
    assert out["status"] == "ok" and out["orphans"] == []
    assert len(model.named("G__b000")) == 1


def test_missing_and_misplaced_parts_make_the_result_unverified(env):
    model = env[0]
    model.skip_names = {"G__b001"}
    out = run(env, "push", parts=small(n=3))
    assert out["status"] == "unverified" and out["missing"] == ["G__b001"]
    model.skip_names = set()
    model.offset = (0.002, 0, 0)
    out = run(env, "push", parts=small(n=3))
    assert out["status"] == "unverified" and len(out["misplaced"]) == 3
    assert out["misplaced"][0]["expected"] == [1.0, 0.1, 2.0] and out["missing"] == []
    model.offset = (0.0009, 0, 0)  # inside a millimetre
    assert run(env, "push", parts=small(n=3))["status"] == "ok"


def test_a_failed_batch_stops_and_reports_unverified(env):
    model = env[0]
    model.fail_copy_batch = 3  # container is call 1, parts batch 1 is call 2, batch 2 fails
    out = run(env, "push", parts=small(n=130))
    assert out["status"] == "unverified" and out["batches"] == 2 and len(out["missing"]) == 70
    assert out["errors"] and "batch 2" in out["errors"][0]
    assert model.copy_batches == [1, 60, 60]


def test_delete_that_leaves_children_is_cleaned_up_as_orphans(env):
    model = env[0]
    run(env, "push", parts=small(n=2))
    model.delete_keeps_children = True
    out = run(env, "push", parts=small(n=2))
    assert out["status"] == "ok" and len(model.named("G__b000")) == 1


def test_validation_refusals_write_nothing(env):
    model = env[0]
    d = small()
    d["parts"][1]["name"] = d["parts"][0]["name"]
    d["parts"][2]["kind"] = "cone"
    d["parts"][0]["material"] = "gold"
    with pytest.raises(E3DError) as ei:
        run(env, "push", parts=d)
    assert ei.value.code == "invalid_value" and len(ei.value.state["problems"]) == 3
    assert model.calls == []
    with pytest.raises(E3DError):
        run(env, "push", parts=dict(small(), parts=[]))
    assert model.calls == []


def test_push_demo_cell_twice_is_stable(env):
    model = env[0]
    a = run(env, "push", parts_file="demo_cell")
    ca = run(env, "census", group="DemoCell")
    b = run(env, "push", parts_file="demo_cell")
    cb = run(env, "census", group="DemoCell")
    assert a["status"] == b["status"] == "ok" and a["parts"] == b["parts"] == len(ca["children"]) == len(cb["children"])
    assert a["batches"] == 1 and sorted(c["name"] for c in ca["children"]) == sorted(c["name"] for c in cb["children"])
    assert len(model.named("DemoCell")) == 1


# ---- census / remove ----

def test_census_is_read_only(env):
    model = env[0]
    run(env, "push", parts=small(n=2))
    n = len(model.calls)
    out = run(env, "census", group="G")
    assert out["status"] == "ok" and out["exists"] is True and len(out["children"]) == 2 and out["foreign"] == []
    assert out["children"][0].keys() == {"name", "type", "location"}
    assert [c[0] for c in model.calls[n:]] == ["e3db_group_census"]
    assert run(env, "census", group="Nope")["exists"] is False


def test_census_group_can_come_from_the_parts_file(env):
    assert run(env, "census", parts_file="demo_cell")["group"] == "DemoCell"


@pytest.mark.parametrize("group", [None, "", "a__b", "E3D_BuildKit_Box", "bad name"])
def test_census_and_remove_need_a_valid_group(env, group):
    for action in ("census", "remove"):
        with pytest.raises(E3DError) as ei:
            run(env, action, group=group)
        assert ei.value.code == "invalid_value"
    assert env[0].calls == []


def test_remove_deletes_the_group_and_verifies_it_is_gone(env):
    model = env[0]
    run(env, "push", parts=small(n=3))
    out = run(env, "remove", group="G")
    assert out["status"] == "ok" and out["removed"] is True and out["exists"] is False and out["orphans"] == []
    assert not model.named("G") and not model.named("G__b000")
    assert model.named("Line3")  # nothing else touched
    again = run(env, "remove", group="G")
    assert again["status"] == "ok" and again["removed"] is False


def test_remove_refuses_foreign_children_unless_replace(env):
    model = env[0]
    run(env, "push", parts=small(n=1))
    model.add("Mine", "BoxVisual", parent=model.named("G")[0])
    n = len(model.calls)
    with pytest.raises(E3DError) as ei:
        run(env, "remove", group="G")
    assert ei.value.code == "invalid_value" and ei.value.state == {"foreign": ["Mine"]}
    assert not any(c[0] == "delete_visual" for c in model.calls[n:]) and model.named("G")
    assert run(env, "remove", group="G", replace=True)["status"] == "ok"


def test_remove_reports_unverified_when_the_delete_did_not_take(env):
    model = env[0]
    run(env, "push", parts=small(n=1))
    model.t_delete_visual = lambda a: "Success"  # type: ignore[method-assign]  # a delete that does nothing
    out = run(env, "remove", group="G")
    assert out["status"] == "unverified" and out["exists"] is True


# ---- guard, audit, registration ----

def test_unknown_action_and_unknown_argument_write_nothing(env):
    with pytest.raises(E3DError) as ei:
        run(env, "explode", parts=small())
    assert ei.value.code == "invalid_value"
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_build", {"action": "push", "dry_run": True})
    assert ei.value.code == "unknown_argument"
    assert "replace" in guard.MUTATION_ARGS["e3d_build"] and env[0].calls == []


def test_replace_must_be_a_bool(env):
    with pytest.raises(E3DError):
        run(env, "push", parts=small(), replace="yes")
    assert env[0].calls == []


def test_one_audit_line_per_call_with_names_only(env):
    _, cfg, audit = env
    run(env, "check", parts=small())
    run(env, "push", parts=small())
    run(env, "census", group="G")
    run(env, "remove", group="G")
    with pytest.raises(E3DError):
        run(env, "push", parts=dict(small(), parts=[]))
    lines = [json.loads(x) for x in (cfg.state_dir / "audit.jsonl").read_text().splitlines()]
    assert [(l["tool"], l["target"], l["outcome"]) for l in lines] == [
        ("e3d_build", "check:G", "ok"), ("e3d_build", "push:G", "ok"), ("e3d_build", "census:G", "ok"),
        ("e3d_build", "remove:G", "ok"), ("e3d_build", "push:G", "refused")]
    assert lines[-1]["code"] == "invalid_value"
    # ts and ms are timings, not values; "0.5" can occur in them by chance (flaked PRD 0015 run cbc6293e)
    assert "0.5" not in json.dumps([{k: v for k, v in l.items() if k not in ("ts", "ms")} for l in lines])


def test_tool_is_registered_and_returns_the_error_envelope(env, tmp_path):
    model, cfg, _ = env
    app = mcp_app.build_app(cfg, model)  # the fake stands in for the upstream
    def call(args):
        out = asyncio.run(app.call_tool("e3d_build", args))
        content = out[0] if isinstance(out, tuple) else out
        return json.loads(content[0].text)
    ok = call({"action": "push", "parts": small(n=2)})
    assert ok["status"] == "ok" and ok["parts"] == 2
    bad = call({"action": "push", "parts": dict(small(), parts=[])})
    assert bad["status"] == "error" and bad["code"] == "invalid_value" and bad["state"]["problems"]


def test_fmt_and_parse_vec_round_trip():
    assert build.fmt_vec((1.0, -0.0, 0.123456789)) == "(1,0,0.123457)"
    assert build.parse_vec("(1.5, -2, 3e-1)") == (1.5, -2.0, 0.3) and build.parse_vec("x") is None


# ---- lamp kind (PRD 0016) ----

def lamps(group: str = "P") -> Dict[str, Any]:
    return (Parts(group, origin=(0, 1, 0)).box("plate", (0, 0, 0), (1, 1, 0.1))
            .lamp("run", (0.1, 0, 0.1), 0.02, 0.03, color=(0, 255, 0), axis="z")
            .lamp("fault", (0.2, 0, 0.1), 0.02, 0.03, color=(255, 0, 0), axis="z", dark=(30, 0, 0)).to_dict())


def test_check_reports_both_lamp_names_and_counts_one_lamp_each(env):
    out = run(env, "check", parts=lamps())
    assert out["status"] == "ok" and out["counts"] == {"box": 1, "lamp": 2}
    assert out["lamps"] == [{"name": "P__run", "lit": "P__run_lit"}, {"name": "P__fault", "lit": "P__fault_lit"}]
    assert env[0].calls == []


def test_check_lamp_problems_are_listed(env):
    d = lamps()
    d["parts"][1]["color"] = [1, 2]
    out = run(env, "check", parts=d)
    assert out["status"] == "invalid" and any("color" in p for p in out["problems"]) and out["lamps"] == []


def test_push_wires_each_lamp_and_reports_it(env):
    model = env[0]
    out = run(env, "push", parts=lamps())
    assert out["status"] == "ok" and out["parts"] == 5 and out["missing"] == []
    assert [l["name"] for l in out["lamps"]] == ["P__run", "P__fault"]
    first = out["lamps"][0]
    assert first == {"name": "P__run", "lit": "P__run_lit", "property": "Lit", "hook": first["hook"], "verified": True}
    assert first["hook"]
    wires = [c for c in model.calls if c[0] == "e3db_lamp_wire"]
    assert [c[1] for c in wires] == [{"visual": "P__run", "lit": "P__run_lit"}, {"visual": "P__fault", "lit": "P__fault_lit"}]
    last_copy = max(i for i, c in enumerate(model.calls) if c[0] == "copy_visual")
    last_census = max(i for i, c in enumerate(model.calls) if c[0] == "e3db_group_census")
    assert min(i for i, c in enumerate(model.calls) if c[0] == "e3db_lamp_wire") > max(last_copy, last_census)
    gid = model.named("P")[0]
    kids = {model.visuals[k]["Name"]: model.visuals[k] for k in model.children_of(gid)}
    assert kids["P__run_lit"]["props"]["Visible"] is False and kids["P__run_lit"]["props"]["Material"]["Luminosity"] > 0
    assert kids["P__run"]["props"]["Material"]["Luminosity"] == 0


def test_push_without_lamps_has_no_lamps_key_and_no_wire_call(env):
    out = run(env, "push", parts=small())
    assert "lamps" not in out and env[0].count("e3db_lamp_wire") == 0


def test_push_lamp_wire_failure_is_partial(env):
    model = env[0]
    model.fail_lamp_wire = "invalid_value: 'P__run' is already wired to 'Other', not 'P__run_lit'. Nothing was written."
    out = run(env, "push", parts=lamps())
    assert out["status"] == "partial" and out["missing"] == [] and out["orphans"] == []
    assert len(out["lamps"]) == 2 and all(l["verified"] is False for l in out["lamps"])
    assert "already wired" in out["lamps"][0]["error"]
    assert any("already wired" in e for e in out["errors"])
    assert model.named("P__run_lit")  # the build itself stays in place


def test_lamps_are_not_wired_when_the_primitives_did_not_verify(env):
    model = env[0]
    model.skip_names = {"P__run_lit"}
    out = run(env, "push", parts=lamps())
    assert out["status"] == "unverified" and out["missing"] == ["P__run_lit"]
    assert model.count("e3db_lamp_wire") == 0
    assert [l["verified"] for l in out["lamps"]] == [False, False]


def test_lamp_push_twice_is_stable(env):
    run(env, "push", parts=lamps())
    out = run(env, "push", parts=lamps())
    assert out["status"] == "ok" and all(l["verified"] for l in out["lamps"])
    assert len(env[0].named("P__run")) == 1 and len(env[0].named("P__run_lit")) == 1
