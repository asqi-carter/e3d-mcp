"""e3d_scene (load_type, scene, texture, get) against a fake upstream that models the bridge's scene tools."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge as bridge_mod, guard, scene  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

SCENE_TOOLS = ("e3db_set_load_factory", "e3db_scene", "e3db_apply_texture", "e3db_loads", "e3db_run_for")
BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"


def _text_ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload)}]}


class FakeScene:
    """Mimics the three scene tools; ``replies`` overrides a tool's reply payload, ``fail`` makes one tool fail."""

    def __init__(self) -> None:
        self.state = {"top_color": "#000000", "bottom_color": "#111111", "show_floor": True}
        self.items = 1
        self.textures: List[str] = []
        self.calls: List[Any] = []
        self.replies: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = {}
        self.fail: Dict[str, Any] = {}
        self.fake = FakeUpstream()
        # name -> {"Id", "IsLoad", "PhysicsEnabled", "Visible"}; a snapshot is consumed by the factory like the real build
        self.visuals: Dict[str, Dict[str, Any]] = {"Crate": {"Id": "id-crate", "IsLoad": False}}
        self.template_is_load = False
        self.factory_type = "XmlDocumentVisualFactory"
        self.consume_snapshot = True
        self.remove_template = False
        self.snapshot_not_physics = False
        # size and motion model: a Crate template of 0.4 x 0.3 x 0.2 m; conveyors by name with their Width
        self.template_size: Any = {"length": 0.4, "width": 0.3, "height": 0.2}
        self.conveyors: Dict[str, float] = {"Belt1": 0.5}
        self.time = 0.0
        self.factory_size: Any = None   # set by e3db_set_load_factory
        self.spawn = True               # each run_for creates one load at the source
        self.speed = 0.5                # m/s of every load; 0 = loads sit still
        self.load_scale = 1.0           # created loads are this much bigger than the target (size check)
        self.loads: Dict[str, Dict[str, Any]] = {}
        self.counter = 0

    def builtin(self, tool: str, a: Dict[str, Any]) -> Any:
        """Built-in upstream tools used by load_type: find_visual, copy_visual, delete_visual (modify_visual is never needed)."""
        if tool == "find_visual":
            v = self.visuals.get(a["idOrName"])
            return {"Name": a["idOrName"], "Id": v["Id"], "WorldLocation": "(1, 2, 3)"} if v else None
        if tool == "copy_visual":
            item = a["copyVisuals"][0]
            name = item["CopyModifier"]["Name"]
            self.visuals[name] = {"Id": "id-" + name, "IsLoad": self.visuals[item["Name"]]["IsLoad"]}
            return "Success"
        name = a["visualName"]
        if name not in self.visuals:
            return None
        del self.visuals[name]
        return "Success"

    def call(self, tool: str, a: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((tool, a))
        if tool in self.fail:
            return bridge_fail(*self.fail[tool])
        if tool == "e3db_set_load_factory":
            if self.items == 0:
                return bridge_fail("invalid_value", f"'{a['creator']}' has no Items to set a factory on. Nothing was written.")
            snap = self.visuals.get(a["snapshot"])
            if self.template_is_load or self.visuals.get(a["template"], {}).get("IsLoad"):
                return bridge_fail("invalid_value", f"template '{a['template']}' is a load in flight (IsLoad is true). Nothing was written.")
            if snap is None:
                return bridge_fail("unknown_argument", f"Visual '{a['snapshot']}' not found. Nothing was written.")
            if self.snapshot_not_physics:
                return bridge_fail("invalid_value", f"snapshot '{a['snapshot']}' (Visual) is not a PhysicsObject, so it cannot be a load. Nothing was written.")
            given = {k: a[k] for k in ("length", "width", "height") if k in a}
            if self.template_size is None and len(given) < 3:
                return bridge_fail("invalid_value", "the size of template 'Crate' (Box) is unreadable (no Length/Width/Height and no world bounds); pass length, width and height. Nothing was written.")
            size = {**(self.template_size or {}), **given}
            if "conveyor" in a and size["width"] > self.conveyors[a["conveyor"]] + 1e-6:
                return bridge_fail("invalid_value", f"load width {size['width']} m is above the Width {self.conveyors[a['conveyor']]} m of conveyor '{a['conveyor']}'. Nothing was written.")
            self.factory_size = {**size, "source": "given" if given else "template"}
            snap.update({"IsLoad": True, "PhysicsEnabled": True, "Visible": True})  # the bridge makes the snapshot a load
            if self.consume_snapshot:
                del self.visuals[a["snapshot"]]
            if self.remove_template:
                self.visuals.pop(a["template"], None)
            payload = {"creator": a["creator"], "template": a["template"], "snapshot": a["snapshot"], "items": self.items,
                       "before": "Box", "factory": "Anything", "factory_type": self.factory_type,
                       "from_visual": self.factory_type == "VisualFactoryFromVisual",
                       "template_exists": a["template"] in self.visuals, "snapshot_consumed": a["snapshot"] not in self.visuals,
                       "snapshot_is_load": True, "factory_is_load": True, "load_size": self.factory_size}
        elif tool == "e3db_loads":
            payload = [{"name": n, "location": "({:.3f},0,0)".format(v["x"]), "size": v["size"]} for n, v in self.loads.items()]
        elif tool == "e3db_run_for":
            t0 = self.time
            self.time += a["seconds"]
            for v in self.loads.values():
                v["x"] += self.speed * a["seconds"]
            if self.spawn and self.factory_size:
                self.counter += 1
                size = {k: self.factory_size[k] * self.load_scale for k in ("length", "width", "height")}
                self.loads[f"Load{self.counter}"] = {"x": 0.0, "size": size}
            payload = {"status": "reached", "t0": t0, "t1": self.time, "target": self.time, "wall_ms": 5, "mode": a["mode"]}
        elif tool == "e3db_scene":
            for arg, key in (("topColor", "top_color"), ("bottomColor", "bottom_color"), ("showFloor", "show_floor")):
                if arg in a:
                    self.state[key] = a[arg]
            payload = {**self.state, "written": [k for k in a]}
        else:
            name = Path(a["imagePath"]).stem
            added = name not in self.textures
            if added:
                self.textures.append(name)
            payload = {"visual": a["visual"], "texture": name, "added": added, "textures": len(self.textures),
                       "applied": name, "width": 64, "height": 32}
        if tool in self.replies:
            payload = self.replies[tool](a, payload)
        return bridge_ok(payload)

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] in ("find_visual", "copy_visual", "delete_visual"):
            self.fake.requests.append(msg)
            self.calls.append((msg["params"]["name"], msg["params"]["arguments"]))
            value = self.builtin(msg["params"]["name"], msg["params"]["arguments"])
            reply = _text_ok({"Result": value}) if value is not None else _text_ok({"ErrorMessage": "Visual not found"})
            return self.fake._reply(request, {"jsonrpc": "2.0", "id": msg["id"], "result": reply}, "sse")
        if msg.get("method") == "tools/call" and msg["params"]["name"] in SCENE_TOOLS:
            self.fake.requests.append(msg)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": self.call(msg["params"]["name"], msg["params"]["arguments"])}
            return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))


