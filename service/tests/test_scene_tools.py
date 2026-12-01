"""e3d_find / e3d_get / e3d_set against a fake upstream that models the bridge's scene tools."""
from __future__ import annotations

import asyncio
import json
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

COLORS = ["Red", "Green", "Blue"]


class FakeScene:
    """Mimics E3dbGetProps / E3dbSetProps semantics; everything else is served from fixtures."""

    def __init__(self) -> None:
        # visual -> prop -> [value text, type, read_only]
        self.visuals: Dict[str, Dict[str, List[Any]]] = {
            "Line3": {
                "Speed": ["0.5", "Double", False],
                "Color": ["Red", "ConveyorColor", False],
                "IsBlocked": ["false", "Boolean", True],
                "Length": ["1.65", "Double", False],
            }
        }
        self.upstream_props: Dict[str, Dict[str, Any]] = {}  # built-in get_property: visual -> prop -> Result
        self.upstream_calls: List[Dict[str, Any]] = []
        self.sticky: set = set()  # props whose writes are silently ignored (verification fails)
        self.bridge_calls: List[str] = []
        self.writes = 0
        self.fake = FakeUpstream()

    def _fail(self, msg: str) -> Dict[str, Any]:
        code, _, rest = msg.partition(": ")
        return bridge_fail(code, rest)

    def _ok(self, payload: Any) -> Dict[str, Any]:
        return bridge_ok(payload)

    def _visual(self, name: str):
        return self.visuals.get(name)

    def _get(self, args: Dict[str, Any]) -> Dict[str, Any]:
        v = self._visual(args["visual"])
        if v is None:
            return self._fail(f"unknown_argument: Visual '{args['visual']}' not found.")
        for n in args["properties"]:
            if n not in v:
                return self._fail(f"unknown_property: no property '{n}' on {args['visual']} (Conveyor). "
                                  f"Available: [{', '.join(sorted(v))}]. Nothing was read.")
        custom = getattr(self, "custom", set())
        return self._ok({n: dict({"value": v[n][0], "type": v[n][1], "read_only": v[n][2]}, **({"custom": True} if n in custom else {}),
                                                   **({"aspect": getattr(self, "aspects", {})[n]} if n in getattr(self, "aspects", {}) else {}))
                         for n in args["properties"]})

    def _set(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = args["visual"]
        v = self._visual(name)
        if v is None:
            return self._fail(f"unknown_argument: Visual '{name}' not found. Nothing was written.")
        for n, val in args["properties"].items():
            if n not in v:
                return self._fail(f"unknown_property: no property '{n}' on {name} (Conveyor). "
                                  f"Available: [{', '.join(sorted(v))}]. Nothing was written.")
            if v[n][2]:
                return self._fail(f"readonly_property: '{n}' is read-only (value stays {v[n][0]}). Nothing was written.")
            if v[n][1] == "ConveyorColor" and val not in COLORS:
                return self._fail(f"invalid_value: '{val}' is not a valid ConveyorColor for '{n}' (bad). "
                                  f"Allowed: [{', '.join(COLORS)}]. Nothing was written.")
            if v[n][1] == "Vector3" and not (val.startswith("(") and val.endswith(")") and len(val.split(",")) == 3):
                return self._fail(f"invalid_value: '{val}' is not a valid Vector3 for '{n}'. Nothing was written.")
            if v[n][1] == "Double":
                try:
                    float(val)
                except ValueError:
                    return self._fail(f"invalid_value: '{val}' is not a valid Double for '{n}'. Nothing was written.")
        rows = []
        for n, val in args["properties"].items():
            before = v[n][0]
            if args.get("dryRun"):
                rows.append({"property": n, "before": before, "after": None, "written": False, "verified": False, "error": None})
                continue
            self.writes += 1
            if n not in self.sticky:
                v[n][0] = str(float(val)).rstrip("0").rstrip(".") if v[n][1] == "Double" else val
            after = v[n][0]
            ok = after == (str(float(val)).rstrip("0").rstrip(".") if v[n][1] == "Double" else val)
            rows.append({"property": n, "before": before, "after": after, "written": True, "verified": ok,
                         "error": None if ok else f"wrote {val} but read back {after}"})
        return self._ok(rows)

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] == "get_property":
            self.fake.requests.append(msg)
            args = msg["params"]["arguments"]
            self.upstream_calls.append(args)
            found = self.upstream_props.get(args["visual"]["Name"], {})
            text = json.dumps({"Result": found[args["propertyName"]]} if args["propertyName"] in found
                              else {"ErrorMessage": "Property not found"})
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [{"type": "text", "text": text}]}}
            return self.fake._reply(request, body, "sse")
        if msg.get("method") == "tools/call" and msg["params"]["name"] in ("e3db_get_props", "e3db_set_props"):
            self.fake.requests.append(msg)
            tool, args = msg["params"]["name"], msg["params"]["arguments"]
            self.bridge_calls.append(tool)
            result = self._get(args) if tool == "e3db_get_props" else self._set(args)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))


