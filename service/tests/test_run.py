"""e3d_run against a fake upstream that models the bridge's run-control tools."""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import core, mcp_app  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

RUN_TOOLS = ("e3db_run_until", "e3db_run_for", "e3db_stop", "e3db_reset_safe")
BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"


class FakeRunner:
    """Mimics the bridge's run tools over a tiny model: time, running flag, one sensor."""

    def __init__(self) -> None:
        self.time = 0.0
        self.running = False
        self.visuals = 12
        self.blocked_at = 4.0  # Line3.PE1.IsBlocked turns true at this model time
        self.stall_for = False  # run_for stops early, 1 s short of the target
        self.stuck_reset = False  # reset leaves the time unchanged
        self.bridge_calls: List[str] = []
        self.fake = FakeUpstream()

    def _ok(self, payload: Any) -> Dict[str, Any]:
        return bridge_ok(payload)

    def _fail(self, msg: str) -> Dict[str, Any]:
        code, _, rest = msg.partition(": ")
        return bridge_fail(code, rest)

    def _until(self, a: Dict[str, Any]) -> Dict[str, Any]:
        cond = a["condition"]
        t0 = self.time
        m = re.match(r"^\s*(time|visuals)\s*>=\s*([-\d.eE+]+)\s*$", cond, re.I)
        if m and m[1].lower() == "time":
            goal = float(m[2])
            met = t0 + 120 >= goal
            self.time = goal if met else t0 + 120
            observed = f"{self.time:g}"
        elif m:
            met = self.visuals >= float(m[2])
            observed = str(self.visuals)
        elif cond.startswith("Line3.PE1.IsBlocked=="):
            if cond.endswith("true"):
                met = t0 + 120 >= self.blocked_at
                self.time = max(t0, self.blocked_at) if met else t0 + 120
            else:
                met = t0 < self.blocked_at
            observed = "true" if self.time >= self.blocked_at else "false"
        else:
            return self._fail("unknown_argument: Visual 'Nope' not found. Nothing was run.")
        self.running = False
        return self._ok({"met": met, "condition": cond, "observed": observed, "t0": t0, "t1": self.time,
                         "wall_ms": 40, "mode": a["mode"]})

    def _for(self, a: Dict[str, Any]) -> Dict[str, Any]:
        t0 = self.time
        target = t0 + a["seconds"]
        self.time = target - 1.0 if self.stall_for else target
        status = "stalled" if self.stall_for else "reached"
        return self._ok({"status": status, "t0": t0, "t1": self.time, "target": target, "wall_ms": 55,
                         "mode": a["mode"]})

    def call(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        self.bridge_calls.append(tool)
        if tool == "e3db_run_until":
            return self._until(args)
        if tool == "e3db_run_for":
            return self._for(args)
        if tool == "e3db_stop":
            self.running = False
            return self._ok({"time": self.time, "running": self.running})
        if tool == "e3db_reset_safe":
            if not self.stuck_reset:
                self.time = 0.0
            return self._ok({"time": self.time})
        raise AssertionError(tool)

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] in RUN_TOOLS:
            self.fake.requests.append(msg)
            result = self.call(msg["params"]["name"], msg["params"]["arguments"])
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))

    def upstream_tools(self) -> List[str]:
        return self.fake.tool_calls()


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path)


KEYS = {"status", "action", "met", "condition", "observed", "t0", "t1", "wall_ms", "verified"}


# ---- until ----

def test_run_until_time_met_and_verified(runner, audit):
    out = core.run_sim(runner.upstream(), audit, "until", until="time>=30")
    assert set(out) == KEYS
    assert out["action"] == "until" and out["met"] is True and out["verified"] is True and out["status"] == "ok"
    assert out["condition"] == "time>=30" and out["t0"] == 0.0 and out["t1"] == 30.0 and out["wall_ms"] == 40
    assert runner.upstream_tools() == ["e3db_run_until"]


def test_run_until_visuals_and_property(runner, audit):
    up = runner.upstream()
    assert core.run_sim(up, audit, "until", until="visuals>=5")["verified"] is True
    out = core.run_sim(up, audit, "until", until="Line3.PE1.IsBlocked==true")
    assert out["met"] is True and out["observed"] == "true" and out["t1"] == 4.0


