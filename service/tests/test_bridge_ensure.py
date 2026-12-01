"""e3d_bridge status/ensure against a stateful fake upstream (compile, restart, health polling)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge, document, mcp_app  # noqa: E402
from service.audit import AuditLog, counts_as_mutation, parse_ts  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

GOOD = {"bridge_version": bridge.BRIDGE_MIN_VERSION, "features": list(bridge.REQUIRED_FEATURES)}
OLD = {"bridge_version": "0.0.1", "features": ["e3db_health", "e3db_restart_mcp"]}
BRIDGE_ONLY = "E3dBridge (Project), E3dBridgeRestart (Project)"
OTHER_TESTS = "E3dBridge (Project), E3dBridgeRestart (Project), PlantTests (Project), Helper (CSharp), Glue (JScript)"


@pytest.fixture(autouse=True)
def arm_dir(tmp_path, monkeypatch):
    """Point the module's arm-file directory at a temp dir so no test touches %LOCALAPPDATA%."""
    d = tmp_path / "arm"
    monkeypatch.setattr(bridge, "ARM_DIR", d)
    return d


class BridgeFake(FakeUpstream):
    """Upstream whose bridge state changes: ``installed`` is what e3db_health reports (None = absent).

    A clean compile stages ``GOOD``; it goes live on e3db_restart_mcp, on a run_scripted_tests that runs an armed
    E3dBridgeRestart test, or after ``manual_restart_after`` tools/list calls (the operator pressing Stop/Start).

    ``scripts`` is the get_scripts reply text (``scripts_fail`` makes the call fail); ``compile_replies`` maps a
    project name to its own compile reply; ``swallow_nonce`` makes the restart test fire without printing its nonce.
    ``arm_dir`` is where the fake looks for the arm file (default: the module's ARM_DIR at call time).

    ``visuals`` (names, in enumerate_document order) switches on the project-creation model: compiling a project
    that get_scripts does not list gives ``No matching script found``, and create_c_sharp_project hosts one script
    per visual (``script_hosts`` already have one; ``create_replies`` maps a host to a canned reply text).
    """

    def __init__(self, installed: Optional[Dict[str, Any]], compile_reply: str = "Build succeeded",
                 manual_restart_after: Optional[int] = None, scripts: Any = BRIDGE_ONLY,
                 scripts_fail: bool = False, compile_replies: Optional[Dict[str, str]] = None,
                 swallow_nonce: bool = False, arm_dir: Optional[Path] = None,
                 visuals: Optional[List[str]] = None, script_hosts: Optional[List[str]] = None,
                 create_replies: Optional[Dict[str, str]] = None) -> None:
        super().__init__()
        self.installed = installed
        self.staged: Optional[Dict[str, Any]] = None
        self.compile_reply = compile_reply
        self.compile_replies = compile_replies or {}
        self.manual_restart_after = manual_restart_after
        self.scripts = scripts
        self.scripts_fail = scripts_fail
        self.swallow_nonce = swallow_nonce
        self.arm_dir = arm_dir
        self.visuals = visuals
        self.script_hosts = list(script_hosts or [])
        self.create_replies = create_replies or {}
        self.created: List[Dict[str, Any]] = []  # create_c_sharp_project arguments, in call order
        self.doc_path = "C:\\demos\\doc.demo3d"
        self.ai_modified = False  # e3db_status.document.ai_modified
        self.needs_save: Any = "absent"  # e3db_status.document.needs_save: bool, None (null) or "absent" (key missing)
        self.status_fail = False  # e3db_status answers with an error
        self.lists = 0
        self.compiled: List[str] = []
        self.test_runs: List[Dict[str, Any]] = []  # one per run_scripted_tests call
        self.arm_seen: List[Dict[str, Any]] = []  # arm-file contents seen at each run_scripted_tests call

    def _run_tests(self) -> str:
        """Emulate run_scripted_tests: every Project runs; an armed E3dBridgeRestart test restarts the server."""
        listed = [e.rsplit(" (", 1)[0] for e in str(self.scripts).split(", ") if e.endswith("(Project)")]
        self.test_runs.append({"projects": listed})
        entries = [{"ScriptName": name, "XmlOutput": "<test-run/>", "Log": ""} for name in listed]
        path = (self.arm_dir or bridge.ARM_DIR) / bridge.ARM_FILE_NAME
        if "E3dBridgeRestart" in self.compiled and path.exists():
            arm = json.loads(path.read_text())
            self.arm_seen.append(arm)
            path.unlink()  # the test deletes the file when it fires
            if self.staged and not self.swallow_nonce:  # swallow_nonce models a test that did not fire
                self.installed, self.staged = self.staged, None
            if not self.swallow_nonce:
                for e in entries:
                    if e["ScriptName"] == "E3dBridgeRestart":
                        e["Log"] = f"e3d-bridge-restart nonce={arm['nonce']}\n"
        return json.dumps({"Result": entries})

    def _text(self, req_id: Any, text: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}]}}

    def _bridge(self, req_id: Any, payload: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": bridge_ok(payload)}

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        method, rid = msg.get("method"), msg.get("id")
        if method == "tools/list":
            self.requests.append(msg)
            self.lists += 1
            if self.staged and self.manual_restart_after and self.lists >= self.manual_restart_after:
                self.installed, self.staged = self.staged, None
            names = ["get_capabilities", "modify_source_within_project"]
            if self.installed:
                names += ["e3db_health", "e3db_restart_mcp"]
            body = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": n} for n in names]}}
            return self._reply(request, body, "sse")
        if method == "tools/call":
            name = msg["params"]["name"]
            if name == "e3db_health":
                self.requests.append(msg)
                return self._reply(request, self._bridge(rid, self.installed), "sse")
            if name == "e3db_status":
                self.requests.append(msg)
                if self.status_fail:
                    return self._reply(request, {"jsonrpc": "2.0", "id": rid, "result": bridge_fail("app_not_responding", "down")}, "sse")
                doc = {"name": "doc", "path": self.doc_path, "ai_modified": self.ai_modified}
                if self.needs_save != "absent":
                    doc["needs_save"] = self.needs_save
                return self._reply(request, self._bridge(rid, {"document": doc}), "sse")
            if name == "modify_source_within_project":
                self.requests.append(msg)
                project = msg["params"]["arguments"]["script"]["Name"]
                reply = self.compile_replies.get(project, self.compile_reply)
                if self.visuals is not None and f"{project} (" not in str(self.scripts):
                    reply = json.dumps({"ErrorMessage": "No matching script found"})
                if "error CS" not in reply:
                    self.compiled.append(project)
                return self._reply(request, self._text(rid, reply), "sse")
            if name == "get_scripts":
                self.requests.append(msg)
                if self.scripts_fail:
                    return self._reply(request, self._text(rid, json.dumps({"ErrorMessage": "AllowScriptRead denied"})), "sse")
                return self._reply(request, self._text(rid, self.scripts), "sse")
            if name == "enumerate_document" and self.visuals is not None:
                self.requests.append(msg)
                items = [{"Name": v, "Id": str(i)} for i, v in enumerate(self.visuals)]
                return self._reply(request, self._text(rid, json.dumps({"Result": items})), "sse")
            if name == "create_c_sharp_project":
                self.requests.append(msg)
                opts = msg["params"]["arguments"]["options"]
                host = opts["Visual"]["Name"]
                self.created.append(opts)
                if host in self.create_replies:
                    return self._reply(request, self._text(rid, self.create_replies[host]), "sse")
                if host in self.script_hosts:
                    return self._reply(request, self._text(rid, json.dumps({"ErrorMessage": "Visual already has a script"})), "sse")
                self.script_hosts.append(host)
                entry = f"{opts['Name']} (Project)"
                self.scripts = f"{self.scripts}, {entry}" if self.scripts else entry
                result = {"Name": opts["Name"], "Type": 0, "Sources": [{"Name": f"{opts['Name']}.cs", "Source": "..."}]}
                return self._reply(request, self._text(rid, json.dumps({"Result": result})), "sse")
            if name == "run_scripted_tests":
                self.requests.append(msg)
                return self._reply(request, self._text(rid, self._run_tests()), "sse")
            if name == "e3db_restart_mcp":
                self.requests.append(msg)
                if self.staged:
                    self.installed, self.staged = self.staged, None
                return self._reply(request, self._bridge(rid, {"restart_in_ms": 1500}), "sse")
        return super().handler(request)

    def compile_args(self) -> List[Dict[str, Any]]:
        return [r["params"]["arguments"] for r in self.requests
                if r.get("method") == "tools/call" and r["params"]["name"] == "modify_source_within_project"]

    def compile_names(self) -> List[str]:
        """Names of the projects compiled, in call order."""
        return [a["script"]["Name"] for a in self.compile_args()]

    def compiled_ok(self) -> None:
        """Called by tests that expect a clean compile to stage the current bridge."""
        self.staged = dict(GOOD)


def make(installed, **kw):
    fake = BridgeFake(installed, **kw)
    return fake, Upstream("http://fake/mcp", client=fake.client())


def ensure(up, **kw):
    ticks = {"t": 0.0}

    def sleep(s: float) -> None:
        ticks["t"] += s

    return bridge.ensure_bridge(up, sleep=sleep, clock=lambda: ticks["t"], **kw)


ERRORS = [f"E3dBridge.cs({i},5): error CS{1000 + i}: boom {i}" for i in range(1, 15)]


def test_ensure_compile_error_refuses_without_restart():
    fake, up = make(OLD, compile_reply="Build FAILED\n" + "\n".join(ERRORS) + "\n14 Error(s)")
    with pytest.raises(E3DError) as ei:
        ensure(up)
    err = ei.value
    assert err.code == "bridge_compile_failed"
    assert err.state["errors"] == ERRORS[:10] and err.state["total_errors"] == 14
    assert "CS1011" not in err.message
    assert "e3db_restart_mcp" not in fake.tool_calls()
    assert "tools/list" not in fake.methods()[fake.methods().index("tools/call", 1):]  # no polling after the failure


def test_ensure_compile_error_in_error_message_field_is_detected():
    fake, up = make(None)
    fake.compile_reply = json.dumps({"ErrorMessage": "x.cs(1,1): error CS0305: nope"})
    with pytest.raises(E3DError) as ei:
        ensure(up)
    assert ei.value.code == "bridge_compile_failed" and fake.tool_calls().count("e3db_restart_mcp") == 0


def test_ensure_is_noop_when_status_ok():
    fake, up = make(GOOD)
    out = ensure(up)
    assert out["status"] == "ok" and out["changed"] is False and out["bridge_version"] == bridge.BRIDGE_MIN_VERSION
    assert "modify_source_within_project" not in fake.tool_calls()
    assert "e3db_restart_mcp" not in fake.tool_calls()


def test_ensure_sends_bundled_sources_and_restarts_old_bridge():
    fake, up = make(OLD)
    fake.compiled_ok()
    out = ensure(up)
    assert out["status"] == "ok" and out["changed"] is True
    (args,) = fake.compile_args()
    script = args["script"]
    assert script["Name"] == "E3dBridge" and script["Type"] == 0
    assert [s["Name"] for s in script["Sources"]] == ["E3dBridge.cs", "E3dBridge.csproj"]
    assert "BridgeVersion" in script["Sources"][0]["Source"] and "<Project" in script["Sources"][1]["Source"]
    assert fake.tool_calls().count("e3db_restart_mcp") == 1


def test_ensure_without_bridge_polls_until_operator_restarts():
    fake, up = make(None, manual_restart_after=4, scripts=OTHER_TESTS)
    fake.compiled_ok()
    out = ensure(up)
    assert out["changed"] is True and out["restart"] == "manual"
    assert "e3db_restart_mcp" not in fake.tool_calls()


def test_ensure_without_bridge_times_out_with_web_configuration_hint():
    fake, up = make(None, scripts=OTHER_TESTS)
    fake.compiled_ok()
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=5)
    assert ei.value.code == "bridge_missing"
    assert ei.value.state["restart"] == "manual" and ei.value.state["blocking_projects"] == ["PlantTests"]
    assert "Web Configuration" in ei.value.hint and "Stop" in ei.value.hint and "Start" in ei.value.hint
    assert "e3db_restart_mcp" not in fake.tool_calls()


