"""e3d_pid with ``parts_source='tanks_and_pipes'`` (PRD 0020 task E) through ``mcp_app.build_app``.

The stateful Tanks and Pipes fake is ``TPModel`` of ``test_pid_tp_push`` (imported, not edited); ``ScriptModel`` below adds
the script tools ``process`` needs. The graph is the neutralisation unit of ``fixtures/tp``: two sources, a centrifugal
pump and a flow meter in series, a lime tank, a metering pump, a reactor with a pH analyser and a sink.
"""
from __future__ import annotations

import asyncio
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
from test_pid_bind import Rig  # noqa: E402
from test_pid_tp_push import TPModel, WRITE_LABELS  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
GRAPH = "neutralise_unit.graph.json"
PARAMS = "neutralise_unit.params.json"
GROUP = "PID_neutralise_unit"
TP = "tanks_and_pipes"
PLC_TAGS = "name,data_type\nFT_201,REAL\nP_202_SPEED,REAL\nP_201_RUN,BOOL\n"
TAGMAP = ("pid_tag,plc_tag,signal,data_type,direction,eng_lo,eng_hi,units\n"
          "FT-201,FT_201,pv,REAL,to_plc,0,30,m3/h\n"
          "P-202,P_202_SPEED,speed,REAL,from_plc,0,100,%\n")