@pytest.fixture
def model() -> FakeScene:
    return FakeScene()


@pytest.fixture
def cfg(tmp_path) -> Config:
    data = tmp_path / "data"
    (data / "textures").mkdir(parents=True)
    (data / "textures" / "logo.png").write_bytes(b"\x89PNG")
    (tmp_path / "secret.png").write_bytes(b"x")
    return Config(data_dir=data, state_dir=tmp_path / "state")


@pytest.fixture
def audit(cfg) -> AuditLog:
    return AuditLog(cfg.state_dir)


def run(model: FakeScene, cfg: Config, audit: AuditLog, action: str, **kw: Any) -> Dict[str, Any]:
    return scene.run_scene(model.upstream(), audit, cfg, action, **kw)


def audit_lines(cfg: Config) -> List[Dict[str, Any]]:
    path = cfg.state_dir / "audit.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


# ---- load_type ----

def bridge_calls(model: FakeScene) -> List[Any]:
    return [c for c in model.calls if c[0] == "e3db_set_load_factory"]


def test_load_type_snapshot_route(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", verify_s=0)
    assert out["status"] == "ok" and out["factory_type"] == "XmlDocumentVisualFactory"
    assert out["template_exists"] is True and out["snapshot_consumed"] is True and out["snapshot"] == "Crate__load"
    assert [c[0] for c in model.calls] == ["find_visual", "find_visual", "copy_visual", "find_visual", "e3db_set_load_factory"]
    copy = model.calls[2][1]["copyVisuals"][0]
    assert copy["Name"] == "Crate" and copy["Id"] == "id-crate" and copy["CopyModifier"]["Name"] == "Crate__load"
    assert model.calls[-1] == ("e3db_set_load_factory", {"creator": "Source1", "template": "Crate", "snapshot": "Crate__load"})
    assert "Crate" in model.visuals and "Crate__load" not in model.visuals


def test_load_type_no_modify_visual(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert "modify_visual" not in {c[0] for c in model.calls}
    assert '"modify_visual"' not in Path(scene.__file__).read_text(encoding="utf-8")
    assert out["snapshot_is_load"] is True and out["factory_is_load"] is True


def test_load_type_refusal_hint_is_specific_to_load_type(model, cfg, audit):
    model.snapshot_not_physics = True
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert ei.value.code == "invalid_value" and "PhysicsObject" in ei.value.message
    assert ei.value.hint == scene.LOAD_TYPE_HINT and "invariant" not in ei.value.hint
    assert "Crate__load" not in model.visuals


def test_load_type_refuses_live_load(model, cfg, audit):
    model.template_is_load = True
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert ei.value.code == "invalid_value" and "load in flight" in ei.value.message
    assert [x["outcome"] for x in audit_lines(cfg)] == ["refused"]


def test_load_type_frozen_is_ok(model, cfg, audit):
    model.factory_type = "XmlDocumentVisualFactory"
    assert run(model, cfg, audit, "load_type", creator="Source1", template="Crate")["status"] == "ok"
    model.factory_type = "VisualFactoryFromVisual"
    model.visuals.pop("Crate__load", None)
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "ok" and out["from_visual"] is True


def test_load_type_reports_the_factory_name_without_comparing_it(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["factory"] == "Anything" and out["status"] == "ok"


def test_load_type_is_unverified_when_the_factory_or_template_is_wrong(model, cfg, audit):
    model.factory_type = "Other"
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and "Other" in out["problems"][0]
    model.factory_type, model.remove_template = "XmlDocumentVisualFactory", True
    model.visuals["Crate"] = {"Id": "id-crate", "IsLoad": False}
    model.visuals.pop("Crate__load", None)
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and out["template_exists"] is False and "no longer in the model" in out["problems"][0]


def test_load_type_cleans_snapshot(model, cfg, audit):
    model.template_is_load = True
    with pytest.raises(E3DError):
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert "Crate__load" not in model.visuals and ("delete_visual", {"visualName": "Crate__load"}) in model.calls
    model.template_is_load, model.items = False, 0
    with pytest.raises(E3DError):
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert "Crate__load" not in model.visuals and "Crate" in model.visuals


def test_load_type_unknown_template_writes_nothing(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Nope")
    assert ei.value.code == "unknown_argument"
    assert {c[0] for c in model.calls} == {"find_visual"}


def test_load_type_refuses_a_left_over_snapshot(model, cfg, audit):
    model.visuals["Crate__load"] = {"Id": "id-old", "IsLoad": True}
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert ei.value.code == "invalid_value" and "left-over" in ei.value.message
    assert "Crate__load" in model.visuals and not bridge_calls(model)


def test_bridge_load_factory_checks_live_load_and_snapshot_before_writing():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = text[text.index("public McpResult<string> E3dbSetLoadFactory("):text.index("public McpResult<string> E3dbScene(")]
    assert body.index("VisualIsLoad(t)") < body.index("!VisualIsLoad(s)") < body.index(".Factory = new VisualFactoryFromVisual(s)")
    assert body.index("VisualIsLoad(t)") < body.index("Props.IsLoad = true")
    for key in ("template_exists", "snapshot_consumed", "factory_type"):
        assert key in body


def test_load_factory_marks_snapshot():
    body = _method_body("E3dbSetLoadFactory")
    # a snapshot that is not a PhysicsObject is refused before anything is written
    assert body.index("is not a PhysicsObject") < body.index("Props.IsLoad = true")
    marks = ("Props.IsLoad = true", "Props.PhysicsEnabled = true", "Visible = true")
    assert all(m in body for m in marks)
    # set, read back with VisualIsLoad, refuse if still false, then build the factory, then IsLoad on the factory
    assert body.index("Visible = true") < body.index("!VisualIsLoad(s)") < body.index(".Factory = new VisualFactoryFromVisual(s)")
    assert body.index(".Factory = new VisualFactoryFromVisual(s)") < body.index("f.IsLoad = true")
    assert "snapshot_is_load" in body and "factory_is_load" in body


def test_load_type_refuses_no_items(model, cfg, audit):
    model.items = 0
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert ei.value.code == "invalid_value" and "no Items" in ei.value.message
    assert [x["outcome"] for x in audit_lines(cfg)] == ["refused"]


@pytest.mark.parametrize("kw", [{"creator": "S"}, {"template": "T"}, {"creator": " ", "template": "T"}, {"creator": 3, "template": "T"}])
def test_load_type_needs_two_visual_names_before_any_call(model, cfg, audit, kw):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", **kw)
    assert ei.value.code == "invalid_value" and guard.NOTHING_WRITTEN in ei.value.message
    assert model.calls == []


# ---- scene ----

def test_scene_writes_colours_and_floor_and_reads_them_back(model, cfg, audit):
    out = run(model, cfg, audit, "scene", top_color="#1e90ff", bottom_color=[0, 0, 0], show_floor=False)
    assert out["status"] == "ok"
    assert (out["top_color"], out["bottom_color"], out["show_floor"]) == ("#1E90FF", "#000000", False)
    assert model.calls == [("e3db_scene", {"topColor": "#1E90FF", "bottomColor": "#000000", "showFloor": False})]


def test_scene_leaves_out_values_it_was_not_given(model, cfg, audit):
    run(model, cfg, audit, "scene", show_floor=False)
    assert model.calls == [("e3db_scene", {"showFloor": False})]


def test_scene_unverified(model, cfg, audit):
    model.replies["e3db_scene"] = lambda a, p: {**p, "top_color": "#FFFFFF", "show_floor": True}
    out = run(model, cfg, audit, "scene", top_color="#102030", show_floor=False)
    assert out["status"] == "unverified"
    assert len(out["problems"]) == 2 and "top_color" in out["problems"][0] and "show_floor" in out["problems"][1]
    assert audit_lines(cfg)[-1]["outcome"] == "unverified"


@pytest.mark.parametrize("kw", [
    {}, {"top_color": "red"}, {"top_color": "#12345"}, {"top_color": "#GG0000"}, {"top_color": [1, 2]},
    {"top_color": [1, 2, 256]}, {"top_color": [True, 0, 0]}, {"bottom_color": 5}, {"show_floor": "yes"}, {"show_floor": 1},
    {"top_color": "#000000", "creator": "S"},
])
def test_scene_refuses_bad_values_before_any_call(model, cfg, audit, kw):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "scene", **kw)
    assert ei.value.code == "invalid_value" and guard.NOTHING_WRITTEN in ei.value.message
    assert model.calls == []


# ---- texture ----

def test_texture_applies_the_file_from_the_textures_folder(model, cfg, audit):
    out = run(model, cfg, audit, "texture", visual="Panel1", image="logo.png")
    assert out["status"] == "ok" and out["texture"] == "logo" and out["added"] is True and out["applied"] == "logo"
    (tool, args), = model.calls
    assert tool == "e3db_apply_texture" and args["visual"] == "Panel1"
    assert Path(args["imagePath"]) == (cfg.data_dir / "textures" / "logo.png").resolve()


def test_texture_twice_adds_it_once(model, cfg, audit):
    first = run(model, cfg, audit, "texture", visual="Panel1", image="logo.png")
    second = run(model, cfg, audit, "texture", visual="Panel2", image="logo.png")
    assert first["added"] is True and second["added"] is False and second["textures"] == 1


@pytest.mark.parametrize("image", ["../secret.png", "/etc/logo.png", "C:\\logo.png", "missing.png", "logo.txt", "", None, "a/../logo.png"])
def test_texture_confined(model, cfg, audit, image):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "texture", visual="Panel1", image=image)
    assert ei.value.code == "invalid_value"
    assert model.calls == []


def test_texture_is_unverified_when_the_material_reads_back_another_texture(model, cfg, audit):
    model.replies["e3db_apply_texture"] = lambda a, p: {**p, "applied": "old"}
    assert run(model, cfg, audit, "texture", visual="Panel1", image="logo.png")["status"] == "unverified"


def test_texture_bridge_refusal_is_typed(model, cfg, audit):
    model.fail["e3db_apply_texture"] = ("unknown_argument", "Visual 'Nope' not found. Nothing was written.")
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "texture", visual="Nope", image="logo.png")
    assert ei.value.code == "unknown_argument"


# ---- get ----

def test_get_is_read_only(model, cfg, audit):
    before = audit.mutations
    out = run(model, cfg, audit, "get")
    assert out == {"status": "ok", "action": "get", "top_color": "#000000", "bottom_color": "#111111", "show_floor": True}
    assert model.calls == [("e3db_scene", {})]
    assert audit.mutations == before and audit_lines(cfg)[-1]["outcome"] == "read"
    assert model.state == {"top_color": "#000000", "bottom_color": "#111111", "show_floor": True}


def test_get_takes_no_arguments(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "get", top_color="#000000")
    assert ei.value.code == "invalid_value" and model.calls == []


# ---- guard, audit, errors ----

def test_unknown_action_is_refused_with_the_list(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "paint")
    assert ei.value.code == "invalid_value" and ei.value.did_you_mean == list(scene.SCENE_ACTIONS)


def test_unknown_argument_is_refused_by_the_guard():
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_scene", {"action": "get", "colour": "#000000"})
    assert ei.value.code == "unknown_argument" and "top_color" in ei.value.did_you_mean + ["top_color"]
    assert set(guard.MUTATION_ARGS["e3d_scene"]) == {"action", "creator", "template", "top_color", "bottom_color",
                                                     "show_floor", "visual", "image", "length", "width", "height",
                                                     "conveyor", "verify_s"}


def test_one_audit_line_per_call_with_names_only(model, cfg, audit):
    run(model, cfg, audit, "scene", top_color="#ABCDEF")
    run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    run(model, cfg, audit, "texture", visual="Panel1", image="logo.png")
    run(model, cfg, audit, "get")
    with pytest.raises(E3DError):
        run(model, cfg, audit, "scene")
    lines = audit_lines(cfg)
    assert [(x["tool"], x["target"], x["outcome"]) for x in lines] == [
        ("e3d_scene", "scene", "ok"), ("e3d_scene", "load_type:Source1", "ok"), ("e3d_scene", "texture:Panel1", "ok"),
        ("e3d_scene", "get", "read"), ("e3d_scene", "scene", "refused")]
    assert lines[-1]["code"] == "invalid_value"
    assert "ABCDEF" not in (cfg.state_dir / "audit.jsonl").read_text()


def test_a_reply_that_is_not_an_object_is_bridge_outdated(model, cfg, audit):
    model.replies["e3db_scene"] = lambda a, p: ["nope"]  # type: ignore[return-value]
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "get")
    assert ei.value.code == "bridge_outdated"


