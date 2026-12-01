"""e3d_pid (PRD 0018 task 5): check, plan, push, verify and tagmap against the stateful FakeModel of test_build."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import build, datafiles, guard, mcp_app, pid  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from test_build import FakeModel  # noqa: E402  (imported, not edited)

FIXTURES = Path(__file__).parent / "fixtures" / "pid"
GRAPH = "synthetic_unit.graph.json"
PLC = "synthetic_unit.plc_tags.csv"
TAGMAP = "synthetic_unit.tagmap.csv"
GROUP = "PID_synthetic_unit"


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    (data / "pid").mkdir(parents=True)
    for f in FIXTURES.iterdir():
        if f.suffix in (".json", ".csv"):
            shutil.copy(f, data / "pid" / f.name)
    model = FakeModel()
    cfg = Config(state_dir=tmp_path / "state", data_dir=data)
    return model, cfg, AuditLog(cfg.state_dir)


def run(env, action, **kw):
    model, cfg, audit = env
    return pid.run_pid(model, audit, cfg, action, **kw)


def fixture_graph() -> Dict[str, Any]:
    return json.loads((FIXTURES / GRAPH).read_text(encoding="utf-8"))


def anchors(env) -> Dict[str, str]:
    """Anchor visual full name -> node id, from the plan."""
    out = run(env, "plan", graph_file=GRAPH)
    return {f"{out['group']}__{v['visual']}": nid for nid, v in out["nodes"].items()}


# ---- registration ----

def test_pid_is_a_data_subfolder_and_a_registered_mutation_tool():
    assert "pid" in datafiles.SUBFOLDERS
    assert guard.MUTATION_ARGS["e3d_pid"] == frozenset({
        "action", "graph", "graph_file", "parts_source", "group", "sheet_width_m", "plc_tags", "plc_tags_file",
        "tagmap", "tagmap_file", "replace", "process_options", "max_new_visuals", "params", "params_file", "design",
        "loops", "writes", "property_map", "dry_run", "server", "address", "spec", "trend_file", "trend_csv", "rules",
        "timeout_s"})  # PRD 0019 task D; PRD 0020 task E adds process_options and max_new_visuals
    assert pid.MAX_FILE_BYTES == 20 * 1024 * 1024


# ---- check ----

def test_check_fixture_ok_with_mapping_table(env):
    out = run(env, "check", graph_file=GRAPH)
    assert out["status"] == "ok" and out["problems"] == [] and isinstance(out["warnings"], list)
    assert out["counts"]["Equipment"] == 5 and out["counts"]["PipeSegment"] == 17
    assert out["families"]["vessel"] == 2 and out["families"]["pump"] == 1
    assert out["unmapped"] == [] and out["unpaired_connectors"] == []
    assert "FIC-105" in {x["id"] for x in out["logic_only"]}
    assert {"node_type", "family", "model_part"} <= set(out["mapping_table"][0])
    assert {r["family"] for r in out["mapping_table"]} >= {"vessel", "pump", "placeholder"}
    assert env[0].calls == []


def test_check_lists_unmapped_kinds(env):
    data = fixture_graph()
    tank = next(n for n in data["nodes"] if n["type"] == "Equipment")
    tank["kind"] = "flux_capacitor"
    tank.get("attributes", {})["kind"] = "flux_capacitor"
    out = run(env, "check", graph=data)
    assert out["status"] == "ok" and len(out["unmapped"]) == 1 and out["families"]["placeholder"] == 1


def test_check_bad_graph_invalid(env):
    out = run(env, "check", graph={"nodes": "x"})
    assert out["status"] == "invalid" and len(out["problems"]) >= 2
    assert env[0].calls == []


# ---- plan ----

def test_plan_writes_nothing(env):
    out = run(env, "plan", graph_file=GRAPH)
    assert env[0].calls == []
    assert out["status"] == "ok" and out["group"] == GROUP
    assert out["parts_count"] == len(out["parts"]["parts"]) > 100
    assert out["parts"]["group"] == GROUP and out["parts"]["materials"]
    assert sum(out["placement"].values()) == len(out["nodes"])
    assert {"unmapped", "logic_only", "nudged", "renamed", "bounds"} <= set(out)
    assert build.check(out["parts"])["status"] == "ok"  # the list is a valid e3d_build parts list
    assert run(env, "plan", graph_file=GRAPH) == out    # deterministic


def test_plan_group_and_sheet_width_are_applied(env):
    narrow = run(env, "plan", graph_file=GRAPH, group="Unit1", sheet_width_m=20)
    wide = run(env, "plan", graph_file=GRAPH, group="Unit1", sheet_width_m=60)
    assert narrow["group"] == "Unit1" and narrow["parts"]["group"] == "Unit1"
    assert narrow["bounds"]["max"][0] < wide["bounds"]["max"][0]
    with pytest.raises(E3DError) as ei:
        run(env, "plan", graph_file=GRAPH, sheet_width_m=-1)
    assert ei.value.code == "invalid_value"
    with pytest.raises(E3DError) as ei:
        run(env, "plan", graph_file=GRAPH, group="bad__name")
    assert ei.value.code == "invalid_value"


# ---- push ----

def test_push_builds_and_verifies_every_node(env):
    model = env[0]
    plan = run(env, "plan", graph_file=GRAPH)
    out = run(env, "push", graph_file=GRAPH)
    assert out["status"] == "ok" and out["group"] == GROUP
    assert out["missing"] == [] and out["misplaced"] == [] and out["orphans"] == []
    assert out["parts"] == plan["parts_count"]
    assert len(out["nodes"]) == len(plan["nodes"]) and all(n["verified"] for n in out["nodes"])
    cov = out["coverage"]
    assert cov["nodes_total"] == cov["built"] == len(plan["nodes"]) and cov["not_built"] == 0
    gid = model.named(GROUP)[0]
    assert len(model.children_of(gid)) == plan["parts_count"]


def test_push_refuses_invalid_graph_before_any_write(env):
    with pytest.raises(E3DError) as ei:
        run(env, "push", graph={"nodes": []})
    assert ei.value.code == "invalid_value" and ei.value.state["problems"]
    assert guard.NOTHING_WRITTEN in ei.value.message
    assert env[0].calls == []


def test_push_twice_gives_the_same_census(env):
    first = run(env, "push", graph_file=GRAPH)
    census1 = build.census(env[0], GROUP)
    second = run(env, "push", graph_file=GRAPH)
    census2 = build.census(env[0], GROUP)
    assert first["status"] == second["status"] == "ok"
    key = lambda c: sorted((x["name"], x["type"], x["location"]) for x in c["children"])  # noqa: E731
    assert key(census1) == key(census2) and len(env[0].named(GROUP)) == 1


def test_push_is_not_ok_when_the_build_does_not_verify(env):
    env[0].offset = (0.5, 0.0, 0.0)
    out = run(env, "push", graph_file=GRAPH)
    assert out["status"] == "unverified" and out["misplaced"] and not all(n["verified"] for n in out["nodes"])


def test_push_replace_must_be_a_bool_and_foreign_children_refuse(env):
    with pytest.raises(E3DError):
        run(env, "push", graph_file=GRAPH, replace="yes")
    assert env[0].calls == []
    model = env[0]
    gid = model.add(GROUP, "Visual")
    model.add("stray", "BoxVisual", parent=gid)
    with pytest.raises(E3DError) as ei:
        run(env, "push", graph_file=GRAPH)
    assert ei.value.code == "invalid_value" and model.count("copy_visual") == 0
    assert run(env, "push", graph_file=GRAPH, replace=True)["status"] == "ok"


# ---- verify ----

def test_verify_after_push_is_ok_and_read_only(env):
    run(env, "push", graph_file=GRAPH)
    before = len(env[0].calls)
    out = run(env, "verify", graph_file=GRAPH)
    assert out["status"] == "ok" and out["missing"] == [] and out["misplaced"] == [] and out["orphans"] == []
    assert set(out["nodes"][0]) >= {"node_id", "visual", "verified", "observed", "expected"}
    assert all(c[0] == "e3db_group_census" for c in env[0].calls[before:])


def test_verify_reports_missing_node_after_fake_delete(env):
    run(env, "push", graph_file=GRAPH)
    model = env[0]
    name, nid = next(iter(anchors(env).items()))
    model.visuals.pop(model.named(name)[0])
    out = run(env, "verify", graph_file=GRAPH)
    assert out["status"] == "unverified" and out["missing"] == [name]
    bad = [n for n in out["nodes"] if not n["verified"]]
    assert [n["node_id"] for n in bad] == [nid] and bad[0]["observed"] is None


def test_verify_reports_misplaced_node(env):
    run(env, "push", graph_file=GRAPH)
    model = env[0]
    name, nid = list(anchors(env).items())[3]
    vid = model.named(name)[0]
    x, y, z = model.visuals[vid]["loc"]
    model.visuals[vid]["loc"] = (x + build.TOLERANCE_M / 2, y, z)  # inside the e3d_build tolerance
    assert run(env, "verify", graph_file=GRAPH)["status"] == "ok"
    model.visuals[vid]["loc"] = (x + 0.5, y, z)
    out = run(env, "verify", graph_file=GRAPH)
    assert out["status"] == "unverified" and [m["name"] for m in out["misplaced"]] == [name]
    assert out["misplaced"][0]["node_id"] == nid and out["misplaced"][0]["expected"][0] == pytest.approx(x, abs=1e-6)


def test_verify_reports_orphans_and_an_absent_group(env):
    out = run(env, "verify", graph_file=GRAPH)
    assert out["status"] == "unverified" and len(out["missing"]) == out["coverage"]["built"]
    run(env, "push", graph_file=GRAPH)
    env[0].add(f"{GROUP}__loose", "BoxVisual")
    out = run(env, "verify", graph_file=GRAPH)
    assert out["status"] == "unverified" and out["orphans"] == [f"{GROUP}__loose"]


# ---- tagmap ----

def test_tagmap_from_files_in_pid_folder(env):
    out = run(env, "tagmap", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP)
    assert out["status"] == "ok" and out["group"] == GROUP
    assert out["summary"]["matched"] == 11 and len(out["plan"]) == 11
    assert [x["node_id"] for x in out["unmatched_pid"]] == ["PT-104"]
    assert out["ambiguous"] and out["type_mismatch"] and out["unmatched_plc"]
    assert 'action="bind"' in out["note"]  # PRD 0019 task D
    assert env[0].calls == []


def test_tagmap_inline_rows(env):
    tags = [{"name": "FT_105", "data_type": "REAL"}, {"name": "X", "data_type": "BOOL"}]
    rows = [{"pid_tag": "FT-105", "plc_tag": "FT_105", "signal": "pv"}]
    out = run(env, "tagmap", graph_file=GRAPH, plc_tags=tags, tagmap=rows)
    assert out["status"] == "ok" and [m["node_id"] for m in out["matched"]] == ["FT-105"]
    assert out["matched"][0]["rule"] != "exact"  # the tag map row wins
    csv_text = "name,data_type\nFT_105,REAL\n"
    assert run(env, "tagmap", graph=fixture_graph(), plc_tags=csv_text)["summary"]["matched"] == 1  # tag map is optional


def test_tagmap_needs_a_tag_list_and_good_rows(env):
    with pytest.raises(E3DError) as ei:
        run(env, "tagmap", graph_file=GRAPH)
    assert ei.value.code == "invalid_value" and "plc_tags" in ei.value.message
    with pytest.raises(E3DError) as ei:
        run(env, "tagmap", graph_file=GRAPH, plc_tags="nme,type\nA,BOOL\n")
    assert ei.value.code == "invalid_value"
    assert env[0].calls == []


# ---- inputs ----

@pytest.mark.parametrize("name", ["../x.json", "/etc/passwd", "C:\\x.json", "missing.json"])
def test_graph_file_outside_folder_refused(env, name):
    with pytest.raises(E3DError) as ei:
        run(env, "check", graph_file=name)
    assert ei.value.code == "invalid_value" and env[0].calls == []


def test_exactly_one_graph_argument(env):
    for kw in ({}, {"graph": fixture_graph(), "graph_file": GRAPH}):
        with pytest.raises(E3DError) as ei:
            run(env, "check", **kw)
        assert ei.value.code == "invalid_value"
    assert run(env, "check", graph_file="synthetic_unit.graph")["status"] == "ok"  # .json is added to a bare name


def test_at_most_one_of_each_other_pair(env):
    with pytest.raises(E3DError) as ei:
        run(env, "tagmap", graph_file=GRAPH, plc_tags="name,data_type\n", plc_tags_file=PLC)
    assert ei.value.code == "invalid_value"
    with pytest.raises(E3DError) as ei:
        run(env, "tagmap", graph_file=GRAPH, plc_tags_file=PLC, tagmap="x", tagmap_file=TAGMAP)
    assert ei.value.code == "invalid_value"


def test_oversized_and_unreadable_files_are_refused(env, monkeypatch):
    _, cfg, _ = env
    monkeypatch.setattr(pid, "MAX_FILE_BYTES", 100)
    with pytest.raises(E3DError) as ei:
        run(env, "check", graph_file=GRAPH)
    assert ei.value.code == "invalid_value" and "MB" in ei.value.message
    monkeypatch.undo()
    (cfg.data_dir / "pid" / "broken.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(E3DError) as ei:
        run(env, "check", graph_file="broken")
    assert ei.value.code == "invalid_value"


def test_unknown_parts_source_refused(env):
    with pytest.raises(E3DError) as ei:
        run(env, "plan", graph_file=GRAPH, parts_source="gltf")
    assert ei.value.code == "invalid_value" and "primitive" in ei.value.message
    assert env[0].calls == []


def test_unknown_action_refused(env):
    with pytest.raises(E3DError) as ei:
        run(env, "explode", graph_file=GRAPH)
    assert ei.value.code == "invalid_value" and env[0].calls == []


# ---- guard, audit, registration ----

def test_guard_refuses_unknown_argument():
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_pid", {"action": "push", "dryrun": True})
    assert ei.value.code == "unknown_argument" and "replace" in ei.value.did_you_mean + ["replace"]
    guard.check_mutation("e3d_pid", {k: None for k in guard.MUTATION_ARGS["e3d_pid"]})


def test_push_writes_one_audit_line(env):
    _, cfg, _ = env
    run(env, "check", graph_file=GRAPH)
    run(env, "push", graph_file=GRAPH, group="Unit1")
    run(env, "verify", graph_file=GRAPH, group="Unit1")
    with pytest.raises(E3DError):
        run(env, "push", graph={"nodes": []})
    lines = [json.loads(x) for x in (cfg.state_dir / "audit.jsonl").read_text().splitlines()]
    assert [(l["tool"], l["target"]) for l in lines] == [
        ("e3d_pid", f"check:{GROUP}"), ("e3d_pid", "push:Unit1"), ("e3d_pid", "verify:Unit1"), ("e3d_pid", "push:inline")]
    assert [l["outcome"] for l in lines] == ["read", "ok", "read", "refused"] and lines[-1]["code"] == "invalid_value"
    assert env[2].mutations == 1  # only the push counts as a change to the model


def test_tool_is_registered_and_returns_the_error_envelope(env):
    model, cfg, _ = env
    app = mcp_app.build_app(cfg, model)

    def call(args):
        out = asyncio.run(app.call_tool("e3d_pid", args))
        content = out[0] if isinstance(out, tuple) else out
        return json.loads(content[0].text)

    assert call({"action": "check", "graph_file": GRAPH})["status"] == "ok"
    assert call({"action": "push", "graph_file": GRAPH})["status"] == "ok"
    assert call({"action": "verify", "graph_file": GRAPH})["status"] == "ok"
    err = call({"action": "push", "graph": {"nodes": []}})
    assert err["status"] == "error" and err["code"] == "invalid_value"
