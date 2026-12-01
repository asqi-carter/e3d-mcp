"""e3d_tags against a stateful fake upstream that models the tag-server tools and the bridge's e3db_* tag tools.

The fake deliberately reproduces the upstream bugs the tool must not trust (EMULATE3D-FINDINGS B2/B3): connect_server
always answers "connected", bind_properties accepts nonexistent tags, unload_tags says "loaded".
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge, mcp_app, tags  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"
GOOD_ECHO = "logixecho://localhost/E3DNight/E3DNightChassis"

TAGS = {
    "Tag2": [
        ("Line_Motor_Run", "BOOL"), ("Line_Speed", "REAL"), ("Count", "DINT"),
        ("Jam_Timer", "TIMER"), ("Part_Counter", "COUNTER"), ("Recipe", "RecipeUDT"),
    ],
    "Tag3": [("Other", "BOOL")],
}


class FakeClock:
    """Deterministic replacement for the module clock: ``sleep`` advances ``now``."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeTags:
    """Models list_servers (fixture), e3db_status, connect/disconnect, list_tags/list_bindings, bind, e3db_* tag tools."""

    def __init__(self) -> None:
        self.fake = FakeUpstream()
        self.calls: List[str] = []
        self.args: List[Dict[str, Any]] = []
        self.servers: Dict[str, Dict[str, Any]] = {
            n: {"state": "Disconnected", "address": "", "pending": 0, "delay": 0} for n in ("Tag2", "Tag3")
        }
        self.bindings: List[Dict[str, str]] = []
        self.loaded: Dict[str, set] = {"Tag2": set(), "Tag3": set()}
        self.plc: Dict[str, Any] = {"Line_Motor_Run": False, "Line_Speed": 1.5, "Count": 7}
        self.sticky: set = set()  # PLC ignores writes to these (local cache would still look written)
        self.status_polls = 0
        self.custom_props: set = set()  # (visual, property) pairs that are custom properties of the visual
        self.access: Dict[tuple, str] = {}  # (visual, property) -> access set through e3db_binding_access
        self.add_hidden_polls = 0  # e3db_status polls before a newly added server is listed
        self._hidden: Dict[str, int] = {}

    # -- helpers --
    def _result(self, payload: Any) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps({"Result": payload})}]}

    def _bridge_ok(self, payload: Any) -> Dict[str, Any]:
        return bridge_ok(payload)

    def _fail(self, msg: str) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps({"ErrorMessage": msg})}]}

    def _good(self, server: str) -> bool:
        a = self.servers[server]["address"]
        return a.startswith("builtintag://") or a == GOOD_ECHO

    # -- tools --
    def _status(self) -> Dict[str, Any]:
        self.status_polls += 1
        for s in self.servers.values():
            if s["pending"] > 0:
                s["pending"] -= 1
                if s["pending"] == 0:
                    s["state"] = "Connected"
        for n in list(self._hidden):
            self._hidden[n] -= 1
            if self._hidden[n] < 0:
                del self._hidden[n]
        return self._bridge_ok({"time": 0.0, "servers": [{"name": n, "state": s["state"]}
                                                          for n, s in self.servers.items() if n not in self._hidden]})

    def _add_server(self, a: Dict[str, Any]) -> Dict[str, Any]:
        if a["serverName"] in self.servers:
            return self._fail("A server with that name already exists")
        self.servers[a["serverName"]] = {"state": "Disconnected", "address": "", "pending": 0, "delay": 0}
        self.loaded[a["serverName"]] = set()
        if self.add_hidden_polls:
            self._hidden[a["serverName"]] = self.add_hidden_polls
        return self._result(f"Server '{a['serverName']}' added")

    def _get_props(self, a: Dict[str, Any]) -> Dict[str, Any]:
        return self._bridge_ok({p: {"value": "False", "type": "Boolean", "read_only": False,
                                    **({"custom": True} if (a["visual"], p) in self.custom_props else {})}
                                for p in a["properties"]})

    def _binding_access(self, a: Dict[str, Any]) -> Dict[str, Any]:
        key = (a["visual"], a["property"])
        self.access[key] = a["access"]
        return self._bridge_ok({"server": a["serverName"], "tag": a["tagName"], "visual": a["visual"],
                                "property": a["property"], "access": a["access"], "custom": key in self.custom_props})

    def _connect(self, a: Dict[str, Any]) -> Dict[str, Any]:
        s = self.servers.get(a["serverName"])
        if s is None:
            return self._fail("Server not found")
        if self._good(a["serverName"]):
            if s["delay"]:
                s["state"], s["pending"] = "Connecting", s["delay"]
            else:
                s["state"] = "Connected"
        else:
            s["state"] = "Connecting"  # wedged, but...
        return self._result(f"Server '{a['serverName']}' connected")  # B2: says connected regardless

    def _disconnect(self, a: Dict[str, Any]) -> Dict[str, Any]:
        s = self.servers.get(a["serverName"])
        if s is None:
            return self._fail("Server not found")
        s["state"], s["pending"] = "Disconnected", 0
        return self._result(f"Server '{a['serverName']}' disconnected")

    def _list_tags(self, a: Dict[str, Any]) -> Dict[str, Any]:
        if a["serverName"] not in TAGS:
            return self._fail("Failed to get browse root")
        term = (a.get("searchTerm") or "").lower()
        return self._result([{"Name": n, "DataType": t} for n, t in TAGS[a["serverName"]] if term in n.lower()])

    def _list_bindings(self, a: Dict[str, Any]) -> Dict[str, Any]:
        rows = [b for b in self.bindings if not a.get("serverName") or b["ServerName"] == a["serverName"]]
        return self._result(rows)

    def _bind(self, a: Dict[str, Any]) -> Dict[str, Any]:
        for b in a["bindings"]:
            if self.servers[b["ServerName"]]["state"] != "Disconnected":
                return self._fail("The server must be disconnected before binding.")
            self.bindings.append(dict(b))  # B3: accepts nonexistent tags and duplicates
        return self._result("Bound")

    def _unbind(self, a: Dict[str, Any]) -> Dict[str, Any]:
        for u in a["unbindings"]:
            self.bindings = [b for b in self.bindings
                             if not (b["VisualName"] == u["VisualName"] and b["PropertyName"] == u["PropertyName"])]
        return self._result("Unbound")

    def _configure(self, a: Dict[str, Any]) -> Dict[str, Any]:
        s = self.servers.get(a["serverName"])
        if s is None:
            return bridge_fail("unknown_argument", "server not found. Nothing was written.")
        s["address"] = a["address"]
        echo = a["address"].startswith("logixecho://")
        return self._bridge_ok({"server": a["serverName"], "address": s["address"],
                                "protocol": a["address"].split("://")[0], "state": s["state"],
                                "echo_operating_mode": a.get("echoOperatingMode") if echo else None})

    def _load(self, a: Dict[str, Any]) -> Dict[str, Any]:
        self.loaded[a["serverName"]].update(a["tags"])
        return self._bridge_ok({"server": a["serverName"], "state": self.servers[a["serverName"]]["state"],
                                "tags": [{"tag": t, "loaded": True, "error": None} for t in a["tags"]]})

    def _unload(self, a: Dict[str, Any]) -> Dict[str, Any]:
        self.loaded[a["serverName"]].difference_update(a["tags"])
        return self._bridge_ok({"server": a["serverName"], "state": self.servers[a["serverName"]]["state"],
                                "tags": [{"tag": t, "loaded": t in self.loaded[a["serverName"]], "error": None}
                                         for t in a["tags"]]})

    @staticmethod
    def _fmt(v: Any) -> Optional[str]:
        return None if v is None else str(v)

    def _read(self, a: Dict[str, Any]) -> Dict[str, Any]:
        srv = a["serverName"]
        vals = {t: (self._fmt(self.plc.get(t)) if t in self.loaded[srv] else None) for t in a["tags"]}
        return self._bridge_ok({"server": srv, "state": self.servers[srv]["state"], "time": 1.5, "tags": vals})

    def _force(self, a: Dict[str, Any]) -> Dict[str, Any]:
        srv, tag = a["serverName"], a["tag"]
        if tag not in self.loaded[srv]:
            return bridge_fail("tag_not_found", f"tag '{tag}' not loaded on '{srv}'. Nothing was written.")
        if tag not in self.sticky:
            cur = self.plc[tag]
            raw = a["value"]
            self.plc[tag] = (raw.lower() == "true") if isinstance(cur, bool) else type(cur)(raw)
        return self._bridge_ok({"server": srv, "tag": tag, "written": True, "requested": a["value"], "type": "X"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call":
            tool, args = msg["params"]["name"], msg["params"]["arguments"]
            table = {
                "e3db_status": lambda a: self._status(), "connect_server": self._connect,
                "add_server": self._add_server, "e3db_get_props": self._get_props,
                "e3db_binding_access": self._binding_access,
                "disconnect_server": self._disconnect, "list_tags": self._list_tags,
                "list_bindings": self._list_bindings, "bind_properties": self._bind,
                "unbind_properties": self._unbind, "e3db_configure_server": self._configure,
                "e3db_load_tags": self._load, "e3db_unload_tags": self._unload,
                "e3db_read_tags": self._read, "e3db_force_tag": self._force,
                "unload_tags": lambda a: self._result("Tag loaded from server"),  # B-bug: no-op that says loaded
                "load_tags": lambda a: self._result("Tag loaded from server"),
            }
            if tool in table:
                self.fake.requests.append(msg)
                self.calls.append(tool)
                self.args.append(args)
                body = {"jsonrpc": "2.0", "id": msg["id"], "result": table[tool](args)}
                return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))

    def upstream_calls(self) -> List[str]:
        """Every tools/call name seen, including fixture-served ones."""
        return self.fake.tool_calls()


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(tags, "_monotonic", c.monotonic)
    monkeypatch.setattr(tags, "_sleep", c.sleep)
    return c