class ScriptModel(TPModel):
    """``TPModel`` plus the script tools ``pid_process.install`` calls and a ``Config`` property on the script host."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.scripts = "E3dBridge (Project)"
        self.config_text = None

    def t_get_scripts(self, a):
        return self.scripts

    def t_create_c_sharp_project(self, a):
        host = a["options"]["Visual"]["Name"]
        if self.by_name(host) is None:
            return self.fail(f"Visual '{host}' not found.")
        self.scripts += f", {a['options']['Name']} (CSharp)"
        return {"Name": a["options"]["Name"]}

    def t_modify_source_within_project(self, a):
        return "Info: New assembly created for 'PidProcess' in cache."

    def t_e3db_set_many(self, a):
        if not any("Config" in w["properties"] for w in a["writes"]):
            return super().t_e3db_set_many(a)
        out = []
        for w in a["writes"]:
            before, self.config_text = self.config_text, w["properties"]["Config"]
            out.append({"visual": w["visual"], "results": [
                {"property": "Config", "before": before, "after": self.config_text, "written": True, "verified": True,
                 "error": None}]})
        return json.dumps(out)

    def t_e3db_get_many(self, a):
        if all(r["properties"] == ["Config"] for r in a["reads"]):
            return json.dumps([{"visual": r["visual"], "values": {"Config": self.config_text}, "error": None}
                               for r in a["reads"]])
        return super().t_e3db_get_many(a)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    (data / "pid").mkdir(parents=True)
    for name in (GRAPH, PARAMS):
        shutil.copy(FIXTURES / "tp" / name, data / "pid" / name)
    for f in (FIXTURES / "pid").iterdir():
        if f.suffix in (".json", ".csv"):
            shutil.copy(f, data / "pid" / f.name)
    return Config(state_dir=tmp_path / "state", data_dir=data)


def call(cfg: Config, up: Any, **args: Any) -> Dict[str, Any]:
    """One ``e3d_pid`` call through the real app (the tool envelope is part of what is tested)."""
    out = asyncio.run(mcp_app.build_app(cfg, up).call_tool("e3d_pid", args))
    content = out[0] if isinstance(out, tuple) else out
    return json.loads(content[0].text)


def tp_call(cfg: Config, up: Any, **args: Any) -> Dict[str, Any]:
    return call(cfg, up, graph_file=GRAPH, parts_source=TP, **args)


def audit_lines(cfg: Config) -> List[Dict[str, Any]]:
    path = cfg.state_dir / "audit.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def writes_of(model: TPModel) -> List[str]:
    return [label for label in model.labels() if label in WRITE_LABELS]


def test_plan_with_tanks_and_pipes_reports_catalog_and_connections(cfg):
    model = TPModel()
    plan = tp_call(cfg, model, action="plan", params_file=PARAMS)
    assert plan["status"] == "ok" and plan["group"] == GROUP
    assert plan["catalog"]["TK-202"] == "Tank with Level Sensor"
    assert plan["catalog"]["R-201"] == "Square Tank"
    assert plan["catalog"]["P-202"] == "Positive Displacement Pump - Maintained Motor"
    assert plan["catalog"]["FT-201"] == "Flow Meter"
    assert len(plan["connections"]) == 4 and plan["unconnectable"] == []
    mounted = {m["node_id"] for c in plan["connections"] for m in c["mounts"]}
    assert mounted == {"P-201", "FT-201", "P-202"}
    sized = {w["visual"]: w["properties"] for w in plan["size_writes"]}
    assert sized[f"{GROUP}__TK-202"]["TankRadius"] == pytest.approx(1.5)
    assert sized[f"{GROUP}__BOUNDARY_LIME_SLURRY"]["Pressure"] == pytest.approx(1000 * 9.80665 * 2.0, rel=1e-6)
    duty = {w["visual"]: w["properties"] for w in plan["duty_writes"]}
    assert duty[f"{GROUP}__P-202"]["TargetFlow"] == pytest.approx(1.0 / 3600.0, rel=1e-6)
    assert plan["size_problems"] == [] and plan["solve_status"] in ("ok", "flagged")
    checked = tp_call(cfg, model, action="check", params_file=PARAMS)
    assert checked["status"] == "ok" and checked["catalog"] == plan["catalog"]
    assert checked["connections"] == plan["connections"] and checked["size_writes"] == plan["size_writes"]
    bare = tp_call(cfg, model, action="plan")  # no sidecar: no duty, default sizes
    assert bare["duty_writes"] == [] and len(bare["connections"]) == 4
    assert model.calls == []  # nothing was asked of the model, let alone written


def test_check_with_graph_problems_lists_empty_tp_fields(cfg):
    out = call(cfg, TPModel(), action="check", graph={"nodes": []}, parts_source=TP)
    assert out["status"] == "invalid" and out["problems"]
    assert out["catalog"] == {} and out["connections"] == [] and out["size_writes"] == []


def test_push_routes_to_tp_push(cfg):
    model = TPModel()
    out = tp_call(cfg, model, action="push", params_file=PARAMS, replace=True)
    assert out["action"] == "push" and out["parts_source"] == TP and out["group"] == GROUP, out
    assert len(out["connections"]) == 4 and len(model.tp_args("connect")) == 4
    assert out["status"] in ("ok", "unverified")
    assert {m["node_id"] for m in out["mounts"]} == {"P-201", "FT-201", "P-202"}
    assert model.labels().count("e3db_reset_safe") == 2  # before the first connect and once more at the end
    assert "process_host" in {v["Name"].split("__")[-1] for v in model.visuals.values()}
    duty = [i for i in model.modify_infos() if "TargetFlow" in i.get("Properties", {})]
    assert duty and all(isinstance(v, float) for i in duty for v in i["Properties"].values())
    verify = tp_call(cfg, model, action="verify", params_file=PARAMS)
    assert verify["action"] == "verify" and len(verify["connections"]) == 4 and "mounts" in verify
    lines = audit_lines(cfg)
    assert [(l["target"], l["outcome"]) for l in lines if l["target"].startswith("push")] == [(f"push:{GROUP}", out["status"])]


def test_push_max_new_visuals_is_the_guard(cfg):
    model = TPModel()
    out = tp_call(cfg, model, action="push", params_file=PARAMS, max_new_visuals=1)
    assert out["status"] == "runaway" and out["runaway"] and len(model.tp_args("connect")) == 1
    assert [l["outcome"] for l in audit_lines(cfg)] == ["runaway"]
    bad = tp_call(cfg, TPModel(), action="push", max_new_visuals=-1)
    assert bad["status"] == "error" and bad["code"] == "invalid_value"


def test_push_refused_when_tp_is_not_loaded_writes_nothing(cfg):
    model = TPModel(loaded=False)
    out = tp_call(cfg, model, action="push", params_file=PARAMS)
    assert out["status"] == "error" and out["code"] == "invalid_value"
    assert writes_of(model) == []
    assert [l["outcome"] for l in audit_lines(cfg)] == ["refused"]


def test_start_action_runs_sequence(cfg):
    model = TPModel()
    pushed = tp_call(cfg, model, action="push", params_file=PARAMS)
    assert pushed["status"] in ("ok", "unverified"), pushed
    model.calls.clear()
    out = tp_call(cfg, model, action="start", params_file=PARAMS)
    assert out["action"] == "start" and out["group"] == GROUP
    assert [s["step"] for s in out["steps"]][0] == "reset"
    assert out["status"] == "ok" and all(s["verified"] for s in out["steps"]), out
    assert "tp:connect" not in model.labels()
    assert model.by_name(f"{GROUP}__P-201")[1]["props"]["Start"] is True
    assert audit_lines(cfg)[-1]["target"] == f"start:{GROUP}" and audit_lines(cfg)[-1]["outcome"] == "ok"
    no_sidecar = tp_call(cfg, model, action="start")
    assert no_sidecar["code"] == "invalid_value" and audit_lines(cfg)[-1]["outcome"] == "refused"


def test_process_action_installs_with_mirrors(cfg):
    model = ScriptModel()
    pushed = tp_call(cfg, model, action="push", params_file=PARAMS)
    assert pushed["status"] in ("ok", "unverified"), pushed
    out = tp_call(cfg, model, action="process", params_file=PARAMS, plc_tags=PLC_TAGS, tagmap=TAGMAP,
                  process_options={"dt_s": 0.5, "zones": {"R-201": 2}})
    assert out["status"] == "ok" and out["action"] == "process" and out["created"] is True, out
    host = f"{GROUP}__process_host"
    assert out["host"] == host and out["group"] == GROUP and out["dt_s"] == 0.5
    cfgd = json.loads(model.config_text)
    assert cfgd["schema"] == "e3d-pid-process/1" and cfgd["dt_s"] == 0.5
    assert [t["visual"] for t in cfgd["tanks"]] == [f"{GROUP}__TK-202", f"{GROUP}__R-201"]
    assert [t["zones"] for t in cfgd["tanks"]] == [1, 2]
    assert [a["visual"] for a in cfgd["analysers"]] == [f"{GROUP}__AE-201"]
    mirrors = {(m["visual"], m["from"], m["to"]): m for m in cfgd["mirrors"]}
    flow = mirrors[(f"{GROUP}__FT-201", "Flow", "Flow_PLC")]
    assert flow["scale"] == 3600.0 and flow["offset"] == 0.0
    speed = mirrors[(f"{GROUP}__P-202", "Speed", "TargetFlow")]
    assert speed["scale"] == pytest.approx(0.01 * 2.0 / 3600.0, rel=1e-6)
    assert len(mirrors) == 2 and out["mirrors"] == cfgd["mirrors"]
    readings = {(i["flow"]["visual"], i["flow"]["property"]) for t in cfgd["tanks"] for i in t["inflows"]}
    assert (f"{GROUP}__P-202", "CurrentFlow") in readings and (f"{GROUP}__BOUNDARY_LIME_SLURRY", "Flow") in readings
    created = [c for c in model.calls if c[0] == "create_c_sharp_project"]
    assert len(created) == 1 and created[0][1]["options"]["Visual"]["Name"] == host
    assert audit_lines(cfg)[-1]["target"] == f"process:{GROUP}" and audit_lines(cfg)[-1]["outcome"] == "ok"


def test_process_config_problem_writes_nothing(cfg):
    model = ScriptModel()
    for options in ({"dt_s": 0.1}, {"scalar": "not_a_scalar"}, {"colour": "red"}, {"zones": {"NOPE": 2}}):
        out = tp_call(cfg, model, action="process", params_file=PARAMS, process_options=options)
        assert out["status"] == "error" and out["code"] == "invalid_value", (options, out)
        assert out["state"]["problems"], options
    assert model.calls == [] and model.config_text is None
    assert {l["outcome"] for l in audit_lines(cfg)} == {"refused"}
    no_params = tp_call(cfg, model, action="process")
    assert no_params["code"] == "invalid_value" and model.calls == []
    # a speed row in percent with no rated flow is refused too (nothing is guessed)
    sidecar = json.loads((cfg.data_dir / "pid" / PARAMS).read_text(encoding="utf-8"))
    sidecar["nodes"]["P-202"] = {"h0_m": 10.0, "k_s2_m5": 1000.0, "speed0_frac": 0.5}
    refused = tp_call(cfg, model, action="process", params=sidecar, plc_tags=PLC_TAGS, tagmap=TAGMAP)
    assert refused["code"] == "invalid_value" and "rated flow" in refused["message"] and model.calls == []


def bind_rig() -> Rig:
    rig = Rig()
    for visual in ("FT-201", "P-201", "P-202"):
        rig.props[(f"{GROUP}__{visual}", "Name")] = {"value": f"{GROUP}__{visual}", "custom": False}
    rig.tag_types = {"FT_201": "REAL", "P_202_SPEED": "REAL", "P_201_RUN": "BOOL"}
    rig.plc = {"FT_201": "0", "P_202_SPEED": "0", "P_201_RUN": "false"}
    return rig


def test_bind_uses_mirror_for_scaled_pairs(cfg):
    rig = bind_rig()
    out = tp_call(cfg, rig, action="bind", params_file=PARAMS, plc_tags=PLC_TAGS, tagmap=TAGMAP, server="Echo1")
    assert out["status"] == "ok", out
    by_tag = {e["plc_tag"]: e for e in out["plan"]}
    flow, speed, run = by_tag["FT_201"], by_tag["P_202_SPEED"], by_tag["P_201_RUN"]
    assert (flow["property"], flow["native_property"], flow["scale"]) == ("Flow_PLC", "Flow", 3600.0)
    assert flow["mirror"] == "Flow_PLC" and flow["copy"] == {"from": "Flow", "to": "Flow_PLC"}
    assert (speed["property"], speed["native_property"]) == ("Speed", "TargetFlow")
    assert speed["scale"] == pytest.approx(0.01 * 2.0 / 3600.0, rel=1e-6)
    assert (run["property"], run["native_property"], run["scale"]) == ("Start", "Start", 1.0) and "mirror" not in run
    bound = {(b["VisualName"], b["PropertyName"]): b["TagName"] for b in rig.bindings}
    assert bound[(f"{GROUP}__FT-201", "Flow_PLC")] == "FT_201"
    assert bound[(f"{GROUP}__P-202", "Speed")] == "P_202_SPEED"
    assert bound[(f"{GROUP}__P-201", "Start")] == "P_201_RUN"
    assert not any(p in ("Flow", "TargetFlow") for _, p in bound)  # the native properties are never bound
    assert {c["property"] for c in out["created_properties"]} >= {"Flow_PLC", "Speed"}
    # the tagmap action is the plain 0018 plan: it binds nothing and names no mirror
    plain = tp_call(cfg, FakeModel(), action="tagmap", plc_tags=PLC_TAGS, tagmap=TAGMAP)
    assert plain["status"] == "ok" and all("mirror" not in e for e in plain["plan"])


def test_primitive_source_unchanged_and_refuses_start_and_process(cfg):
    model = FakeModel()
    plan = call(cfg, model, action="plan", graph_file="synthetic_unit.graph.json")
    assert plan["status"] == "ok" and plan["group"] == "PID_synthetic_unit"
    assert not {"catalog", "connections", "unconnectable", "size_writes", "duty_writes"} & set(plan)
    checked = call(cfg, model, action="check", graph_file="synthetic_unit.graph.json")
    assert not {"catalog", "connections", "unconnectable", "size_writes", "duty_writes"} & set(checked)
    assert model.calls == []
    for action in ("start", "process"):
        for source in ({}, {"parts_source": "primitive"}):
            out = call(cfg, model, action=action, graph_file="synthetic_unit.graph.json", params_file=PARAMS, **source)
            assert out["status"] == "error" and out["code"] == "invalid_value", out
            assert TP in out["message"] and action in out["message"]
    assert model.calls == []
    assert [l["outcome"] for l in audit_lines(cfg)][-4:] == ["refused"] * 4
    pushed = call(cfg, model, action="push", graph_file="synthetic_unit.graph.json")  # the 0018 push, as before
    assert pushed["status"] == "ok" and "parts_source" not in pushed and "e3db_tp" not in [c[0] for c in model.calls]


def test_new_arguments_registered_with_guard(cfg):
    args = list(pid.ARGUMENTS)
    i = args.index("replace")
    assert args[i + 1:i + 3] == ["process_options", "max_new_visuals"] and args[i + 3] == "params"
    assert "start" in pid.PID_ACTIONS and "process" in pid.PID_ACTIONS
    assert {"start", "process"} <= set(pid.WRITING_ACTIONS)
    assert pid.PID_ACTIONS[-2:] == ("start", "process")
    assert guard.MUTATION_ARGS["e3d_pid"] == frozenset(pid.ARGUMENTS) and len(set(args)) == len(args)
    tool = next(t for t in asyncio.run(mcp_app.build_app(cfg, FakeModel()).list_tools()) if t.name == "e3d_pid")
    props = list(tool.inputSchema["properties"])
    assert set(props) == set(pid.ARGUMENTS) and props == args  # the signature lists exactly the same names, in order
    assert tool.inputSchema["properties"]["max_new_visuals"]["default"] is None
    guard.check_mutation("e3d_pid", {k: None for k in pid.ARGUMENTS})
    with pytest.raises(Exception) as ei:
        guard.check_mutation("e3d_pid", {"action": "push", "process_option": {}})
    assert getattr(ei.value, "code", None) == "unknown_argument" and "process_options" in ei.value.did_you_mean
    desc = tool.description or ""
    assert "solve, tune, push, apply, bind, loopcheck, record, rules" in desc
    unknown = tp_call(cfg, FakeModel(), action="explode")
    assert unknown["code"] == "invalid_value" and "start" in unknown["hint"] and "process" in unknown["hint"]