def test_ensure_polling_stops_after_timeout():
    fake, up = make(OLD)  # restart never brings the new bridge up
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=30)
    assert ei.value.code == "bridge_outdated"
    assert 25 <= fake.lists <= 40


def test_run_bridge_status_and_audit(tmp_path):
    fake, up = make(GOOD)
    audit = AuditLog(tmp_path)
    state = document.DocumentState()
    assert bridge.run_bridge(up, audit, state, "status")["bridge_version"] == bridge.BRIDGE_MIN_VERSION
    assert bridge.run_bridge(up, audit, state, "ensure")["changed"] is False


def test_run_bridge_rejects_unknown_action(tmp_path):
    _, up = make(GOOD)
    with pytest.raises(E3DError) as ei:
        bridge.run_bridge(up, AuditLog(tmp_path), document.DocumentState(), "install")
    assert ei.value.code == "invalid_value" and ei.value.did_you_mean == ["status", "ensure"]


def test_tool_envelopes_compile_failure(tmp_path):
    fake, up = make(OLD, compile_reply=ERRORS[0])
    app = mcp_app.build_app(Config(state_dir=tmp_path) if "state_dir" in Config.__dataclass_fields__ else Config(), up)
    res = asyncio.run(app.call_tool("e3d_bridge", {"action": "ensure"}))
    text = json.dumps(res, default=str)
    assert "bridge_compile_failed" in text and "e3db_restart_mcp" not in fake.tool_calls()