def test_new_tools_are_required_features_and_the_bridge_is_0_9_0():
    for name in SCENE_TOOLS[:3] + ("e3db_loads",):
        assert name in bridge_mod.REQUIRED_FEATURES
    assert bridge_mod.BRIDGE_MIN_VERSION == "0.14.0"  # PRD 0020


# ---- bridge source ----

def _method_body(name: str) -> str:
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    start = text.index(f"public McpResult<string> {name}(")
    nxt = re.search(r"^\s*\[McpServerTool|^\s*// ----", text[start:], re.M)
    return text[start:start + nxt.start()] if nxt else text[start:]


def test_new_bridge_methods_catch_inside_ui():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    # OnUi catches inside the app.Invoke delegate and rethrows on the calling thread; RunCaught turns it into a result.
    onui = text[text.index("static T OnUi<T>("):text.index("McpResult<string> RunCaught(")]
    assert re.search(r"app\.Invoke\(new Func<int>\(\(\) => \{\s*try \{ result = f\(\); \}\s*catch \(Exception e\) \{ caught = e; \}", onui)
    caught = text[text.index("McpResult<string> RunCaught("):text.index("// ---- orientation / meta ----")]
    assert "try { return OnUi(app, () => body(app)); }" in caught and "catch (Exception e) { return ToFailure(e); }" in caught
    for method in ("E3dbSetLoadFactory", "E3dbScene", "E3dbApplyTexture"):
        body = _method_body(method)
        assert "RunCaught(McpPermission.AllowSceneModification" in body, method
        assert "Run(McpPermission" not in body.replace("RunCaught(McpPermission", ""), method
        assert "throw new ToolError" in body, method