def test_run_until_not_met_is_unverified(runner, audit):
    out = core.run_sim(runner.upstream(), audit, "until", until="visuals>=500")
    assert out["met"] is False and out["verified"] is False and out["status"] == "unverified"


def test_run_until_passes_mode_and_timeout(runner, audit):
    up = runner.upstream()
    core.run_sim(up, audit, "until", until="time>=1", mode="normal", timeout_s=20)
    sent = [r for r in runner.fake.requests if r.get("method") == "tools/call"][0]["params"]["arguments"]
    assert sent == {"condition": "time>=1", "mode": "Normal", "timeoutSec": 20}


@pytest.mark.parametrize("bad", [
    "", "   ", "time", "time>=", "time>=abc", "time>5", "time==5", "visuals<3", "Line3==true",
    "Line3.PE1.IsBlocked", "Line3.PE1.IsBlocked=", "Line3.PE1.IsBlocked===true", ".Speed>1", "Line3.>1", "a b", None, 5,
])
def test_malformed_condition_is_invalid_value_and_calls_nothing(runner, audit, bad):
    up = runner.upstream()
    with pytest.raises(E3DError) as ei:
        core.run_sim(up, audit, "until", until=bad)
    assert ei.value.code == "invalid_value" and "Nothing was run" in ei.value.message
    assert runner.fake.requests == [] and runner.bridge_calls == []


@pytest.mark.parametrize("good", [
    "time>=30", "TIME >= 2.5", "visuals>=5", "Line3.Speed>0.5", "Line3.PE1.IsBlocked==true",
    "Line3.Color!=Red", "Line3.Length<=2", "Line3.Length<3", "Line3.Speed>=1e2",
])
def test_valid_conditions_pass_grammar(good):
    assert core.validate_run_condition(good) == good.strip()


# ---- for ----

def test_run_for_reached(runner, audit):
    out = core.run_sim(runner.upstream(), audit, "for", seconds=10)
    assert set(out) == KEYS
    assert out["action"] == "for" and out["met"] is True and out["verified"] is True
    assert out["t0"] == 0.0 and out["t1"] == 10.0 and out["condition"] == "time>=10"
    assert runner.upstream_tools() == ["e3db_run_for"]


def test_run_for_stalled_is_unverified(runner, audit):
    runner.stall_for = True
    out = core.run_sim(runner.upstream(), audit, "for", seconds=10)
    assert out["met"] is False and out["verified"] is False and out["status"] == "unverified"


def test_run_for_verified_when_t1_within_tolerance_even_if_not_met(runner, audit):
    payload = {"status": "stalled", "t0": 0.0, "t1": 9.97, "target": 10.0, "wall_ms": 1}
    out = core._run_result("for", None, payload)
    assert out["met"] is False and out["verified"] is True
    assert core._run_result("for", None, {**payload, "t1": 9.9})["verified"] is False


@pytest.mark.parametrize("seconds", [None, 0, -1, 601, "5", True, float("nan")])
def test_run_for_bad_seconds(runner, audit, seconds):
    with pytest.raises(E3DError) as ei:
        core.run_sim(runner.upstream(), audit, "for", seconds=seconds)
    assert ei.value.code == "invalid_value" and runner.fake.requests == []


# ---- stop / reset ----

def test_stop(runner, audit):
    runner.running, runner.time = True, 7.5
    out = core.run_sim(runner.upstream(), audit, "stop")
    assert set(out) == KEYS
    assert out["action"] == "stop" and out["t1"] == 7.5 and out["met"] is True and out["verified"] is True
    assert runner.upstream_tools() == ["e3db_stop"] and runner.running is False


def test_reset_verified_when_time_zero(runner, audit):
    runner.time = 42.0
    out = core.run_sim(runner.upstream(), audit, "reset")
    assert set(out) == KEYS
    assert out["action"] == "reset" and out["t1"] == 0.0 and out["verified"] is True and out["status"] == "ok"
    assert runner.upstream_tools() == ["e3db_reset_safe"]


def test_reset_unverified_when_time_not_zero(runner, audit):
    runner.time, runner.stuck_reset = 42.0, True
    out = core.run_sim(runner.upstream(), audit, "reset")
    assert out["verified"] is False and out["t1"] == 42.0 and out["status"] == "unverified"