@pytest.fixture
def fk() -> FakeTags:
    return FakeTags()


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path)


def run(fk: FakeTags, audit: AuditLog, action: str, config: Optional[Config] = None, **kw: Any) -> Dict[str, Any]:
    return tags.run_tags(fk.upstream(), audit, config or Config(), action, **kw)


def audit_lines(audit: AuditLog) -> List[Dict[str, Any]]:
    if not audit.path.exists():
        return []
    return [json.loads(l) for l in audit.path.read_text(encoding="utf-8").splitlines()]


def refusal(fk: FakeTags, audit: AuditLog, action: str, **kw: Any) -> E3DError:
    with pytest.raises(E3DError) as ei:
        run(fk, audit, action, **kw)
    return ei.value


# ---- servers ----

def test_servers_parses_crlf_table_and_merges_status_states(fk, audit):
    fk.servers["Tag3"]["state"] = "Connecting"
    out = run(fk, audit, "servers")
    assert out["servers"] == [
        {"name": "Tag2", "connected": False, "state": "Disconnected"},
        {"name": "Tag3", "connected": False, "state": "Connecting"},
    ]
    assert out["warnings"] == []


def test_servers_without_bridge_status_warns_and_keeps_table(audit):
    up = FakeUpstream()  # fixtures only: no e3db_status
    out = tags.run_tags(Upstream("http://fake/mcp", client=up.client()), audit, Config(), "servers")
    assert [s["name"] for s in out["servers"]] == ["Tag2", "Tag3"]
    assert all(s["state"] is None for s in out["servers"])
    assert out["warnings"] and "e3db_status" in out["warnings"][0]