def test_bridge_scene_methods_resolve_before_they_write():
    load = _method_body("E3dbSetLoadFactory")
    assert load.index("no Items") < load.index("new VisualFactoryFromVisual(s)") and "Props.Items[0].Factory" in load.replace("props.Items[0].Factory", "Props.Items[0].Factory")
    sc = _method_body("E3dbScene")
    assert "app.Document.Scene" in sc and sc.index("ParseHexColor(bottomColor") < sc.index("props.TopColor =")
    tex = _method_body("E3dbApplyTexture")
    assert "D3DTexture.FromImage" in tex and "Resources.Textures" in tex and "mat.Texture = reference" in tex
    assert tex.index("File.Exists") < tex.index("D3DTexture.FromImage") < tex.index("mat.Texture = reference")


def test_no_run_helper_left():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "McpResult<string> Run(" not in text
    assert not re.search(r"(?<![A-Za-z])Run\(McpPermission", text)
    assert text.count("RunCaught(McpPermission") > 20


def test_onui_rethrows_outside():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    onui = text[text.index("static T OnUi<T>("):text.index("McpResult<string> RunCaught(")]
    # the catch is inside the delegate; the carried exception is rethrown after app.Invoke returns, on the caller
    assert onui.index("catch (Exception e) { caught = e; }") < onui.index("ExceptionDispatchInfo.Capture(caught).Throw()")
    assert onui.index("app.Invoke(") < onui.index("ExceptionDispatchInfo.Capture(caught).Throw()")
    # the async tools go through OnUi too, so their throws are carried out the same way
    for method in ("E3dbRunFor", "E3dbRunUntil"):
        start = text.index(f"public Task<McpResult<string>> {method}(")
        body = text[start:text.index("[McpServerTool", start)]
        assert "OnUi(app," in body and "catch (Exception e) { return ToFailure(e); }" in body, method