def test_package_data_ships_bridge_files():
    import tomllib
    root = Path(__file__).resolve().parents[2]
    cfg = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]
    assert "bridge" in cfg["packages"]
    assert set(cfg["package-data"]["bridge"]) == {
        "E3dBridge.cs", "E3dBridge.csproj", "E3dBridgeRestart.cs", "E3dBridgeRestart.csproj", "PidProcess.cs"}
    assert [s["Name"] for s in bridge.load_bridge_sources()] == ["E3dBridge.cs", "E3dBridge.csproj"]
    assert [s["Name"] for s in bridge.load_restart_sources()] == ["E3dBridgeRestart.cs", "E3dBridgeRestart.csproj"]


# ---- scripted-test recovery (no bridge present) ----

def test_scripted_test_recovers_the_bridge_when_only_bridge_projects_exist(arm_dir):
    fake, up = make(None)
    fake.compiled_ok()
    out = ensure(up)
    assert out["status"] == "ok" and out["changed"] is True and out["restart"] == "scripted_test"
    assert out["blocking_projects"] == []
    assert fake.compile_names() == ["E3dBridge", "E3dBridgeRestart"]
    restart_args = fake.compile_args()[1]["script"]
    assert restart_args["Type"] == 0
    assert [s["Name"] for s in restart_args["Sources"]] == ["E3dBridgeRestart.cs", "E3dBridgeRestart.csproj"]
    calls = fake.tool_calls()
    assert calls.index("get_scripts") < calls.index("run_scripted_tests")
    assert "e3db_restart_mcp" not in calls
    assert fake.lists >= 1 and fake.test_runs == [{"projects": ["E3dBridge", "E3dBridgeRestart"]}]
    assert not (arm_dir / bridge.ARM_FILE_NAME).exists()