@pytest.fixture
def scene() -> FakeScene:
    return FakeScene()


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path)


def audit_lines(audit: AuditLog) -> List[Dict[str, Any]]:
    if not audit.path.exists():
        return []
    return [json.loads(l) for l in audit.path.read_text(encoding="utf-8").splitlines()]


# ---- e3d_find ----

def test_find_pages_with_cursor(scene):
    up = scene.upstream()
    first = core.find_visuals(up, "pe", limit=2)
    assert len(first["matches"]) == 2 and first["truncated"] is True and first["next_cursor"] == "2"
    assert first["total"] > 2 and all("pe" in m["name"].lower() for m in first["matches"])
    seen = list(first["matches"])
    cursor = first["next_cursor"]
    while cursor:
        page = core.find_visuals(up, "pe", limit=2, cursor=cursor)
        seen += page["matches"]
        cursor = page["next_cursor"]
        assert page["truncated"] == (cursor is not None)
    assert len(seen) == first["total"]


def test_find_not_truncated_and_bad_cursor(scene):
    up = scene.upstream()
    out = core.find_visuals(up, "Line3")
    assert out["truncated"] is False and out["next_cursor"] is None
    assert [m["name"] for m in out["matches"]] == ["Line3"]
    with pytest.raises(E3DError) as ei:
        core.find_visuals(up, "x", cursor="abc")
    assert ei.value.code == "invalid_value"


# ---- e3d_get ----

def test_get_reports_custom_members_with_custom_true(scene):
    scene.visuals["Line3"]["Tag7"] = ["12", "Int32", False]
    scene.custom = {"Tag7"}
    out = core.get_props(scene.upstream(), "Line3", ["Speed", "Tag7"])
    assert out["Tag7"] == {"value": "12", "type": "Int32", "read_only": False, "custom": True}
    assert "custom" not in out["Speed"]


def test_get_falls_back_to_upstream_get_property(scene):
    scene.upstream_props = {"Line3": {"LoadsDeleted": "0"}}
    out = core.get_props(scene.upstream(), "Line3", ["Speed", "LoadsDeleted"])
    assert out["LoadsDeleted"] == {"value": "0", "type": None, "read_only": None, "source": "upstream"}
    assert out["Speed"] == {"value": "0.5", "type": "Double", "read_only": False}
    assert scene.upstream_calls == [{"visual": {"Name": "Line3"}, "propertyName": "LoadsDeleted"}]
    # a name the upstream cannot read either keeps the bridge's unknown_property with did_you_mean
    with pytest.raises(E3DError) as ei:
        core.get_props(scene.upstream(), "Line3", ["Speeed"])
    assert ei.value.code == "unknown_property" and "Speed" in (ei.value.did_you_mean or [])
    # a known name never touches the upstream
    scene.upstream_calls.clear()
    core.get_props(scene.upstream(), "Line3", ["Speed"])
    assert scene.upstream_calls == []


def test_set_never_falls_back_to_upstream(scene, audit):
    scene.upstream_props = {"Line3": {"LoadsDeleted": "0"}}
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {"LoadsDeleted": "1"})
    assert ei.value.code == "unknown_property"
    assert scene.upstream_calls == [] and scene.writes == 0


def test_get_reports_aspect_properties(scene):
    scene.visuals["Line3"]["Gain"] = ["2", "Double", False]
    scene.aspects = {"Gain": "PidAspect"}
    out = core.get_props(scene.upstream(), "Line3", ["Gain"])
    assert out["Gain"]["aspect"] == "PidAspect"


def test_set_sends_a_vector_as_x_y_z_text(scene, audit):
    scene.visuals["Line3"]["WorldLocation"] = ["(0,0,0)", "Vector3", False]
    out = core.set_props(scene.upstream(), audit, "Line3", {"WorldLocation": [1, 2.5, -3]})
    sent = scene.fake.requests[-1]["params"]["arguments"]["properties"]
    assert sent == {"WorldLocation": "(1,2.5,-3)"}
    assert out["status"] == "ok"


def test_get_one_bridge_call_returns_shape(scene):
    out = core.get_props(scene.upstream(), "Line3", ["Speed", "IsBlocked"])
    assert out == {
        "Speed": {"value": "0.5", "type": "Double", "read_only": False},
        "IsBlocked": {"value": "false", "type": "Boolean", "read_only": True},
    }
    assert scene.bridge_calls == ["e3db_get_props"]


