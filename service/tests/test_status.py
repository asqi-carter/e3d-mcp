"""e3d_health / e3d_status tests against the recorded upstream fixtures."""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_ok, load_fixture  # noqa: E402
from service import __version__, core, mcp_app  # noqa: E402
from service.config import Config  # noqa: E402
from service.upstream import Upstream  # noqa: E402


def make(**kw):
    fake = FakeUpstream(**kw)
    return fake, Upstream("http://fake/mcp", client=fake.client())


STATE = {
    "time": 65.24,
    "running": False,
    "speed": 1,
    "document": {"name": "e3d-ci-base", "path": "C:\\demos\\e3d-ci-base.demo3d", "ai_modified": False},
    "visual_count": 12,
    "servers": [{"name": "Tag2", "state": "Disconnected"}],
    "camera": {"position": [1, 2, 3], "target": [0, 0, 0]},
}


def make_state(**kw):
    """Fake upstream whose ``e3db_status`` returns ``STATE``."""
    overrides = {"e3db_status": bridge_ok(STATE)}
    overrides.update(kw.pop("overrides", {}))
    return make(overrides=overrides, **kw)


def text_override(text):
    return {"content": [{"type": "text", "text": text}]}


def test_instructions_short_and_say_status_first():
    lines = mcp_app.INSTRUCTIONS.strip().splitlines()
    assert len(lines) <= 20
    text = mcp_app.INSTRUCTIONS.lower()
    assert "e3d_status" in text and "first" in text and "verify" in text
    app = mcp_app.build_app(Config(), make()[1])
    assert app.instructions == mcp_app.INSTRUCTIONS


def test_health_ok():
    _, up = make()
    h = mcp_app.health(up)
    assert h == {
        "ok": True,
        "service_version": __version__,
        "upstream_url": "http://fake/mcp",
        "upstream_reachable": True,
        "upstream_server_version": "19.2.1.1",
        "tool_count": 61,
    }


def test_health_upstream_down():
    _, up = make(fail="refused")
    h = mcp_app.health(up)
    assert h["ok"] is False and h["upstream_reachable"] is False
    assert h["upstream_server_version"] is None and h["tool_count"] is None
    assert set(h) == {
        "ok", "service_version", "upstream_url", "upstream_reachable",
        "upstream_server_version", "tool_count",
    }


def test_status_servers_from_fixture():
    _, up = make_state()
    s = mcp_app.status(up)
    assert s["servers"] == [
        {"name": "Tag2", "connected": False},
        {"name": "Tag3", "connected": False},
    ]
    assert s["warnings"] == []
    assert s["capabilities"]["permissions"]["AllowSceneRead"] is True
    assert "asqi-e3d" in s["capabilities"]["skills"]
    assert s["state"] == STATE
    assert "snapshot" not in s


def test_status_enumerate_limited_to_50_with_truncated():
    total = len(json.loads(load_fixture("call_enumerate_document")["response"]["result"]["content"][0]["text"])["Result"])
    assert total > 50
    _, up = make()
    doc = mcp_app.status(up)["document"]
    assert doc["visual_count"] == total
    assert len(doc["names"]) == 50 and doc["truncated"] is True
    assert doc["names"][0] == "SceneVisual"


def test_status_small_document_not_truncated():
    items = [{"Name": f"V{i}"} for i in range(3)]
    _, up = make(overrides={"enumerate_document": text_override(json.dumps({"Result": items}))})
    doc = mcp_app.status(up)["document"]
    assert doc == {"visual_count": 3, "names": ["V0", "V1", "V2"], "truncated": False}


def test_status_reports_document_name_and_path():
    _, up = make_state()
    state = mcp_app.status(up)["state"]
    assert state["document"]["name"] == "e3d-ci-base"
    assert state["document"]["path"].endswith("e3d-ci-base.demo3d")
    assert state["time"] == 65.24
    assert state["camera"] == {"position": [1, 2, 3], "target": [0, 0, 0]}


def test_status_never_calls_asqi_tools():
    fake, up = make_state()
    mcp_app.status(up)
    assert "e3db_status" in fake.tool_calls()
    assert not [t for t in fake.tool_calls() if t.startswith("asqi_")]
    src = (Path(mcp_app.__file__).parent).rglob("*.py")
    assert not [str(f) for f in src if "asqi_" in f.read_text(encoding="utf-8") and "tests" not in f.parts]


def test_status_state_failure_is_warning():
    _, up = make()  # fixture upstream has no e3db_status: "Unknown tool"
    s = mcp_app.status(up)
    assert s["state"] is None
    assert any(w.startswith("e3db_status:") for w in s["warnings"])
    assert s["servers"] is not None and s["document"] is not None


def test_status_state_non_object_is_warning():
    _, up = make(overrides={"e3db_status": bridge_ok([1, 2])})
    s = mcp_app.status(up)
    assert s["state"] is None and any("e3db_status" in w for w in s["warnings"])


def test_failing_section_is_warning_not_failure():
    _, up = make_state(overrides={"list_servers": text_override(json.dumps({"ErrorMessage": "boom"}))})
    s = mcp_app.status(up)
    assert s["servers"] is None
    assert any("list_servers" in w and "boom" in w for w in s["warnings"])
    assert s["document"] is not None and s["state"] is not None


def test_all_sections_fail_when_upstream_down():
    _, up = make(fail="refused")
    s = mcp_app.status(up)
    assert len(s["warnings"]) == 4
    assert s["servers"] is None and s["document"] is None


def test_tools_registered_via_fastmcp():
    _, up = make_state()
    app = mcp_app.build_app(Config(), up)
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert {"e3d_health", "e3d_status"} <= names
    result = asyncio.run(app.call_tool("e3d_status", {}))
    payload = json.loads(result[0].text)
    assert payload["servers"][0]["name"] == "Tag2"


def test_core_parse_servers_crlf_and_garbage():
    text = "Server: A b, Connected: True\r\nnoise\r\nServer: C, Connected: False\r\n"
    assert core.parse_servers(text) == [
        {"name": "A b", "connected": True},
        {"name": "C", "connected": False},
    ]
    assert core.parse_servers("") == []


def test_core_cap_text_boundary():
    assert core.cap_text("a" * 4000)["truncated"] is False
    assert core.cap_text("a" * 4001) == {"text": "a" * 4000, "truncated": True}


def test_core_has_no_io():
    src = inspect.getsource(core)
    for banned in ("import httpx", "open(", "import socket", "import os", "pathlib", "subprocess"):
        assert banned not in src