def test_arm_file_has_fresh_nonce_and_timestamp(tmp_path):
    mine = tmp_path / "mine"
    fake, up = make(None, arm_dir=mine)
    fake.compiled_ok()
    before = time.time()
    ensure(up, arm_dir=mine)
    (arm,) = fake.arm_seen
    assert set(arm) == {"nonce", "created_utc"} and len(arm["nonce"]) >= 16
    from datetime import datetime, timezone
    created = datetime.strptime(arm["created_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    assert abs(created - before) < 60
    fake2, up2 = make(None, arm_dir=mine)
    fake2.compiled_ok()
    ensure(up2, arm_dir=mine)
    assert fake2.arm_seen[0]["nonce"] != arm["nonce"]
    assert not (mine / bridge.ARM_FILE_NAME).exists()


def test_other_project_blocks_the_scripted_test_and_is_named(arm_dir):
    fake, up = make(None, scripts=OTHER_TESTS)
    fake.compiled_ok()
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=3)
    err = ei.value
    assert "run_scripted_tests" not in fake.tool_calls()
    assert err.state["restart"] == "manual" and err.state["blocking_projects"] == ["PlantTests"]
    assert "PlantTests" in err.hint and "run_document_tests" in err.hint and "Web Configuration" in err.hint
    assert not (arm_dir / bridge.ARM_FILE_NAME).exists()


def test_run_document_tests_overrides_the_other_project_gate():
    fake, up = make(None, scripts=OTHER_TESTS)
    fake.compiled_ok()
    out = ensure(up, run_document_tests=True)
    assert out["restart"] == "scripted_test" and out["blocking_projects"] == ["PlantTests"]
    assert "PlantTests" in fake.test_runs[0]["projects"]


@pytest.mark.parametrize("reply", ["no scripts here", "E3dBridge (Project), Weird", "E3dBridge (Macro)", "[1, 2]"])
def test_unparsable_get_scripts_falls_back_to_manual_even_with_run_document_tests(reply, arm_dir):
    fake, up = make(None, scripts=reply)
    fake.compiled_ok()
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=3, run_document_tests=True)
    assert ei.value.state["restart"] == "manual"
    assert "run_scripted_tests" not in fake.tool_calls()
    assert "Web Configuration" in ei.value.hint


