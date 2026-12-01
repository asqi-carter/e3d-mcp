"""e3d_pid actions of PRD 0019 task D (solve, tune, apply, bind, loopcheck, record, rules) through ``mcp_app.build_app``.

The upstream fakes are the ones of the task A to C tests, imported and not edited: ``Rig`` (test_pid_bind), ``FakeUpstream``
(test_trend), ``FakeSetMany`` (test_pid_apply) and ``FakeModel`` (test_build).
"""
from __future__ import annotations

import asyncio
import csv
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import guard, mcp_app, pid  # noqa: E402
from service.config import Config  # noqa: E402
from test_build import FakeModel  # noqa: E402  (imported, not edited)
from test_pid_apply import FakeSetMany  # noqa: E402
from test_pid_bind import Rig  # noqa: E402
from test_rules import FAILING, RULES, SETTLED  # noqa: E402
from test_trend import FakeUpstream as TrendUpstream  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
GRAPH = "synthetic_unit.graph.json"
PLC = "synthetic_unit.plc_tags.csv"
TAGMAP = "synthetic_unit.tagmap.csv"
PARAMS = "params_synthetic_unit.json"
GROUP = "PID_synthetic_unit"
NEW_ARGS = ("params", "params_file", "design", "loops", "writes", "property_map", "dry_run", "server", "address", "spec",
            "trend_file", "trend_csv", "rules", "timeout_s")
LOOPS = ["LOOP:F-105", "LOOP:L-101", "LOOP:T-106"]


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    (data / "pid").mkdir(parents=True)
    (data / "trends").mkdir()
    for f in (FIXTURES / "pid").iterdir():
        if f.suffix in (".json", ".csv"):
            shutil.copy(f, data / "pid" / f.name)
    shutil.copy(FIXTURES / "process" / PARAMS, data / "pid" / PARAMS)
    shutil.copy(FIXTURES / "trend" / "settled.csv", data / "trends" / "settled.csv")
    shutil.copy(FIXTURES / "trend" / "failing.csv", data / "trends" / "failing.csv")
    return Config(state_dir=tmp_path / "state", data_dir=data)


def call(cfg: Config, up: Any, **args: Any) -> Dict[str, Any]:
    """One ``e3d_pid`` call through the real app (the tool envelope is part of what is tested)."""
    out = asyncio.run(mcp_app.build_app(cfg, up).call_tool("e3d_pid", args))
    content = out[0] if isinstance(out, tuple) else out
    return json.loads(content[0].text)


def audit_lines(cfg: Config) -> List[Dict[str, Any]]:
    path = cfg.state_dir / "audit.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def plan_visuals(cfg: Config) -> Dict[str, str]:
    """Group-prefixed visual name of every bind-plan entry's node, from the real tagmap action."""
    out = call(cfg, FakeModel(), action="tagmap", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP)
    assert out["status"] == "ok", out
    return {e["pid_tag"]: f"{GROUP}__{e['visual']}" for e in out["plan"] if e["visual"]}


