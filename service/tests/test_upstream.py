"""Upstream client tests: every normalisation rule runs against the real fixture files."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok, load_fixture  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream, normalise_tool_result, parse_transport_body  # noqa: E402


def make(**kw):
    fake = FakeUpstream(**kw)
    return fake, Upstream("http://fake/mcp", client=fake.client())


def fixture_text(name):
    return load_fixture(name)["response"]["result"]["content"][0]["text"]


def test_result_object_gives_ok_and_value():
    _, up = make()
    r = up.call("find_visual", {"idOrName": "Line3"}, 5)
    assert r.ok and not r.is_error and r.error_message is None
    assert r.value == json.loads(fixture_text("call_find_visual"))["Result"]
    assert r.value["Name"] == "Line3"
    assert r.raw_text == fixture_text("call_find_visual")


def test_result_list_value():
    _, up = make()
    r = up.call("enumerate_document", {}, 5)
    assert r.ok and isinstance(r.value, list) and r.value[0]["Name"] == "SceneVisual"


def test_result_string_value():
    _, up = make()
    r = up.call("list_servers", {}, 5)
    assert r.ok and r.value == "Server: Tag2, Connected: False\r\nServer: Tag3, Connected: False\r\n"


def test_error_message_is_failure_even_when_is_error_false():
    fx = load_fixture("call_get_property")["response"]["result"]
    assert not fx.get("isError")
    _, up = make()
    r = up.call("get_property", {"visual": {"Name": "Line3"}, "propertyName": "Speed"}, 5)
    assert not r.ok and not r.is_error
    assert r.error_message == "Property 'Speed' not found"
    assert r.value is None


@pytest.mark.parametrize(
    "tool", ["asqi_read_tags", "get_detailed_visual_information"]
)
def test_is_error_true_gives_not_ok(tool):
    assert load_fixture(f"call_{tool}")["response"]["result"]["isError"] is True
    _, up = make()
    r = up.call(tool, {}, 5)
    assert not r.ok and r.is_error
    assert r.error_message == f"An error occurred invoking '{tool}'."


@pytest.mark.parametrize("tool", ["get_capabilities", "asqi_snapshot", "get_log"])
def test_non_json_text_gives_ok_with_text_value(tool):
    text = fixture_text(f"call_{tool}")
    with pytest.raises(ValueError):
        json.loads(text)
    _, up = make()
    r = up.call(tool, {}, 5)
    assert r.ok and not r.is_error
    assert r.value == text and r.raw_text == text


def test_empty_text_gives_empty_upstream_result():
    assert load_fixture("call_asqi_status")["response"]["result"]["content"] == []
    _, up = make()
    r = up.call("asqi_status", {}, 5)
    assert not r.ok and not r.is_error
    assert r.error_message == "empty upstream result"
    assert r.raw_text == ""


def test_empty_text_block_gives_empty_upstream_result():
    fake = FakeUpstream(overrides={"x": {"content": [{"type": "text", "text": ""}]}})
    r = Upstream("http://fake/mcp", client=fake.client()).call("x", {}, 5)
    assert not r.ok and r.error_message == "empty upstream result"


def test_jsonrpc_error_becomes_failed_result():
    _, up = make()
    r = up.call("no_such_tool", {}, 5)
    assert not r.ok and r.is_error and "Unknown tool" in r.error_message


@pytest.mark.parametrize("transport", ["sse", "json"])
def test_both_transports_parse_identically(transport):
    _, up = make(transport=transport)
    r = up.call("find_visual", {}, 5)
    assert r.ok and r.value["Name"] == "Line3"
    r = up.call("get_property", {}, 5)
    assert not r.ok and r.error_message == "Property 'Speed' not found"


def test_fixtures_declare_sse_and_parser_handles_multiline_and_plain():
    assert load_fixture("call_find_visual")["raw_transport"] == "sse"
    assert parse_transport_body('data: {"a":\ndata: 1}\n\n', "text/event-stream") == [{"a": 1}]
    assert parse_transport_body('{"a": 1}', "application/json") == [{"a": 1}]
    assert parse_transport_body("", "application/json") == []


def test_initialize_runs_once_per_process():
    fake, up = make()
    up.call("find_visual", {}, 5)
    up.call("get_property", {}, 5)
    up.call("list_servers", {}, 5)
    assert fake.methods().count("initialize") == 1
    assert fake.methods()[0] == "initialize"
    assert fake.tool_calls() == ["find_visual", "get_property", "list_servers"]
    assert up.server_info["version"] == "19.2.1.1"


def test_connection_refused_is_upstream_down_and_not_retried():
    fake, up = make(fail="refused")
    with pytest.raises(E3DError) as ei:
        up.call("find_visual", {}, 5)
    assert ei.value.code == "upstream_down"
    assert len(fake.requests) == 1
    assert fake.tool_calls() == []


def test_timeout_is_app_not_responding():
    _, up = make(fail="timeout")
    with pytest.raises(E3DError) as ei:
        up.call("find_visual", {}, 0.1)
    assert ei.value.code == "app_not_responding"


def test_tool_call_never_retried_on_timeout_or_refusal():
    for fail, code in (("timeout", "app_not_responding"), ("refused", "upstream_down")):
        fake, up = make(fail=fail, fail_only_tools=True)
        with pytest.raises(E3DError) as ei:
            up.call("find_visual", {}, 5)
        assert ei.value.code == code
        assert fake.tool_calls() == ["find_visual"]  # exactly one attempt


def test_failed_initialize_is_retried_on_next_call():
    fake, up = make(fail="refused")
    with pytest.raises(E3DError):
        up.call("find_visual", {}, 5)
    fake.fail = None
    assert up.call("find_visual", {}, 5).ok
    assert fake.methods().count("initialize") == 2


# ---- camelCase bridge replies (F14) ----

LIVE_DIR = Path(__file__).parent / "fixtures" / "upstream" / "live"


def _text_reply(text):
    return {"content": [{"type": "text", "text": text}]}


def test_camelcase_result_is_unwrapped():
    fake = FakeUpstream(overrides={"e3db_x": bridge_ok({"a": 1}), "e3db_y": _text_reply('{"errorMessage":"boom"}')})
    up = Upstream("http://fake/mcp", client=fake.client())
    r = up.call("e3db_x", {}, 5)
    assert r.ok and json.loads(r.value) == {"a": 1}
    r = up.call("e3db_y", {}, 5)
    assert not r.ok and r.error_message == "boom"
    # built-in PascalCase is unchanged
    assert normalise_tool_result(_text_reply('{"Result": {"a": 1}}')).value == {"a": 1}


def test_bridge_error_payload_is_a_failure():
    fake = FakeUpstream(overrides={"e3db_x": bridge_fail("tag_not_found", "tag 'T' not loaded")})
    r = Upstream("http://fake/mcp", client=fake.client()).call("e3db_x", {}, 5)
    assert not r.ok and not r.is_error
    assert r.error_message == "tag_not_found: tag 'T' not loaded"
    # the object form (not JSON text) is handled too
    r = normalise_tool_result(_text_reply(json.dumps({"result": {"e3db_error": {"code": "c", "message": "m"}}})))
    assert not r.ok and r.error_message == "c: m"


def test_empty_reply_wording():
    fake = FakeUpstream(overrides={"e3db_x": {"content": []}})
    up = Upstream("http://fake/mcp", client=fake.client())
    msg = up.call("e3db_x", {}, 5).error_message
    assert "an exception escaped the bridge; see e3d_observe log" in msg
    assert "0.4.0" not in msg


def test_empty_bridge_reply_names_the_tool():
    fake = FakeUpstream(overrides={"e3db_x": {"content": []}, "plain": {"content": []}})
    up = Upstream("http://fake/mcp", client=fake.client())
    r = up.call("e3db_x", {}, 5)
    assert not r.ok
    assert r.error_message == "e3db_x returned an empty reply (an exception escaped the bridge; see e3d_observe log)"
    assert up.call("plain", {}, 5).error_message == "empty upstream result"


def test_live_fixtures_parse():
    files = sorted(LIVE_DIR.glob("*.json"))
    assert files
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        assert d["response"]["jsonrpc"] == "2.0" and "content" in d["response"]["result"]
        blocks = d["response"]["result"]["content"]
        r = normalise_tool_result(d["response"]["result"], "e3db_x")
        if blocks:
            assert r.ok and isinstance(json.loads(r.value), dict)
        else:
            assert not r.ok and "empty reply" in r.error_message


def test_no_test_fakes_pascalcase_bridge_result():
    """Bridge (e3db_*) fakes must use bridge_ok/bridge_fail, never a hand-rolled ``"Result": json.dumps(...)``."""
    bad = [
        p.name
        for p in Path(__file__).parent.glob("test_*.py")
        if p.name != Path(__file__).name
        and re.search(r'"Result"\s*:\s*json\.dumps\(', p.read_text(encoding="utf-8"))
    ]
    assert bad == []


def test_save_copy_live_shape_is_ok():
    live = json.loads((LIVE_DIR / "e3db_save_copy.json").read_text(encoding="utf-8"))
    fake = FakeUpstream(overrides={"e3db_save_copy": live["response"]["result"]})
    r = Upstream("http://fake/mcp", client=fake.client()).call("e3db_save_copy", {"name": "e3d-ci-base"}, 5)
    assert r.ok
    payload = json.loads(r.value)
    assert payload["exported"] is True and payload["exists"] is True and payload["bytes"] == 148132


def test_e3d_get_live_shape_returns_value():
    from service import core

    payload = {"Name": {"value": "Light1", "type": "String", "read_only": False}}
    fake = FakeUpstream(overrides={"e3db_get_props": bridge_ok(payload)})
    out = core.get_props(Upstream("http://fake/mcp", client=fake.client()), "Light1", ["Name"])
    assert out == payload