def test_failed_get_scripts_falls_back_to_manual_and_operator_restart_still_works():
    fake, up = make(None, scripts_fail=True, manual_restart_after=3)
    fake.compiled_ok()
    out = ensure(up)
    assert out["changed"] is True and out["restart"] == "manual"
    assert "run_scripted_tests" not in fake.tool_calls()


def test_missing_nonce_falls_back_to_manual_and_leaves_no_arm_file(arm_dir):
    fake, up = make(None, swallow_nonce=True)
    fake.compiled_ok()
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=3)
    assert ei.value.code == "bridge_missing" and ei.value.state["restart"] == "manual"
    assert "run_scripted_tests" in fake.tool_calls()
    assert not (arm_dir / bridge.ARM_FILE_NAME).exists()
    assert "Web Configuration" in ei.value.hint


def test_nonce_from_another_run_is_not_accepted():
    fake, up = make(None)
    fake.compiled_ok()
    orig = fake._run_tests

    def stale() -> str:
        text = orig().replace("e3d-bridge-restart nonce=", "e3d-bridge-restart nonce=x")
        fake.installed, fake.staged = None, dict(GOOD)  # as if the restart never happened
        return text

    fake._run_tests = stale  # type: ignore[method-assign]
    with pytest.raises(E3DError) as ei:
        ensure(up, timeout_s=3)
    assert ei.value.state["restart"] == "manual"