# ---- load size and movement ----

def factory_args(model: FakeScene) -> Dict[str, Any]:
    return bridge_calls(model)[-1][1]


def test_load_size_from_template(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", verify_s=0)
    assert out["status"] == "ok"
    assert out["load_size"] == {"length": 0.4, "width": 0.3, "height": 0.2, "source": "template"}
    assert not {"length", "width", "height", "conveyor"} & set(factory_args(model))


def test_load_size_given(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", length=0.5, width=0.25, height=0.1, verify_s=0)
    assert out["load_size"] == {"length": 0.5, "width": 0.25, "height": 0.1, "source": "given"}
    assert (factory_args(model)["length"], factory_args(model)["width"], factory_args(model)["height"]) == (0.5, 0.25, 0.1)
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", width=0.2, verify_s=0)
    assert out["load_size"] == {"length": 0.4, "width": 0.2, "height": 0.2, "source": "given"}


def test_load_size_unreadable_and_not_given_is_refused(model, cfg, audit):
    model.template_size = None
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate", verify_s=0)
    assert ei.value.code == "invalid_value" and "unreadable" in ei.value.message
    assert model.factory_size is None and "Crate__load" not in model.visuals
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", length=1, width=1, height=1, verify_s=0)
    assert out["load_size"]["source"] == "given"


def test_load_wider_than_conveyor_still_refused(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate", width=0.6, conveyor="Belt1", verify_s=0)
    assert ei.value.code == "invalid_value" and "Width" in ei.value.message
    assert model.factory_size is None and "Crate__load" not in model.visuals
    assert run(model, cfg, audit, "load_type", creator="Source1", template="Crate", width=0.5, conveyor="Belt1", verify_s=0)["status"] == "ok"
    assert factory_args(model)["conveyor"] == "Belt1"


@pytest.mark.parametrize("kw", [{"length": 0}, {"width": -1}, {"height": "tall"}, {"length": True}, {"width": float("nan")},
                                {"conveyor": " "}, {"verify_s": -1}, {"verify_s": 0.1}, {"verify_s": "6"}, {"verify_s": 2000}])
def test_load_type_refuses_bad_size_arguments_before_any_call(model, cfg, audit, kw):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "load_type", creator="Source1", template="Crate", **kw)
    assert ei.value.code == "invalid_value" and model.calls == []


def test_size_arguments_belong_to_load_type_only(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, cfg, audit, "scene", top_color="#000000", verify_s=6)
    assert ei.value.code == "invalid_value" and model.calls == []


def test_load_type_verify_moving(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "ok" and "problems" not in out
    assert out["motion"]["created"] == 2 and out["motion"]["moved"] == 1 and out["motion"]["size_ok"] is True
    assert out["motion"]["verify_s"] == 6 and out["motion"]["max_displacement_m"] == pytest.approx(1.5)
    tools = [c[0] for c in model.calls if c[0] in ("e3db_loads", "e3db_run_for")]
    assert tools == ["e3db_loads", "e3db_run_for", "e3db_loads", "e3db_run_for", "e3db_loads"]
    assert [c[1]["seconds"] for c in model.calls if c[0] == "e3db_run_for"] == [3, 3]
    assert out["model_time"] == {"advanced": True, "t0": 0.0, "t1": 6.0} and "Model time advanced" in out["note"]
    assert [x["outcome"] for x in audit_lines(cfg)] == ["ok"]  # one audit line for the whole call


def test_load_type_verify_skipped(model, cfg, audit):
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", verify_s=0)
    assert out["motion"]["verify_s"] == 0 and out["motion"]["created"] is None and out["model_time"]["advanced"] is False
    assert "did not advance" in out["note"] and model.time == 0.0
    assert not [c for c in model.calls if c[0] in ("e3db_loads", "e3db_run_for")]


def test_load_type_reports_not_moving(model, cfg, audit):
    model.speed = 0.0
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate", verify_s=4)
    assert out["status"] == "unverified" and out["motion"]["created"] == 2 and out["motion"]["moved"] == 0
    assert out["motion"]["max_displacement_m"] == 0 and any("moved" in p for p in out["problems"])
    assert [c[1]["seconds"] for c in model.calls if c[0] == "e3db_run_for"] == [2, 2]
    assert audit_lines(cfg)[-1]["outcome"] == "unverified"


def test_load_type_reports_nothing_created(model, cfg, audit):
    model.spawn = False
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and out["motion"]["created"] == 0 and out["motion"]["size_ok"] is False
    assert any("no load was created" in p for p in out["problems"])


def test_load_type_ignores_loads_that_were_already_there(model, cfg, audit):
    model.spawn = False
    model.loads["Old"] = {"x": 0.0, "size": {"length": 9, "width": 9, "height": 9}}
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["motion"]["created"] == 0 and out["motion"]["moved"] == 0


def test_load_type_reports_a_wrong_size(model, cfg, audit):
    model.load_scale = 1.2
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and out["motion"]["size_ok"] is False and out["motion"]["moved"] == 1
    assert any("5%" in p for p in out["problems"])
    model.load_scale, model.loads = 1.04, {}
    model.visuals.pop("Crate__load", None)
    assert run(model, cfg, audit, "load_type", creator="Source1", template="Crate")["motion"]["size_ok"] is True


def test_load_type_run_error_is_reported_not_raised(model, cfg, audit):
    model.fail["e3db_run_for"] = ("app_not_responding", "busy")
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and out["factory_type"] == "XmlDocumentVisualFactory"
    assert "stopped early" in out["problems"][0] and out["model_time"]["advanced"] is False


def test_load_type_run_stall_is_a_problem(model, cfg, audit):
    model.replies["e3db_run_for"] = lambda a, p: {**p, "status": "stalled", "t1": p["t0"] + 0.1}
    out = run(model, cfg, audit, "load_type", creator="Source1", template="Crate")
    assert out["status"] == "unverified" and any("did not reach" in p for p in out["problems"])


def test_bridge_load_size_is_resolved_and_checked_before_anything_is_written():
    body = _method_body("E3dbSetLoadFactory")
    for name in ("double? length", "double? width", "double? height", "string conveyor"):
        assert name in body
    # resolved (given, TypeDescriptor, bounds), conveyor checked, then written to the snapshot, then IsLoad and the factory
    assert body.index("ResolveLoadSize(") < body.index("ReadSizeProp(cv, \"Width\")") < body.index("WriteLoadSize(") \
        < body.index("Props.IsLoad = true") < body.index(".Factory = new VisualFactoryFromVisual(s)")
    assert "load_size = new { length" in body and "source = sizeSource" in body
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = text[text.index("static double[] ResolveLoadSize("):text.index("static double[] WriteLoadSize(")]
    assert 'source = given.Any(g => g.HasValue) ? "given" : "template"' in resolve and "unreadable" in resolve
    assert resolve.index("ReadVisualSize(template)") < resolve.index("unreadable")
    size = text[text.index("static double[] ReadVisualSize("):text.index("static double[] ResolveLoadSize(")]
    assert 'ReadSizeProp(v, "Length")' in size and size.index("ReadSizeProp(v, \"Height\")") < size.index("BoundsSize(v)")
    assert "TypeDescriptor.GetProperties(v).Find(name, true)" in text[text.index("static double? ReadSizeProp("):]
    assert "GetProperty(name)" in text[text.index("static double[] BoundsSize("):text.index("static double[] ReadVisualSize(")]
    write = text[text.index("static double[] WriteLoadSize("):text.index("[McpServerTool", text.index("static double[] WriteLoadSize("))]
    assert write.index("SetValue(") < write.index("ReadSizeProp(snapshot") and "ToolError(InvalidValue" in write


def _cs() -> str:
    return BRIDGE_SRC.read_text(encoding="utf-8")


def _cs_between(start: str, end: str) -> str:
    text = _cs()
    i = text.index(start)
    return text[i:text.index(end, i)]


def test_box_load_size_maps_width_depth_height():
    read = _cs_between("static double[] ReadVisualSize(", "static double[] ResolveLoadSize(")
    box = read[read.index('case "BoxVisual"'):read.index('case "CylinderVisual"')]
    assert 'ReadSizeProp(v, "Width")' in box and 'ReadSizeProp(v, "Depth")' in box and 'ReadSizeProp(v, "Height")' in box
    assert "new[] { w.Value, d.Value, h.Value }" in box  # length=Width, width=Depth, height=Height
    write = _cs_between("static (string Prop, double Value)[] LoadSizeMap(", "static bool IsNumericType(")
    assert '("Width", size[0]), ("Depth", size[1]), ("Height", size[2])' in write


def test_cylinder_load_size_radius_length():
    read = _cs_between("static double[] ReadVisualSize(", "static double[] ResolveLoadSize(")
    cyl = read[read.index('case "CylinderVisual"'):read.index('case "SphereVisual"')]
    assert "new[] { 2 * r.Value, 2 * r.Value, len.Value }" in cyl
    write = _cs_between("static (string Prop, double Value)[] LoadSizeMap(", "static bool IsNumericType(")
    assert '("Radius", size[0] / 2), ("Length", size[2])' in write


def test_cylinder_load_not_round_refused():
    write = _cs_between("static (string Prop, double Value)[] LoadSizeMap(", "static bool IsNumericType(")
    cyl = write[write.index('case "CylinderVisual"'):write.index('case "SphereVisual"')]
    assert "Math.Abs(size[0] - size[1]) > 1e-4" in cyl and "ToolError(InvalidValue" in cyl and "a cylinder load is round" in cyl
    # the refusal happens in the map, before WriteLoadSize sets any property
    body = _cs_between("static double[] WriteLoadSize(", "[McpServerTool")
    assert body.index("LoadSizeMap(") < body.index("SetValue(")


def test_sphere_load_size_radius():
    read = _cs_between("static double[] ReadVisualSize(", "static double[] ResolveLoadSize(")
    sph = read[read.index('case "SphereVisual"'):read.index("default:")]
    assert "new[] { 2 * r.Value, 2 * r.Value, 2 * r.Value }" in sph
    write = _cs_between("static (string Prop, double Value)[] LoadSizeMap(", "static bool IsNumericType(")
    sw = write[write.index('case "SphereVisual"'):]
    assert "Math.Abs(size[0] - size[1]) > 1e-4" in sw and "Math.Abs(size[0] - size[2]) > 1e-4" in sw
    assert 'ToolError(InvalidValue' in sw and '("Radius", size[0] / 2)' in sw


def test_unknown_visual_size_refused_names_props():
    write = _cs_between("static (string Prop, double Value)[] LoadSizeMap(", "static bool IsNumericType(")
    tail = write[write.index("var pds = TypeDescriptor"):]
    assert "ToolError(InvalidValue" in tail and "v.GetType().Name" in tail and "numeric properties" in tail
    assert "IsNumericType(p.PropertyType)" in tail
    # reads of an unmapped type use the world bounds
    read = _cs_between("static double[] ReadVisualSize(", "static double[] ResolveLoadSize(")
    assert "BoundsSize(v)" in read[read.index("default:"):]


def test_one_size_map_serves_read_write_and_loads():
    text = _cs()
    assert "LoadSizeMap(snapshot, size)" in _cs_between("static double[] WriteLoadSize(", "[McpServerTool")
    assert "ReadVisualSize(v)" in _cs_between("public McpResult<string> E3dbLoads(", "[McpServerTool")
    assert "ReadVisualSize(snapshot)" in _cs_between("static double[] WriteLoadSize(", "[McpServerTool")
    assert text.count("static (string Prop, double Value)[] LoadSizeMap(") == 1


def test_bridge_loads_is_read_only_and_lists_loads():
    body = _method_body("E3dbLoads")
    assert "AllowSceneRead" in body and "AllowSceneModification" not in body
    assert "VisualIsLoad(v)" in body and "name = v.Name" in body and "location = Vec(v.WorldLocation)" in body and "size = " in body
    assert "SetValue" not in body and ".Factory" not in body