def test_get_unknown_property_has_did_you_mean(scene):
    with pytest.raises(E3DError) as ei:
        core.get_props(scene.upstream(), "Line3", ["Spped"])
    err = ei.value
    assert err.code == "unknown_property"
    assert err.did_you_mean and err.did_you_mean[0] == "Speed"
    assert "Available" not in err.message


def test_get_unknown_visual(scene):
    with pytest.raises(E3DError) as ei:
        core.get_props(scene.upstream(), "Line33", ["Speed"])
    assert ei.value.code == "unknown_argument"
    assert "Line3" in ei.value.did_you_mean


# ---- e3d_set ----

def test_set_verified_exact_shape(scene, audit):
    out = core.set_props(scene.upstream(), audit, "Line3", {"Speed": 1})
    assert out["status"] == "ok"
    assert out["results"] == [{
        "status": "ok", "target": "Line3.Speed", "written": True, "before": "0.5", "observed": "1",
        "verified": True, "verificationError": None, "evidence": {"method": "readback"},
    }]
    assert scene.visuals["Line3"]["Speed"][0] == "1"
    lines = audit_lines(audit)
    assert len(lines) == 1 and lines[0]["tool"] == "e3d_set" and lines[0]["target"] == "Line3.Speed"
    assert lines[0]["outcome"] == "ok"
    assert "1" not in json.dumps({k: v for k, v in lines[0].items() if k not in ("ts", "ms")}).replace("e3d_set", "")


def test_set_multiple_one_result_each(scene, audit):
    out = core.set_props(scene.upstream(), audit, "Line3", {"Speed": 2, "Color": "Blue"})
    assert [r["target"] for r in out["results"]] == ["Line3.Speed", "Line3.Color"]
    assert all(r["verified"] for r in out["results"]) and out["status"] == "ok"
    assert len(audit_lines(audit)) == 1


def test_set_not_ok_unless_every_property_verified(scene, audit):
    scene.sticky.add("Length")
    out = core.set_props(scene.upstream(), audit, "Line3", {"Speed": 3, "Length": 9})
    assert out["status"] == "unverified"
    good, bad = out["results"]
    assert good["status"] == "ok" and good["verified"] is True
    assert bad["status"] == "unverified" and bad["verified"] is False and bad["written"] is True
    assert bad["observed"] == "1.65" and "read back" in bad["verificationError"]
    assert audit_lines(audit)[0]["outcome"] == "unverified"


def test_set_readonly_property_refused(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {"IsBlocked": True})
    assert ei.value.code == "readonly_property"
    assert "Nothing was written." in ei.value.message
    assert scene.writes == 0
    line = audit_lines(audit)[0]
    assert line["outcome"] == "refused" and line["code"] == "readonly_property"


def test_set_invalid_enum_lists_allowed_names(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {"Color": "Purple"})
    assert ei.value.code == "invalid_value"
    assert ei.value.did_you_mean == COLORS
    assert scene.writes == 0 and scene.visuals["Line3"]["Color"][0] == "Red"


def test_set_refuses_whole_call_before_writing_any(scene, audit):
    with pytest.raises(E3DError):
        core.set_props(scene.upstream(), audit, "Line3", {"Speed": 5, "Color": "Purple"})
    assert scene.visuals["Line3"]["Speed"][0] == "0.5"