def test_restart_project_compile_error_restarts_nothing(arm_dir):
    fake, up = make(None, compile_replies={"E3dBridgeRestart": "E3dBridgeRestart.cs(3,1): error CS1002: ; expected"})
    fake.compiled_ok()
    with pytest.raises(E3DError) as ei:
        ensure(up)
    assert ei.value.code == "bridge_compile_failed" and "E3dBridgeRestart" in ei.value.message
    calls = fake.tool_calls()
    assert "run_scripted_tests" not in calls and "e3db_restart_mcp" not in calls
    assert not (arm_dir / bridge.ARM_FILE_NAME).exists()


def test_bridge_compile_error_skips_the_restart_project():
    fake, up = make(None, compile_replies={"E3dBridge": ERRORS[0]})
    with pytest.raises(E3DError) as ei:
        ensure(up)
    assert ei.value.code == "bridge_compile_failed"
    assert fake.compile_names() == ["E3dBridge"]
    assert "run_scripted_tests" not in fake.tool_calls()


def test_outdated_bridge_still_restarts_through_e3db_restart_mcp():
    fake, up = make(OLD)
    fake.compiled_ok()
    out = ensure(up)
    assert out["changed"] is True and "restart" not in out
    assert fake.compile_names() == ["E3dBridge"]
    calls = fake.tool_calls()
    assert calls.count("e3db_restart_mcp") == 1 and calls.count("get_scripts") == 1 and "run_scripted_tests" not in calls
    assert out["created"] == {} and "create_c_sharp_project" not in calls


def test_parse_scripts():
    assert bridge.parse_scripts("A (Project), B (CSharp),") == [("A", "Project"), ("B", "CSharp")]
    assert bridge.parse_scripts("My Script (JScript)") == [("My Script", "JScript")]
    assert bridge.parse_scripts("") is None and bridge.parse_scripts(None) is None
    assert bridge.parse_scripts("A (Project), junk") is None


def test_run_bridge_passes_run_document_tests_and_rejects_non_bool(tmp_path):
    fake, up = make(None, scripts=OTHER_TESTS)
    fake.compiled_ok()
    out = bridge.run_bridge(up, AuditLog(tmp_path), document.DocumentState(), "ensure", run_document_tests=True)
    assert out["restart"] == "scripted_test"
    with pytest.raises(E3DError) as ei:
        bridge.run_bridge(up, AuditLog(tmp_path), document.DocumentState(), "ensure", run_document_tests="yes")  # type: ignore[arg-type]
    assert ei.value.code == "invalid_value"


def test_tool_envelope_carries_restart_and_blocking_projects(tmp_path):
    fake, up = make(None, scripts=OTHER_TESTS, manual_restart_after=3)  # operator restarts after a poll or two
    fake.compiled_ok()
    app = mcp_app.build_app(Config(), up)
    text = json.dumps(asyncio.run(app.call_tool("e3d_bridge", {"action": "ensure"})), default=str)
    assert "other_projects" in text and "PlantTests" in text and "manual" in text
    assert "run_scripted_tests" not in fake.tool_calls()
    fake2, up2 = make(None, scripts=OTHER_TESTS)
    fake2.compiled_ok()
    app2 = mcp_app.build_app(Config(), up2)
    text2 = json.dumps(asyncio.run(app2.call_tool("e3d_bridge", {"action": "ensure", "run_document_tests": True})), default=str)
    assert "scripted_test" in text2 and "run_scripted_tests" in fake2.tool_calls()


# ---- creating the bridge projects when absent ----

def test_ensure_creates_both_projects_on_a_scriptless_document():
    fake, up = make(None, scripts="", visuals=["SceneVisual", "Light1"])
    fake.compiled_ok()
    out = ensure(up)
    assert out["changed"] is True and out["created"] == {"E3dBridge": "SceneVisual", "E3dBridgeRestart": "Light1"}
    assert fake.created == [
        {"Visual": {"Name": "SceneVisual"}, "Name": "E3dBridge", "CSharpType": 0},
        {"Visual": {"Name": "Light1"}, "Name": "E3dBridgeRestart", "CSharpType": 0},
    ]
    assert fake.compile_names() == ["E3dBridge", "E3dBridgeRestart"]
    calls = fake.tool_calls()
    assert calls.index("get_scripts") < calls.index("create_c_sharp_project") < calls.index("modify_source_within_project")
    assert out["restart"] == "scripted_test"