def test_parse_servers_fixture_matches_core_parser():
    from fake_upstream import load_fixture
    text = json.loads(load_fixture("call_list_servers")["response"]["result"]["content"][0]["text"])["Result"]
    assert "\r\n" in text
    from service import core
    assert core.parse_servers(text) == [{"name": "Tag2", "connected": False}, {"name": "Tag3", "connected": False}]


# ---- configure: emulator-only guard ----

def test_configure_refuses_real_echo_address_with_no_upstream_call(fk, audit):
    err = refusal(fk, audit, "configure", server="Tag2", address="logixecho://192.0.2.3:44818/1/0")
    assert err.code == "target_not_emulator"
    assert "Nothing was written." in err.message
    assert fk.calls == [] and fk.fake.requests == []
    lines = audit_lines(audit)
    assert len(lines) == 1 and lines[0]["outcome"] == "refused" and lines[0]["code"] == "target_not_emulator"
    assert "192.0.2.3" not in json.dumps(lines[0])


@pytest.mark.parametrize("address", [
    "opc.tcp://198.51.100.5:4840",
    "logixecho://remote-box/E3DNight/E3DNightChassis",
    "logix://localhost/backplane/0",
    "modbus://127.0.0.1",
    "mqtt://localhost",
    "opc.tcp://127.evil.example.com:4840",
    "logixecho://localhost@192.0.2.3/1/0",
    "builtintag://203.0.113.1",
    "http://localhost",
    "localhost",
    "logixecho://localhost/a b",
])
def test_configure_refuses_non_emulator_addresses(fk, audit, address):
    err = refusal(fk, audit, "configure", server="Tag2", address=address)
    assert err.code == "target_not_emulator" and "Nothing was written." in err.message
    assert fk.fake.requests == []


def test_emulator_hint_names_loopback_ip_and_its_example_is_accepted():
    assert "logixecho://127.0.0.1/<controller>/<chassis>" in tags.EMULATOR_HOSTS_HINT
    assert "logixecho://localhost" not in tags.EMULATOR_HOSTS_HINT
    for ok in ("logixecho://127.0.0.1/E3DNight/E3DNightChassis", "logixecho://localhost/E3DNight/E3DNightChassis",
               "logixecho://127.5.6.7/E3DNight/E3DNightChassis"):
        assert tags.check_target(ok)


@pytest.mark.parametrize("address", [
    "builtintag://", GOOD_ECHO, "opc.tcp://127.0.0.1:4840", "opc.tcp://localhost:4840", "logixecho://127.0.0.11/E3DNight/Ch",
])
def test_configure_accepts_emulator_addresses_and_reads_back(fk, audit, address):
    out = run(fk, audit, "configure", server="Tag2", address=address)
    assert out["status"] == "ok" and out["verified"] is True
    assert out["requested_address"] == out["observed_address"] == address
    assert fk.calls == ["e3db_configure_server"]  # one bridge write; readback comes from the bridge reply
    assert "asqi_configure_server" not in fk.calls


def test_configure_echo_sets_scheduled_operating_mode_and_others_do_not(fk, audit):
    out = run(fk, audit, "configure", server="Tag2", address=GOOD_ECHO)
    assert fk.args[-1]["echoOperatingMode"] == "Scheduled"
    assert out["echo_operating_mode"] == "Scheduled"
    out = run(fk, audit, "configure", server="Tag3", address="builtintag://")
    assert "echoOperatingMode" not in fk.args[-1] and out["echo_operating_mode"] is None


def test_configure_unverified_when_readback_differs(fk, audit, monkeypatch):
    monkeypatch.setattr(fk, "_configure", lambda a: _lying(fk, a))
    out = run(fk, audit, "configure", server="Tag2", address=GOOD_ECHO)
    assert out["status"] == "unverified" and out["verified"] is False


def _lying(fk: FakeTags, a: Dict[str, Any]) -> Dict[str, Any]:
    fk.servers[a["serverName"]]["address"] = "builtintag://"
    return fk._bridge_ok({"server": a["serverName"], "address": "builtintag://", "protocol": "builtintag",
                          "state": "Disconnected", "echo_operating_mode": "Scheduled"})