def bind_rig(cfg: Config) -> Rig:
    """A ``Rig`` that has the plan's visuals and the fixture controller tags."""
    rig = Rig()
    for visual in set(plan_visuals(cfg).values()):
        rig.props[(visual, "Name")] = {"value": visual, "custom": False}
    with open(cfg.data_dir / "pid" / PLC, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rig.tag_types = {r["name"]: r["data_type"] for r in rows}
    rig.plc = {r["name"]: "false" if r["data_type"] == "BOOL" else "0" for r in rows}
    return rig


def solve_args() -> Dict[str, Any]:
    return {"graph_file": GRAPH, "params_file": PARAMS}


# ---- solve, tune (read-only, no upstream) ----

def test_solve_action_returns_flags_and_params_out(cfg):
    up = FakeModel()
    out = call(cfg, up, action="solve", **solve_args())
    assert out["status"] == "ok" and out["ok"] is True and out["flags"] == []
    assert out["run_flows_m3h"]["RUN:E00013"] == pytest.approx(12.0, abs=1e-6)
    assert out["params_out"]["schema"] == "e3d-process-params/1"
    assert out["params_out"]["nodes"]["FV-105"]["opening0_frac"] == pytest.approx(0.719, abs=0.01)
    # a design that the pump cannot meet is a flag, not an error, and params_out is still returned
    hard = call(cfg, up, action="solve", **solve_args(), design={"setpoints": {"LOOP:F-105": 500.0}})
    assert hard["status"] == "flagged" and hard["flags"] and {"flag", "node", "message"} <= set(hard["flags"][0])
    assert "params_out" in hard
    # inline sidecar gives the same answer as the file
    inline = json.loads((cfg.data_dir / "pid" / PARAMS).read_text())
    again = call(cfg, up, action="solve", graph_file=GRAPH, params=inline)
    assert again["chain_flows_m3h"] == out["chain_flows_m3h"]
    assert up.calls == []


def test_solve_and_tune_refuse_missing_or_bad_sidecar(cfg):
    up = FakeModel()
    none = call(cfg, up, action="solve", graph_file=GRAPH)
    assert none["status"] == "error" and none["code"] == "invalid_value" and "params" in none["message"]
    both = call(cfg, up, action="tune", graph_file=GRAPH, params_file=PARAMS, params={"nodes": {}})
    assert both["code"] == "invalid_value"
    bad = call(cfg, up, action="solve", graph_file=GRAPH, params={"schema": "e3d-process-params/1", "nodes": {"TK-101": {"diameter_m": -1}}})
    assert bad["code"] == "invalid_value" and bad["state"]["problems"]
    assert up.calls == []


def test_tune_action_returns_gains_per_loop(cfg):
    up = FakeModel()
    out = call(cfg, up, action="tune", **solve_args())
    assert out["status"] == "ok" and sorted(out["loops"]) == LOOPS
    for lid in LOOPS:
        loop = out["loops"][lid]
        assert loop["gains"]["kc"] > 0 and loop["gains"]["ti_s"] > 0 and {"settled", "overshoot_frac"} <= set(loop["check"])
    one = call(cfg, up, action="tune", **solve_args(), loops=["LOOP:L-101"])
    assert sorted(one["loops"]) == ["LOOP:L-101"]
    unknown = call(cfg, up, action="tune", **solve_args(), loops=["LOOP:NOPE"])
    assert unknown["status"] == "error" and unknown["code"] == "invalid_value"
    assert up.calls == []


# ---- apply ----

def test_apply_action_one_set_many(cfg):
    up = FakeSetMany()
    out = call(cfg, up, action="apply", writes={"V1": {"Level": 41.5}, "V2": {"Speed": 3, "Run": True}})
    assert [c[0] for c in up.calls] == ["e3db_set_many"]
    assert out["status"] == "ok" and out["action"] == "apply" and out["written"] == 3 and out["verified"] == 3
    # dry run reaches the bridge as dryRun and writes nothing
    dry = call(cfg, up, action="apply", writes={"V1": {"Level": 1}}, dry_run=True)
    assert dry["dry_run"] is True and dry["written"] == 0 and up.calls[-1][1]["dryRun"] is True
    assert up.visuals["V1"]["Level"] == "41.5"
    # an unknown property refuses the whole call
    bad = call(cfg, up, action="apply", writes={"V1": {"Nope": 1}})
    assert bad["status"] == "error" and bad["code"] == "invalid_value"
    nothing = call(cfg, up, action="apply")
    assert nothing["code"] == "invalid_value"
    # outcomes: the live apply is a mutation, the dry run and the refusals are not
    assert [(l["tool"], l["target"], l["outcome"]) for l in audit_lines(cfg)][:2] == [
        ("e3d_pid", "apply:writes", "ok"), ("e3d_pid", "apply:writes", "read")]


def test_apply_action_from_sidecar_reports_unmapped_fields(cfg):
    visuals = plan_visuals_for_nodes(cfg)
    up = FakeSetMany({v: {"Volume": "0", "Head": "0"} for v in visuals.values()})
    pmap = {"vessel": {"height_m": "Volume"}, "pump": {"h0_m": "Head"}}
    out = call(cfg, up, action="apply", graph_file=GRAPH, params_file=PARAMS, property_map=pmap)
    assert out["status"] == "ok" and len(up.calls) == 1 and out["group"] == GROUP
    assert out["unmapped_fields"] and {"node_id", "family", "field", "reason"} <= set(out["unmapped_fields"][0])
    written = {(r["visual"], r["property"]) for r in out["results"]}
    assert (visuals["P-101"], "Head") in written
    none = call(cfg, up, action="apply", graph_file=GRAPH, params_file=PARAMS, property_map={})
    assert none["code"] == "invalid_value" and none["state"]["unmapped_fields"]
    both = call(cfg, up, action="apply", graph_file=GRAPH, params_file=PARAMS, property_map=pmap, writes={"V": {"P": 1}})
    assert both["code"] == "invalid_value"


def plan_visuals_for_nodes(cfg: Config) -> Dict[str, str]:
    """``{node_id: group-prefixed anchor visual}`` from the real plan."""
    out = call(cfg, FakeModel(), action="plan", graph_file=GRAPH)
    return {nid: f"{out['group']}__{v['visual']}" for nid, v in out["nodes"].items()}


# ---- bind, loopcheck ----

def test_bind_action_one_disconnect_connect_cycle(cfg):
    rig = bind_rig(cfg)
    out = call(cfg, rig, action="bind", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP, server="Echo1")
    assert out["status"] == "ok" and out["action"] == "bind" and out["group"] == GROUP, out
    assert out["bound"] == 11 and out["skipped"] == []
    assert rig.count("disconnect_server") == 1 and rig.count("connect_server") == 1 and rig.count("bind_properties") == 1
    assert rig.count("e3db_load_tags") == 1 and rig.count("create_custom_properties") == 1
    assert len(rig.bindings) == 11 and rig.servers["Echo1"]["state"] == "Connected"
    # the bound visuals carry the group prefix push builds
    assert {b["VisualName"] for b in rig.bindings} <= set(plan_visuals(cfg).values())
    # the 0018 unmatched lists come back unchanged
    for key in ("matched", "ambiguous", "conflicts", "type_mismatch", "unmatched_pid", "unmatched_plc", "logic_only",
                "tagmap_unused", "summary"):
        assert key in out
    assert [x["node_id"] for x in out["unmatched_pid"]] == ["PT-104"]
    # a second bind reports every pair already bound and does not bind again
    again = call(cfg, rig, action="bind", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP, server="Echo1")
    assert again["already_bound"] == 11 and rig.count("bind_properties") == 1
    assert [(l["target"], l["outcome"]) for l in audit_lines(cfg) if l["target"].startswith("bind:")] == [
        (f"bind:{GROUP}", "ok"), (f"bind:{GROUP}", "ok")]


def test_bind_needs_a_tag_list_and_a_known_server(cfg):
    rig = bind_rig(cfg)
    no_server = call(cfg, rig, action="bind", graph_file=GRAPH, plc_tags_file=PLC)
    assert no_server["code"] == "invalid_value" and "server" in no_server["message"] and rig.calls == []
    no_tags = call(cfg, rig, action="bind", graph_file=GRAPH, server="Echo1")
    assert no_tags["status"] == "error" and no_tags["code"] == "invalid_value" and "plc_tags" in no_tags["message"]
    unknown = call(cfg, rig, action="bind", graph_file=GRAPH, plc_tags_file=PLC, server="Nope")
    assert unknown["status"] == "error" and unknown["code"] == "unknown_argument"
    assert rig.count("bind_properties") == 0 and rig.bindings == []


def test_loopcheck_action_reports_per_pair(cfg):
    rig = bind_rig(cfg)
    assert call(cfg, rig, action="bind", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP, server="Echo1")["status"] == "ok"
    out = call(cfg, rig, action="loopcheck", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP, server="Echo1")
    assert out["action"] == "loopcheck" and out["group"] == GROUP and out["status"] == "ok", out
    assert out["passed"] == 11 and out["failed"] == 0 and out["restored"] is True
    assert len(out["pairs"]) == 11
    assert {"pid_tag", "plc_tag", "visual", "property", "direction", "wrote", "model_value", "plc_value", "match"} <= set(out["pairs"][0])
    assert rig.count("e3db_run_for") == 1
    # one broken link shows up on its own pair only
    rig.plc["TT_106_PV"] = "-5"
    rig.broken_links.add("TT_106_PV")
    broken = call(cfg, rig, action="loopcheck", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP, server="Echo1")
    assert broken["status"] == "failed" and broken["failed"] == 1
    assert [p["plc_tag"] for p in broken["pairs"] if not p["match"]] == ["TT_106_PV"]
    with_address = call(cfg, rig, action="loopcheck", graph_file=GRAPH, plc_tags_file=PLC, server="Echo1",
                        address="logixecho://127.0.0.1/Ctl/Chassis")
    assert with_address["code"] == "invalid_value"


# ---- record, rules ----

def test_record_action_writes_trend_csv(cfg):
    up = TrendUpstream()
    spec = {"name": "run1", "duration_s": 1.0, "sample_s": 0.25,
            "properties": [{"visual": "Tank", "property": "Level"}, {"visual": "Valve", "property": "Opening"}],
            "tags": [{"server": "Tag2", "tag": "Pump.Run"}],
            "events": [{"t_s": 0.5, "kind": "set", "visual": "Valve", "property": "Opening", "value": 80, "label": "open"}]}
    out = call(cfg, up, action="record", spec=spec)
    assert out["status"] == "ok" and out["action"] == "record" and out["complete"] is True and out["rows"] == 5, out
    path = cfg.data_dir / "trends" / "run1.csv"
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 5 and [r["event"] for r in rows if r["event"]] == ["open"]
    assert {"t_s", "Tank.Level", "Valve.Opening", "Tag2.Pump.Run"} <= set(rows[0])
    # the same name again is refused; sample_s must be a binary fraction; timeout_s fills the spec
    again = call(cfg, up, action="record", spec=spec)
    assert again["status"] == "error" and again["code"] == "invalid_value"
    bad = call(cfg, up, action="record", spec={**spec, "name": "run2", "sample_s": 0.1})
    assert bad["code"] == "invalid_value" and "sample_s" in bad["message"]
    assert not (cfg.data_dir / "trends" / "run2.csv").exists()
    third = call(cfg, up, action="record", spec={**spec, "name": "run3"}, timeout_s=60)
    assert third["status"] == "ok"
    assert call(cfg, up, action="record")["code"] == "invalid_value"
    lines = audit_lines(cfg)
    assert [(l["target"], l["outcome"]) for l in lines] == [
        ("record:run1", "ok"), ("record:run1", "error"), ("record:run2", "error"), ("record:run3", "ok"),
        ("record:record", "refused")]


def test_rules_action_reads_trend_file(cfg):
    up = FakeModel()
    ok = call(cfg, up, action="rules", trend_file="settled", rules=RULES)
    assert ok["status"] == "pass" and ok["action"] == "rules" and ok["failed"] == 0 and ok["rows"] > 0, ok
    bad = call(cfg, up, action="rules", trend_file="failing.csv", rules=RULES)
    assert bad["status"] == "fail" and bad["failed"] >= 1 and bad["worst_offenders"]
    assert bad["results"][0].get("suggestion") is not None or any(r.get("suggestion") for r in bad["results"])
    inline = call(cfg, up, action="rules", trend_csv=FAILING, rules=RULES)
    assert inline["failed"] == bad["failed"]
    assert call(cfg, up, action="rules", trend_csv=SETTLED, rules=RULES)["status"] == "pass"
    both = call(cfg, up, action="rules", trend_file="settled", trend_csv=SETTLED, rules=RULES)
    assert both["code"] == "invalid_value"
    escape = call(cfg, up, action="rules", trend_file="../pid/synthetic_unit.graph.json", rules=RULES)
    assert escape["status"] == "error" and escape["code"] == "invalid_value"
    assert up.calls == []


# ---- unchanged actions, registration, read-only ----

def test_primitive_push_unchanged(cfg):
    model = FakeModel()
    plan = call(cfg, model, action="plan", graph_file=GRAPH)
    out = call(cfg, model, action="push", graph_file=GRAPH)
    assert out["status"] == "ok" and out["group"] == GROUP and out["action"] == "push"
    assert out["missing"] == [] and out["misplaced"] == [] and out["orphans"] == []
    assert out["parts"] == plan["parts_count"] and all(n["verified"] for n in out["nodes"])
    gid = model.named(GROUP)[0]
    assert len(model.children_of(gid)) == plan["parts_count"]
    verify = call(cfg, model, action="verify", graph_file=GRAPH)
    assert verify["status"] == "ok" and verify["coverage"]["not_built"] == 0
    assert set(call(cfg, model, action="check", graph_file=GRAPH)) >= {"status", "problems", "warnings", "counts", "families",
                                                                      "unmapped", "logic_only", "unpaired_connectors",
                                                                      "mapping_table"}
    tagmap = call(cfg, model, action="tagmap", graph_file=GRAPH, plc_tags_file=PLC, tagmap_file=TAGMAP)
    assert tagmap["summary"]["matched"] == 11 and 'action="bind"' in tagmap["note"]
    lines = audit_lines(cfg)
    assert [(l["target"], l["outcome"]) for l in lines if "push" in l["target"]] == [(f"push:{GROUP}", "ok")]
    err = call(cfg, model, action="push", graph={"nodes": []})
    assert err["status"] == "error" and err["code"] == "invalid_value"
    assert call(cfg, model, action="explode", graph_file=GRAPH)["code"] == "invalid_value"


def test_new_arguments_registered_with_guard(cfg):
    assert tuple(pid.ARGUMENTS[-len(NEW_ARGS):]) == NEW_ARGS
    assert guard.MUTATION_ARGS["e3d_pid"] == frozenset(pid.ARGUMENTS)
    tool = next(t for t in asyncio.run(mcp_app.build_app(cfg, FakeModel()).list_tools()) if t.name == "e3d_pid")
    assert set(tool.inputSchema["properties"]) == set(guard.MUTATION_ARGS["e3d_pid"])
    guard.check_mutation("e3d_pid", {k: None for k in pid.ARGUMENTS})
    with pytest.raises(Exception) as ei:
        guard.check_mutation("e3d_pid", {"action": "solve", "param": {}})
    assert getattr(ei.value, "code", None) == "unknown_argument" and "params" in ei.value.did_you_mean
    # one audit line per call, including the refusal
    model = FakeModel()
    before = len(audit_lines(cfg))
    call(cfg, model, action="solve", **solve_args())
    call(cfg, model, action="rules", trend_file="settled", rules=RULES)
    call(cfg, model, action="apply")
    lines = audit_lines(cfg)[before:]
    assert [(l["tool"], l["outcome"]) for l in lines] == [("e3d_pid", "read"), ("e3d_pid", "read"), ("e3d_pid", "refused")]
    assert lines[0]["target"] == f"solve:{GROUP}" and lines[1]["target"] == "rules:settled"


def test_read_only_actions_make_no_mutating_upstream_call(cfg):
    model = FakeModel()
    mutating = {"modify_visual", "copy_visual", "delete_visual", "add_catalog_item", "e3db_lamp_wire", "e3db_set_many",
                "e3db_run_for", "e3db_force_tag", "e3db_reset_safe", "bind_properties", "connect_server", "disconnect_server",
                "create_custom_properties", "e3db_load_tags", "e3db_binding_access"}
    pushed = {"action": "push", "graph_file": GRAPH}
    assert call(cfg, model, **pushed)["status"] == "ok"
    model.calls.clear()
    for args in ({"action": "check", "graph_file": GRAPH}, {"action": "plan", "graph_file": GRAPH},
                 {"action": "verify", "graph_file": GRAPH},
                 {"action": "tagmap", "graph_file": GRAPH, "plc_tags_file": PLC, "tagmap_file": TAGMAP},
                 {"action": "solve", **solve_args()}, {"action": "tune", **solve_args()},
                 {"action": "rules", "trend_file": "settled", "rules": RULES}):
        out = call(cfg, model, **args)
        assert out.get("status") != "error", (args["action"], out)
    used = {c[0] for c in model.calls}
    assert used and not (used & mutating), used & mutating
    assert used <= {"enumerate_document", "find_visual", "e3db_group_census"}, used
    # a dry-run apply reaches the bridge only as a validation
    fake = FakeSetMany()
    call(cfg, fake, action="apply", writes={"V1": {"Level": 1}}, dry_run=True)
    assert fake.calls and all(a["dryRun"] is True for _, a in fake.calls) and fake.visuals["V1"]["Level"] == "0"
    # none of the read-only actions counts as a model change in the audit
    lines = audit_lines(cfg)
    assert [l["outcome"] for l in lines[1:]] == ["read"] * 8