def test_ensure_skips_hosts_that_already_have_a_script():
    fake, up = make(None, scripts="", visuals=["Box1", "Line0", "SB3", "SB4"], script_hosts=["Box1", "Line0"])
    fake.compiled_ok()
    out = ensure(up)
    assert out["created"] == {"E3dBridge": "SB3", "E3dBridgeRestart": "SB4"}
    assert [c["Visual"]["Name"] for c in fake.created] == ["Box1", "Line0", "SB3", "SB4"]


def test_ensure_no_free_host_is_bridge_missing():
    fake, up = make(None, scripts="", visuals=["Box1"], script_hosts=["Box1"])
    with pytest.raises(E3DError) as ei:
        ensure(up)
    assert ei.value.code == "bridge_missing" and "no script-free visual to host E3dBridge" in ei.value.message
    assert fake.compile_names() == []
    # at most 30 tries, and any other failure stops at once
    many = [f"V{i}" for i in range(40)]
    fake2, up2 = make(None, scripts="", visuals=many, script_hosts=many)
    with pytest.raises(E3DError) as ei2:
        ensure(up2)
    assert ei2.value.code == "bridge_missing" and len(fake2.created) == 30
    fake3, up3 = make(None, scripts="", visuals=["A", "B"], create_replies={"A": json.dumps({"ErrorMessage": "boom"})})
    with pytest.raises(E3DError) as ei3:
        ensure(up3)
    assert ei3.value.code == "bridge_missing" and "boom" in ei3.value.message and len(fake3.created) == 1


def test_ensure_does_not_create_existing_projects():
    fake, up = make(None, scripts="E3dBridge (Project), Helper (CSharp)", visuals=["Box1", "Box2"])
    fake.compiled_ok()
    out = ensure(up)
    assert out["created"] == {"E3dBridgeRestart": "Box1"}
    assert [c["Name"] for c in fake.created] == ["E3dBridgeRestart"]
    fake2, up2 = make(OLD, scripts="E3dBridge (CSharp)", visuals=["Box1"])  # outdated path: restart project not wanted
    fake2.compiled_ok()
    assert ensure(up2)["created"] == {} and fake2.created == []
    fake3, up3 = make(OLD, scripts="Other (Project)", visuals=["Box1"])
    fake3.compiled_ok()
    assert ensure(up3)["created"] == {"E3dBridge": "Box1"} and fake3.compile_names() == ["E3dBridge"]


def test_empty_get_scripts_is_an_empty_list(arm_dir):
    fake, up = make(None, scripts="")
    assert bridge._scripts_listing(up) == ([], "")
    assert bridge._scripted_test_gate(up, False) == (True, [], "")
    fake_err, up_err = make(None)
    fake_err.scripts_fail = True
    assert bridge._scripts_listing(up_err) == (None, "get_scripts_failed")
    assert bridge._scripted_test_gate(up_err, True) == (False, [], "get_scripts_failed")
    from service.upstream import UpstreamResult  # an is_error reply with an empty body still fails closed
    up_err.call = lambda *a, **k: UpstreamResult(ok=False, error_message="empty upstream result", is_error=True)  # type: ignore[method-assign]
    assert bridge._scripts_listing(up_err) == (None, "get_scripts_failed")


def test_bridge_csproj_references_match_host():
    root = Path(__file__).resolve().parents[2] / "bridge"
    assert 'Include="ModelContextProtocol" Version="1.4.0"' in (root / "E3dBridge.csproj").read_text()
    assert 'Include="NUnit" Version="3.14.0"' in (root / "E3dBridgeRestart.csproj").read_text()