def test_allow_real_targets_flag_read_once_in_config(fk, audit, monkeypatch):
    assert Config().allow_real_targets is False
    assert Config.from_env({}).allow_real_targets is False
    assert Config.from_env({"E3D_ALLOW_REAL_TARGETS": "0"}).allow_real_targets is False
    assert Config.from_env({"E3D_ALLOW_REAL_TARGETS": "true"}).allow_real_targets is False
    monkeypatch.setenv("E3D_ALLOW_REAL_TARGETS", "1")
    cfg = Config.from_env()
    assert cfg.allow_real_targets is True
    monkeypatch.delenv("E3D_ALLOW_REAL_TARGETS")  # changing the env later has no effect on a built Config
    assert cfg.allow_real_targets is True
    out = run(fk, audit, "configure", config=cfg, server="Tag2", address="logixecho://192.0.2.3:44818/1/0")
    assert out["verified"] is True
    # ... and even with the flag, garbage still is not an address
    assert refusal(fk, audit, "configure", config=cfg, server="Tag2", address="192.0.2.3").code == "invalid_value"


def test_env_flag_is_not_a_tool_argument_and_not_read_outside_config():
    app = mcp_app.build_app(Config(), FakeUpstream())
    tool = next(t for t in asyncio.run(app.list_tools()) if t.name == "e3d_tags")
    props = set(tool.inputSchema["properties"])
    assert props == {"action", "server", "address", "tag", "tags", "visual", "property", "value", "search", "limit", "timeout_s", "access"}
    assert not any("real" in p.lower() or "allow" in p.lower() for p in props)
    for name in ("tags.py", "mcp_app.py"):
        src = (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")
        assert "E3D_ALLOW_REAL_TARGETS" not in src and "os.environ" not in src


def test_tool_call_cannot_smuggle_flag_as_argument():
    from service import guard
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_tags", {"action": "configure", "allow_real_targets": True})
    assert ei.value.code == "unknown_argument"


# ---- connect: observed state (B2) ----

def test_connect_reports_observed_state_after_polling(fk, audit):
    fk.servers["Tag2"].update(address="builtintag://", delay=3)
    out = run(fk, audit, "connect", server="Tag2")
    assert out == {"status": "ok", "server": "Tag2", "requested": "connect", "observed_state": "Connected", "verified": True}
    assert fk.calls[0] == "connect_server" and fk.calls.count("e3db_status") >= 3


def test_connect_ignores_upstream_success_text_and_fails_with_hint(fk, audit):
    fk.servers["Tag2"]["address"] = "logixecho://localhost/E3DNightChassis/E3DNight"  # swapped: never connects
    err = refusal(fk, audit, "connect", server="Tag2", timeout_s=2)
    assert err.code == "server_connect_failed"
    assert "Connecting" in err.message and "Connected" not in err.message.replace("not Connected", "")
    assert "address" in err.hint and "Run" in err.hint
    assert err.state == {"server": "Tag2", "requested": "connect", "observed_state": "Connecting", "verified": False}
    lines = audit_lines(audit)
    assert lines[-1]["outcome"] == "refused" and lines[-1]["code"] == "server_connect_failed"


def test_connect_timeout_is_bounded_by_timeout_s(fk, audit, clock):
    fk.servers["Tag2"].update(address="builtintag://", delay=10_000)
    start = clock.now
    err = refusal(fk, audit, "connect", server="Tag2", timeout_s=5)
    assert err.code == "server_connect_failed"
    assert 5 <= clock.now - start < 5 + 2 * tags.POLL_INTERVAL_S + 0.01


def test_connect_default_timeout_is_15s(fk, audit, clock):
    fk.servers["Tag2"].update(address="builtintag://", delay=10_000)
    start = clock.now
    refusal(fk, audit, "connect", server="Tag2")
    assert 15 <= clock.now - start < 16


def test_connect_unknown_server_has_did_you_mean(fk, audit):
    err = refusal(fk, audit, "connect", server="Tga2")
    assert err.code == "unknown_argument" and "Tag2" in err.did_you_mean


def test_connect_validates_timeout(fk, audit):
    assert refusal(fk, audit, "connect", server="Tag2", timeout_s=0).code == "invalid_value"
    assert fk.calls == []


def test_disconnect_reports_observed_state(fk, audit):
    fk.servers["Tag2"]["state"] = "Connected"
    out = run(fk, audit, "disconnect", server="Tag2")
    assert out == {"status": "ok", "server": "Tag2", "requested": "disconnect",
                   "observed_state": "Disconnected", "verified": True}


# ---- list / read ----

def test_list_returns_names_and_types_capped(fk, audit):
    out = run(fk, audit, "list", server="Tag2", limit=2)
    assert out["tags"] == [{"name": "Line_Motor_Run", "type": "BOOL"}, {"name": "Line_Speed", "type": "REAL"}]
    assert out["total"] == 6 and out["truncated"] is True
    assert run(fk, audit, "list", server="Tag2", search="timer")["tags"] == [{"name": "Jam_Timer", "type": "TIMER"}]


def test_list_failure_is_typed_with_hint(fk, audit):
    err = refusal(fk, audit, "list", server="NoSuchServer")
    assert err.code == "app_not_responding" and "connect" in err.hint.lower()


def test_read_maps_to_bridge_read_tags(fk, audit):
    fk.loaded["Tag2"].add("Count")
    out = run(fk, audit, "read", server="Tag2", tags=["Count", "Line_Speed"])
    assert fk.calls == ["e3db_read_tags"]
    assert out["tags"] == {"Count": "7", "Line_Speed": None} and out["not_loaded"] == ["Line_Speed"]
    assert audit_lines(audit) == []  # read is not a mutation


# ---- load / unload ----

@pytest.mark.parametrize("tag, typ", [
    ("Jam_Timer", "TIMER"), ("Part_Counter", "COUNTER"), ("Recipe", "RecipeUDT"),
    ("Jam_Timer.DN", "TIMER"), ("Recipe.Speed", "RecipeUDT"), ("Part_Counter.ACC", "COUNTER"),
])
def test_load_refuses_timer_counter_udt_tags_and_members(fk, audit, tag, typ):
    err = refusal(fk, audit, "load", server="Tag2", tags=[tag])
    assert err.code == "tag_type_unsupported"
    assert typ in err.message and "Nothing was written." in err.message and "Invalid offset" in err.message
    assert "e3db_load_tags" not in fk.calls and "load_tags" not in fk.calls
    assert fk.loaded["Tag2"] == set()


def test_load_timer_refused_even_when_mixed_with_good_tags(fk, audit):
    err = refusal(fk, audit, "load", server="Tag2", tags=["Count", "Jam_Timer"])
    assert err.code == "tag_type_unsupported" and fk.loaded["Tag2"] == set()


def test_load_goes_through_bridge_and_reports_observed_loaded(fk, audit):
    out = run(fk, audit, "load", server="Tag2", tags=["Count", "Line_Motor_Run"])
    assert fk.calls == ["list_tags", "e3db_load_tags"]
    assert out["status"] == "ok" and out["verified"] is True and out["requested"] == "load"
    assert [t["observed_loaded"] for t in out["tags"]] == [True, True]
    assert fk.loaded["Tag2"] == {"Count", "Line_Motor_Run"}


def test_load_missing_tag_is_tag_not_found(fk, audit):
    err = refusal(fk, audit, "load", server="Tag2", tags=["Cuont"])
    assert err.code == "tag_not_found" and "Count" in err.did_you_mean
    assert "e3db_load_tags" not in fk.calls


def test_unload_uses_bridge_not_the_upstream_noop(fk, audit):
    fk.loaded["Tag2"].update({"Count", "Line_Speed"})
    out = run(fk, audit, "unload", server="Tag2", tags=["Count"])
    assert fk.calls == ["e3db_unload_tags"] and "unload_tags" not in fk.calls
    assert out["verified"] is True and out["tags"][0]["observed_loaded"] is False
    assert fk.loaded["Tag2"] == {"Line_Speed"}


def test_unload_unverified_if_tag_still_loaded(fk, audit, monkeypatch):
    monkeypatch.setattr(fk, "_unload", lambda a: fk._bridge_ok({
        "server": "Tag2", "state": "Disconnected", "tags": [{"tag": "Count", "loaded": True, "error": None}]}))
    out = run(fk, audit, "unload", server="Tag2", tags=["Count"])
    assert out["status"] == "unverified" and out["verified"] is False


def test_tag_type_classifier():
    assert tags.is_unsupported_type("TIMER") and tags.is_unsupported_type("COUNTER")
    assert tags.is_unsupported_type("MyUdt") and tags.is_unsupported_type("Demo.Types.Recipe")
    assert not any(tags.is_unsupported_type(t) for t in ("BOOL", "DINT", "REAL", "STRING", "System.Int32", "DINT[10]", None, ""))


# ---- bind ----

def test_bind_missing_tag_is_tag_not_found_and_binds_nothing(fk, audit):
    err = refusal(fk, audit, "bind", server="Tag2", tag="Line_Motr_Run", visual="Line3", property="IsMotorOn")
    assert err.code == "tag_not_found" and "Nothing was written." in err.message
    assert "Line_Motor_Run" in err.did_you_mean
    assert "bind_properties" not in fk.calls and "disconnect_server" not in fk.calls and "connect_server" not in fk.calls
    assert fk.bindings == []
    assert audit_lines(audit)[-1]["code"] == "tag_not_found"


def test_bind_duplicate_visual_property_is_refused(fk, audit):
    fk.bindings.append({"VisualName": "Line3", "PropertyName": "IsMotorOn", "ServerName": "Tag3", "TagName": "Other"})
    err = refusal(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn")
    assert err.code == "duplicate_binding" and "Nothing was written." in err.message
    assert "bind_properties" not in fk.calls
    assert len(fk.bindings) == 1


def test_bind_same_property_on_other_visual_is_not_a_duplicate(fk, audit):
    fk.bindings.append({"VisualName": "Line3.PE1", "PropertyName": "IsMotorOn", "ServerName": "Tag2", "TagName": "Count"})
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn")
    assert out["verified"] is True and len(fk.bindings) == 2


def test_bind_on_disconnected_server_binds_and_leaves_it_disconnected(fk, audit):
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn")
    assert out == {"status": "ok", "server": "Tag2", "tag": "Line_Motor_Run", "visual": "Line3",
                   "property": "IsMotorOn", "requested": "bind", "bound": True,
                   "previous_state": "Disconnected", "observed_state": "Disconnected", "verified": True,
                   "access": None, "custom": False}
    assert fk.bindings == [{"VisualName": "Line3", "PropertyName": "IsMotorOn", "ServerName": "Tag2", "TagName": "Line_Motor_Run"}]
    assert "connect_server" not in fk.calls


def test_bind_on_connected_server_disconnects_binds_and_reconnects(fk, audit):
    fk.servers["Tag2"].update(address="builtintag://", state="Connected")
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn")
    ops = [c for c in fk.calls if c in ("disconnect_server", "bind_properties", "connect_server")]
    assert ops == ["disconnect_server", "bind_properties", "connect_server"]
    assert out["previous_state"] == "Connected" and out["observed_state"] == "Connected"
    assert out["bound"] is True and out["verified"] is True and out["status"] == "ok"


def test_bind_reports_observed_state_when_reconnect_fails(fk, audit):
    fk.servers["Tag2"].update(address="builtintag://", state="Connected")
    orig = fk._connect
    fk._connect = lambda a: (fk._result("Server connected"))  # B2: claims success, state stays Disconnected
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn", timeout_s=1)
    fk._connect = orig
    assert out["bound"] is True and out["observed_state"] == "Disconnected"
    assert out["verified"] is False and out["status"] == "unverified"


def test_bind_failure_still_restores_connection_and_carries_state(fk, audit, monkeypatch):
    fk.servers["Tag2"].update(address="builtintag://", state="Connected")
    monkeypatch.setattr(fk, "_bind", lambda a: fk._fail("Binding failed: no such property"))
    err = refusal(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="Nope")
    assert err.state["observed_state"] == "Connected" and err.state["previous_state"] == "Connected"
    assert fk.servers["Tag2"]["state"] == "Connected"


def test_unbind_removes_binding_and_verifies(fk, audit):
    fk.bindings.append({"VisualName": "Line3", "PropertyName": "IsMotorOn", "ServerName": "Tag2", "TagName": "Line_Motor_Run"})
    fk.servers["Tag2"].update(address="builtintag://", state="Connected")
    out = run(fk, audit, "unbind", server="Tag2", visual="Line3", property="IsMotorOn")
    assert out["still_bound"] is False and out["verified"] is True and out["observed_state"] == "Connected"
    assert fk.bindings == []


def test_unbind_without_binding_is_refused(fk, audit):
    err = refusal(fk, audit, "unbind", server="Tag2", visual="Line3", property="IsMotorOn")
    assert err.code == "invalid_value" and "unbind_properties" not in fk.calls


def test_binding_matcher_handles_text_rows():
    assert tags._binding_matches("Line3.IsMotorOn -> Tag2:Line_Motor_Run", "Line3", "IsMotorOn")
    assert tags._binding_matches("Visual: Line3, Property: IsMotorOn, Tag: X", "Line3", "IsMotorOn")
    assert not tags._binding_matches("Line3.PE1.IsMotorOn -> X", "Line3", "IsMotorOn")


# ---- force ----

def test_force_verified_by_fresh_read(fk, audit):
    fk.loaded["Tag2"].add("Line_Motor_Run")
    out = run(fk, audit, "force", server="Tag2", tag="Line_Motor_Run", value=True)
    assert out == {
        "status": "ok", "target": "Tag2.Line_Motor_Run", "written": True, "before": "False", "observed": "True",
        "verified": True, "verificationError": None,
        "evidence": {"method": "readback", "source": "fresh e3db_read_tags"},
    }
    # before-read, write, then a read AFTER the write
    assert fk.calls == ["e3db_read_tags", "e3db_force_tag", "e3db_read_tags"]
    assert "asqi_force_tag" not in fk.calls


def test_force_unverified_when_plc_does_not_take_the_write(fk, audit):
    fk.loaded["Tag2"].add("Count")
    fk.sticky.add("Count")
    out = run(fk, audit, "force", server="Tag2", tag="Count", value=99)
    assert out["written"] is True and out["verified"] is False and out["status"] == "unverified"
    assert out["observed"] == "7" and "did not take" in out["verificationError"]


def test_force_numeric_comparison_and_not_loaded(fk, audit):
    fk.loaded["Tag2"].add("Line_Speed")
    assert run(fk, audit, "force", server="Tag2", tag="Line_Speed", value="2.50")["verified"] is True
    err = refusal(fk, audit, "force", server="Tag2", tag="Count", value=1)
    assert err.code == "tag_not_found"


def test_force_rejects_missing_value(fk, audit):
    assert refusal(fk, audit, "force", server="Tag2", tag="Count", value=None).code == "invalid_value"
    assert fk.calls == []


# ---- audit ----

def test_audit_line_per_mutation_without_values_or_addresses(fk, audit):
    fk.loaded["Tag2"].add("Count")
    run(fk, audit, "configure", server="Tag2", address=GOOD_ECHO)
    run(fk, audit, "force", server="Tag2", tag="Count", value=424242)
    run(fk, audit, "disconnect", server="Tag2")
    run(fk, audit, "read", server="Tag2", tags=["Count"])
    run(fk, audit, "servers")
    lines = audit_lines(audit)
    assert [l["target"] for l in lines] == ["configure:Tag2", "force:Tag2.Count", "disconnect:Tag2"]
    assert all(l["tool"] == "e3d_tags" for l in lines)
    blob = json.dumps(lines)
    assert "424242" not in blob and "localhost" not in blob


# ---- dispatcher / app ----

def test_unknown_action_is_invalid_value(fk, audit):
    err = refusal(fk, audit, "explode")
    assert err.code == "invalid_value" and "connect" in err.message


def test_missing_server_is_invalid_value(fk, audit):
    assert refusal(fk, audit, "connect").code == "invalid_value"
    assert fk.calls == []


def test_app_tool_returns_error_envelope_and_success(fk, tmp_path):
    app = mcp_app.build_app(Config(state_dir=tmp_path), fk.upstream())

    def call(**kw):
        res = asyncio.run(app.call_tool("e3d_tags", kw))
        content = res[1] if isinstance(res, tuple) else res
        return content.get("result", content) if isinstance(content, dict) else json.loads(content[0].text)

    out = call(action="configure", server="Tag2", address="opc.tcp://198.51.100.9:4840")
    assert out["status"] == "error" and out["code"] == "target_not_emulator" and fk.calls == []
    out = call(action="configure", server="Tag2", address="builtintag://")
    assert out["status"] == "ok" and out["observed_address"] == "builtintag://"
    out = call(action="connect", server="Tag2")
    assert out["status"] == "ok" and out["observed_state"] == "Connected"
    assert (tmp_path / "audit.jsonl").exists()


# ---- add ----

ECHO_LOOPBACK = "logixecho://127.0.0.1/E3DNight/E3DNightChassis"


def test_add_creates_and_configures_echo_in_one_call(fk, audit):
    fk.add_hidden_polls = 2  # the new server is not listed at first: add must poll e3db_status
    out = run(fk, audit, "add", server="Echo1", address=ECHO_LOOPBACK)
    assert out["status"] == "ok" and out["server"] == "Echo1" and out["requested"] == "add"
    assert out["created"] is True and out["observed_state"] == "Disconnected"
    assert out["configure"]["status"] == "ok" and out["configure"]["observed_address"] == ECHO_LOOPBACK
    assert out["configure"]["echo_operating_mode"] == "Scheduled"
    assert fk.servers["Echo1"]["address"] == ECHO_LOOPBACK
    adds = [i for i, c in enumerate(fk.calls) if c == "add_server"]
    assert len(adds) == 1 and fk.args[adds[0]] == {"serverName": "Echo1"}
    assert fk.calls.count("e3db_status") >= 4 and fk.calls[-1] == "e3db_configure_server"
    assert fk.calls.index("e3db_configure_server") > max(i for i, c in enumerate(fk.calls) if c == "e3db_status")
    lines = audit_lines(audit)
    assert len(lines) == 1 and lines[0]["tool"] == "e3d_tags" and "add:Echo1" in lines[0]["target"]
    assert ECHO_LOOPBACK not in json.dumps(lines)


def test_add_without_address_creates_an_unconfigured_server(fk, audit):
    out = run(fk, audit, "add", server="Plain1")
    assert out["status"] == "ok" and out["created"] is True and "configure" not in out
    assert "e3db_configure_server" not in fk.calls and fk.servers["Plain1"]["address"] == ""


def test_add_unverified_when_server_never_listed(fk, audit, clock):
    fk.add_hidden_polls = 10_000
    out = run(fk, audit, "add", server="Ghost", address="builtintag://", timeout_s=2)
    assert out["status"] == "unverified" and out["created"] is False and out["observed_state"] is None
    assert "e3db_configure_server" not in fk.calls and clock.now - 1000.0 <= 3.0


def test_add_refuses_off_box_address_before_add_server(fk, audit):
    err = refusal(fk, audit, "add", server="Echo2", address="logixecho://198.51.100.9/E3DNight/E3DNightChassis")
    assert err.code == "target_not_emulator" and "Nothing was written." in err.message
    assert "add_server" not in fk.calls and "Echo2" not in fk.servers
    assert audit_lines(audit)[-1]["code"] == "target_not_emulator"


def test_add_refuses_existing_server(fk, audit):
    err = refusal(fk, audit, "add", server="Tag2", address="builtintag://")
    assert err.code == "invalid_value" and "Tag2" in err.message and "Nothing was written." in err.message
    assert "add_server" not in fk.calls and "e3db_configure_server" not in fk.calls
    assert fk.servers["Tag2"]["address"] == ""
    assert audit_lines(audit)[-1]["code"] == "invalid_value"


def test_add_failure_after_creation_carries_state(fk, audit, monkeypatch):
    monkeypatch.setattr(fk, "_configure", lambda a: bridge_fail("invalid_value", "bad Echo address"))
    err = refusal(fk, audit, "add", server="Echo3", address=ECHO_LOOPBACK)
    assert err.code == "invalid_value" and "bad Echo address" in err.message
    assert err.state and err.state["created"] is True and "Echo3" in fk.servers


# ---- configure error codes ----

def test_configure_maps_bridge_invalid_value(fk, audit, monkeypatch):
    msg = "Echo operating mode 'Scheduled' is not offered. The address was restored to '' and read back."
    monkeypatch.setattr(fk, "_configure", lambda a: bridge_fail("invalid_value", msg))
    err = refusal(fk, audit, "configure", server="Tag2", address=ECHO_LOOPBACK)
    assert err.code == "invalid_value" and "The address was restored" in err.message
    monkeypatch.setattr(fk, "_configure", lambda a: bridge_fail("app_not_responding", "server has no Configuration object."))
    assert refusal(fk, audit, "configure", server="Tag2", address=ECHO_LOOPBACK).code == "app_not_responding"


# ---- direction-aware load guard ----

def test_parse_tags_direction_word_is_not_a_type():
    rows = tags.parse_tags("MTR_C1, Bidirectional\nLamp_1, input\nCmd_2, OUTPUT\nJam_Timer, TIMER\nCount, DINT")
    assert rows[0] == {"name": "MTR_C1", "type": None, "direction": "Bidirectional"}
    assert rows[1] == {"name": "Lamp_1", "type": None, "direction": "input"}
    assert rows[2] == {"name": "Cmd_2", "type": None, "direction": "OUTPUT"}
    assert rows[3] == {"name": "Jam_Timer", "type": "TIMER"} and rows[4] == {"name": "Count", "type": "DINT"}
    assert tags.parse_tags([{"Name": "X", "DataType": "Output"}]) == [{"name": "X", "type": None, "direction": "Output"}]
    assert not any(tags.is_unsupported_type(w) for w in ("Input", "Output", "Bidirectional", "bidirectional", "OUTPUT"))
    assert tags.is_unsupported_type("TIMER")


def test_load_accepts_bidirectional_bool_and_refuses_timer(fk, audit, monkeypatch):
    monkeypatch.setattr(fk, "_list_tags", lambda a: fk._result("MTR_C1, Bidirectional\nJam_Timer, TIMER"))
    out = run(fk, audit, "load", server="Tag2", tags=["MTR_C1"])
    assert out["status"] == "ok" and fk.loaded["Tag2"] == {"MTR_C1"}
    err = refusal(fk, audit, "load", server="Tag2", tags=["Jam_Timer"])
    assert err.code == "tag_type_unsupported" and "Jam_Timer" not in fk.loaded["Tag2"]


# ---- bind access ----

def test_bind_custom_property_defaults_to_read_from_plc(fk, audit):
    fk.custom_props.add(("Lamp1", "Lit"))
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Lamp1", property="Lit")
    assert out["status"] == "ok" and out["access"] == "ReadFromPLC" and out["custom"] is True
    assert fk.access[("Lamp1", "Lit")] == "ReadFromPLC"
    assert fk.calls.index("bind_properties") < fk.calls.index("e3db_binding_access")


def test_bind_custom_property_on_connected_server_sets_access_while_disconnected(fk, audit):
    fk.servers["Tag2"].update(address="builtintag://", state="Connected")
    fk.custom_props.add(("Lamp1", "Lit"))
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Lamp1", property="Lit")
    ops = [c for c in fk.calls if c in ("disconnect_server", "bind_properties", "e3db_binding_access", "connect_server")]
    assert ops == ["disconnect_server", "bind_properties", "e3db_binding_access", "connect_server"]
    assert out["observed_state"] == "Connected" and out["access"] == "ReadFromPLC"


def test_bind_builtin_property_keeps_default_access(fk, audit):
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn")
    assert out["access"] is None and out["custom"] is False and out["status"] == "ok"
    assert "e3db_binding_access" not in fk.calls and fk.access == {}


def test_bind_explicit_access_write_to_plc(fk, audit):
    fk.custom_props.add(("Btn1", "Pressed"))
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Btn1", property="Pressed",
              access="write_to_plc")
    assert out["access"] == "WriteToPLC" and out["custom"] is True and out["status"] == "ok"
    assert fk.access[("Btn1", "Pressed")] == "WriteToPLC"
    out = run(fk, audit, "bind", server="Tag2", tag="Count", visual="Line3", property="Speed", access="read_from_plc")
    assert out["access"] == "ReadFromPLC" and out["custom"] is False


@pytest.mark.parametrize("access", ["ReadFromPLC", "readwrite", "", "both", 3])
def test_bind_refuses_unknown_access_before_writing(fk, audit, access):
    err = refusal(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="Line3", property="IsMotorOn",
                  access=access)
    assert err.code == "invalid_value" and "read_from_plc" in err.message
    assert fk.calls == [] and fk.bindings == []
    assert audit_lines(audit)[-1]["code"] == "invalid_value"


# ---- bridge source drift ----

def test_bridge_source_has_echo_mode_arg_and_load_unload_tools():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    assert re.search(r'string echoOperatingMode\s*=\s*"Scheduled"', src)
    assert "LogixEchoConnectionProperties" in src and "TypeDescriptor.GetProperties" in src
    for tool in ("E3dbLoadTags", "E3dbUnloadTags", "E3dbReadTags", "E3dbForceTag", "E3dbConfigureServer"):
        assert f"public McpResult<string> {tool}(" in src
    assert "s.LoadItem(" in src and "s.UnloadItem(" in src
    force_body = src.split("public McpResult<string> E3dbForceTag(", 1)[1].split("static void ServerWrite", 1)[0]
    assert "ServerWrite(s, it, v)" in force_body and "ForceServerItemValue" not in force_body


def test_new_bridge_tools_are_required_features():
    for name in ("e3db_configure_server", "e3db_read_tags", "e3db_force_tag", "e3db_load_tags", "e3db_unload_tags"):
        assert name in bridge.REQUIRED_FEATURES