def test_set_unknown_visual(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line", {"Speed": 1})
    assert ei.value.code == "unknown_argument"
    assert audit_lines(audit)[0]["code"] == "unknown_argument"


def test_set_unknown_property_has_did_you_mean(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {"Spedd": 1})
    assert ei.value.code == "unknown_property" and ei.value.did_you_mean[0] == "Speed"


def test_set_dry_run_writes_nothing(scene, audit):
    out = core.set_props(scene.upstream(), audit, "Line3", {"Speed": 7}, dry_run=True)
    assert out["status"] == "dry_run" and out["dry_run"] is True
    r = out["results"][0]
    assert r["written"] is False and r["before"] == "0.5" and r["observed"] is None
    assert scene.writes == 0 and scene.visuals["Line3"]["Speed"][0] == "0.5"
    assert audit_lines(audit)[0]["outcome"] == "dry_run"


def test_set_dry_run_still_validates(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {"Color": "Purple"}, dry_run=True)
    assert ei.value.code == "invalid_value"


def test_set_calls_guard_check_mutation(scene, audit, monkeypatch):
    seen = []
    real = core.guard.check_mutation
    monkeypatch.setattr(core.guard, "check_mutation", lambda t, a=None: (seen.append((t, dict(a))), real(t, a))[1])
    core.set_props(scene.upstream(), audit, "Line3", {"Speed": 1})
    assert seen == [("e3d_set", {"visual": "Line3", "properties": {"Speed": 1}, "dry_run": False})]


def test_set_guard_refusal_before_any_bridge_call(scene, audit, monkeypatch):
    def boom(tool, args=None):
        raise E3DError("unknown_argument", "nope. Nothing was written.")
    monkeypatch.setattr(core.guard, "check_mutation", boom)
    with pytest.raises(E3DError):
        core.set_props(scene.upstream(), audit, "Line3", {"Speed": 1})
    assert scene.bridge_calls == []
    assert len(audit_lines(audit)) == 1


def test_set_rejects_empty_properties(scene, audit):
    with pytest.raises(E3DError) as ei:
        core.set_props(scene.upstream(), audit, "Line3", {})
    assert ei.value.code == "invalid_value" and scene.bridge_calls == []


# ---- through the MCP app ----

def _app(scene: FakeScene, tmp_path):
    return mcp_app.build_app(Config(state_dir=tmp_path), scene.upstream())


def _call(app, name: str, args: Dict[str, Any]) -> Any:
    out = asyncio.run(app.call_tool(name, args))
    content = out[0] if isinstance(out, tuple) else out
    return json.loads(content[0].text)


def test_app_registers_and_runs_scene_tools(scene, tmp_path):
    app = _app(scene, tmp_path)
    got = _call(app, "e3d_set", {"visual": "Line3", "properties": {"Speed": 1}})
    assert got["status"] == "ok" and got["results"][0]["evidence"] == {"method": "readback"}
    got = _call(app, "e3d_get", {"visual": "Line3", "properties": ["Speed"]})
    assert got["Speed"]["value"] == "1"
    got = _call(app, "e3d_find", {"name_contains": "Line3"})
    assert got["matches"][0]["name"] == "Line3"
    assert len((tmp_path / "audit.jsonl").read_text().splitlines()) == 1


def test_app_returns_error_envelope(scene, tmp_path):
    app = _app(scene, tmp_path)
    got = _call(app, "e3d_set", {"visual": "Line3", "properties": {"IsBlocked": True}})
    assert got["status"] == "error" and got["code"] == "readonly_property"
    got = _call(app, "e3d_get", {"visual": "Line3", "properties": ["Spped"]})
    assert got["code"] == "unknown_property" and "Speed" in got["did_you_mean"]


# ---- e3d_scene load_type sizing and movement through the MCP app ----

def _load_app(tmp_path):
    from test_scene_setters import FakeScene as LoadModel  # same fake of the load tools the setters tests use
    model = LoadModel()
    return model, mcp_app.build_app(Config(state_dir=tmp_path, data_dir=tmp_path), model.upstream())


def test_app_load_type_takes_size_conveyor_and_verify_s(tmp_path):
    model, app = _load_app(tmp_path)
    got = _call(app, "e3d_scene", {"action": "load_type", "creator": "Source1", "template": "Crate", "length": 0.5,
                                   "width": 0.25, "height": 0.1, "conveyor": "Belt1", "verify_s": 2})
    assert got["status"] == "ok" and got["load_size"] == {"length": 0.5, "width": 0.25, "height": 0.1, "source": "given"}
    assert got["motion"]["verify_s"] == 2 and got["motion"]["created"] == 2 and got["motion"]["moved"] == 1
    assert "Model time advanced" in got["note"] and model.time == 2.0
    assert [c[1]["seconds"] for c in model.calls if c[0] == "e3db_run_for"] == [1, 1]


def test_app_load_type_default_verifies_for_six_seconds(tmp_path):
    model, app = _load_app(tmp_path)
    got = _call(app, "e3d_scene", {"action": "load_type", "creator": "Source1", "template": "Crate"})
    assert got["motion"]["verify_s"] == 6 and got["load_size"]["source"] == "template" and model.time == 6.0


def test_app_load_type_not_moving_is_unverified_and_wide_load_is_refused(tmp_path):
    model, app = _load_app(tmp_path)
    got = _call(app, "e3d_scene", {"action": "load_type", "creator": "Source1", "template": "Crate", "width": 0.9,
                                   "conveyor": "Belt1"})
    assert got["status"] == "error" and got["code"] == "invalid_value" and model.factory_size is None
    model.speed = 0.0
    got = _call(app, "e3d_scene", {"action": "load_type", "creator": "Source1", "template": "Crate", "verify_s": 2})
    assert got["status"] == "unverified" and got["motion"]["moved"] == 0 and got["problems"]


def test_app_scene_tool_signature_has_the_new_arguments(tmp_path):
    _, app = _load_app(tmp_path)
    tool = next(t for t in asyncio.run(app.list_tools()) if t.name == "e3d_scene")
    props = tool.inputSchema["properties"]
    assert {"length", "width", "height", "conveyor", "verify_s"} <= set(props)
    assert "verify_s" in tool.description and "Model time advances" in tool.description