# ---- a bridge install is not unsaved AI work ----

def _install(tmp_path, ai_modified=False, status_fail=False, saved=False):
    """Run ensure through run_bridge on a document needing the bridge; return (fake, up, audit, state)."""
    fake, up = make(OLD)
    fake.compiled_ok()
    fake.ai_modified, fake.status_fail = ai_modified, status_fail
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    if saved:
        state.mark_saved(audit.mutations, fake.doc_path, "2026-01-01T00:00:00.000+00:00")
    return fake, up, audit, state


def _run_install(up, audit, state):
    ticks = {"t": 0.0}
    orig = bridge.ensure_bridge

    def fast(u, **kw):
        return orig(u, sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s), clock=lambda: ticks["t"], **kw)

    bridge_ensure = bridge.ensure_bridge
    bridge.ensure_bridge = fast
    try:
        return bridge.run_bridge(up, audit, state, "ensure")
    finally:
        bridge.ensure_bridge = bridge_ensure


def test_ensure_on_clean_doc_stays_clean(tmp_path):
    fake, up, audit, state = _install(tmp_path)
    assert _run_install(up, audit, state)["changed"] is True
    assert audit.mutations == 1  # the install itself is counted ...
    fake.ai_modified = True  # ... and the app now reports the document as modified
    assert state.clean(audit, fake.doc_path) is True
    assert state.file_reason == "bridge_install"
    assert document.DocumentState(tmp_path).clean(AuditLog(tmp_path), fake.doc_path) is True  # survives a restart


def test_ensure_with_ai_modified_and_needs_save_false_not_marked(tmp_path):
    # NeedsSave is not trusted (rerun 6: an AI write left it false), so AIModified alone keeps the doc not clean
    fake, up, audit, state = _install(tmp_path, ai_modified=True)
    fake.needs_save = False
    assert _run_install(up, audit, state)["changed"] is True
    assert state.saved_at is None and state.file_path is None


def test_ensure_after_ai_change_with_needs_save_still_refuses(tmp_path):
    fake, up, audit, state = _install(tmp_path, ai_modified=True)
    fake.needs_save = True
    _run_install(up, audit, state)
    assert state.saved_at is None and state.file_path is None


def test_ensure_after_ai_change_still_refuses(tmp_path):
    fake, up, audit, state = _install(tmp_path, ai_modified=True)
    assert _run_install(up, audit, state)["changed"] is True
    assert state.saved_at is None and state.file_path is None  # nothing marked
    fake.ai_modified = True
    assert state.clean(audit, fake.doc_path) is False


def test_ensure_after_ai_change_covered_by_save_is_marked(tmp_path):
    fake, up, audit, state = _install(tmp_path, ai_modified=True, saved=True)
    _run_install(up, audit, state)
    assert state.clean(audit, fake.doc_path) is True and state.file_reason == "bridge_install"


def test_ensure_status_unreadable_not_marked(tmp_path):
    fake, up, audit, state = _install(tmp_path, status_fail=True)
    assert _run_install(up, audit, state)["changed"] is True  # the install still runs
    assert state.saved_at is None and state.file_path is None


def test_failed_ensure_not_marked(tmp_path):
    fake, up = make(OLD, compile_reply="x.cs(1,1): error CS0305: nope")
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    with pytest.raises(E3DError):
        bridge.run_bridge(up, audit, state, "ensure")
    assert state.saved_at is None and state.file_path is None


def test_noop_ensure_not_a_mutation(tmp_path):
    fake, up = make(GOOD)
    audit = AuditLog(tmp_path)
    bridge.run_bridge(up, audit, document.DocumentState(), "ensure")
    assert audit.mutations == 0
    assert audit.mutations_after(parse_ts("2020-01-01T00:00:00+00:00")) == 0
    assert counts_as_mutation("e3d_bridge", "changed") is True