# ---- routing, validation, errors ----

def test_document_run_and_reset_never_called(runner, audit):
    up = runner.upstream()
    core.run_sim(up, audit, "until", until="time>=3")
    core.run_sim(up, audit, "for", seconds=2)
    core.run_sim(up, audit, "stop")
    core.run_sim(up, audit, "reset")
    called = runner.upstream_tools()
    assert called == ["e3db_run_until", "e3db_run_for", "e3db_stop", "e3db_reset_safe"]
    assert "document_run" not in called and "document_reset" not in called


@pytest.mark.parametrize("kwargs", [
    {"action": "go"}, {"action": None}, {"action": "until"}, {"action": "until", "until": "time>=1", "seconds": 2},
    {"action": "for", "seconds": 1, "until": "time>=1"}, {"action": "stop", "seconds": 1},
    {"action": "reset", "until": "time>=1"}, {"action": "stop", "mode": "Turbo"},
    {"action": "stop", "mode": "Step"}, {"action": "stop", "timeout_s": 0}, {"action": "stop", "timeout_s": 601},
    {"action": "stop", "timeout_s": 1.5},
])
def test_bad_arguments_refused_before_any_call(runner, audit, kwargs):
    with pytest.raises(E3DError) as ei:
        core.run_sim(runner.upstream(), audit, **kwargs)
    assert ei.value.code == "invalid_value"
    assert runner.fake.requests == []


def test_bridge_error_is_typed(runner, audit):
    with pytest.raises(E3DError) as ei:
        core.run_sim(runner.upstream(), audit, "until", until="Nope.Speed>1")
    assert ei.value.code == "unknown_argument"


def test_bridge_wall_timeout_is_app_not_responding(audit):
    r = FakeRunner()
    r.call = lambda tool, args: r._fail("app_not_responding: run_until timed out after 1s wall: {}")  # type: ignore
    with pytest.raises(E3DError) as ei:
        core.run_sim(r.upstream(), audit, "until", until="time>=5", timeout_s=1)
    assert ei.value.code == "app_not_responding"


def test_audit_one_line_per_call_without_condition(runner, audit):
    up = runner.upstream()
    core.run_sim(up, audit, "until", until="Line3.PE1.IsBlocked==true")
    with pytest.raises(E3DError):
        core.run_sim(up, audit, "until", until="bad")
    lines = [json.loads(l) for l in audit.path.read_text(encoding="utf-8").splitlines()]
    assert [l["tool"] for l in lines] == ["e3d_run", "e3d_run"]
    assert lines[0]["target"] == "until" and lines[1]["outcome"] == "refused" and lines[1]["code"] == "invalid_value"
    assert "IsBlocked" not in audit.path.read_text(encoding="utf-8")


# ---- MCP surface ----

def test_e3d_run_tool_envelope_and_result(runner, tmp_path):
    app = mcp_app.build_app(Config(state_dir=tmp_path) if "state_dir" in Config.__dataclass_fields__ else Config(),
                            runner.upstream())

    def call(**kw):
        res = asyncio.run(app.call_tool("e3d_run", kw))
        content = res[0] if isinstance(res, tuple) else res
        return json.loads(content[0].text)

    ok = call(action="for", seconds=3)
    assert set(ok) == KEYS and ok["verified"] is True
    err = call(action="until", until="nonsense")
    assert err["status"] == "error" and err["code"] == "invalid_value"


# ---- bridge source ----

def test_bridge_has_stop_and_no_string_returning_tool():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert re.search(r"McpResult<string>\s+E3dbStop\s*\(", text)
    decls = re.findall(r"^[ \t]*\[McpServerTool\b.*?^[ \t]*public\s+(?:static\s+)?([\w<>\[\],.? ]+?)\s+\w+\s*\(", text, re.S | re.M)
    assert decls and len(decls) == len(re.findall(r"^[ \t]*\[McpServerTool\b", text, re.M))
    bad = [d for d in decls if not re.fullmatch(r"(?:Task<)?McpResult<[\w<>\[\],.? ]+>>?", d.strip())]
    assert not bad, f"[McpServerTool] methods must return McpResult<T>: {bad}"
    assert not [d for d in decls if d.strip() in ("string", "Task<string>")]
