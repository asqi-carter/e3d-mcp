"""Bridge version parity and source drift guard (bridge/E3dBridge.cs vs service/bridge.py)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_ok  # noqa: E402
from service import bridge  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"


def snake_case(name: str) -> str:
    """Mirror the SDK naming rule: ``E3dbStatus`` -> ``e3db_status``."""
    out: List[str] = []
    for i, c in enumerate(name):
        if c.isupper():
            if i > 0 and not name[i - 1].isupper() and name[i - 1] != "_":
                out.append("_")
            out.append(c.lower())
        else:
            out.append(c)
    return "".join(out)


def parse_bridge_source(text: str) -> Dict[str, Any]:
    """Return ``{version, tools}`` parsed from the C# source."""
    version = re.search(r'const\s+string\s+BridgeVersion\s*=\s*"([^"]+)"', text)
    assert version, "BridgeVersion const not found in E3dBridge.cs"
    tools = set()
    # Description strings contain brackets, so don't parse the attribute: take the first
    # method declaration line (starting with ``public``) after each [McpServerTool.
    for m in re.finditer(
        r"\[McpServerTool\b.*?^[ \t]*public\s+(?:static\s+)?[\w<>\[\],.? ]+?\s+(\w+)\s*\(",
        text,
        re.S | re.M,
    ):
        tools.add(snake_case(m.group(1)))
    assert len(tools) == len(re.findall(r"\[McpServerTool\b", text)), "tool count mismatch"
    return {"version": version.group(1), "tools": tools}


@pytest.fixture(scope="module")
def source() -> Dict[str, Any]:
    return parse_bridge_source(BRIDGE_SRC.read_text(encoding="utf-8"))


def test_snake_case_matches_sdk_rule():
    assert snake_case("E3dbStatus") == "e3db_status"
    assert snake_case("E3dbRunFor") == "e3db_run_for"
    assert snake_case("E3dbHealth") == "e3db_health"


def test_bridge_version_matches_min_version(source):
    assert source["version"] == bridge.BRIDGE_MIN_VERSION


def test_bridge_declares_tp_and_save_and_version_0_14_0(source):
    """PRD 0020: bridge 0.14.0 on both sides, and the Tanks and Pipes and plain save tools are in the source and required."""
    assert source["version"] == "0.14.0" and bridge.BRIDGE_MIN_VERSION == "0.14.0"
    for name in ("e3db_get_many", "e3db_tp", "e3db_save"):
        assert name in source["tools"] and name in bridge.REQUIRED_FEATURES, name
    assert "PidProcess" in bridge.BRIDGE_PROJECTS


def _tp_source() -> str:
    """Source of the e3db_tp tool and its helpers: from the TP section marker to the e3db_save tool."""
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    return _body(text, "// ---- tanks and pipes (PRD 0020) ----", "// ---- end tanks and pipes ----")


def test_bridge_tp_connect_has_no_direct_argument():
    """PRD 0020: connect always passes true to CreateConnection; no argument of e3db_tp can change that."""
    body = _tp_source()
    sig = body[body.index("public McpResult<string> E3dbTp("):]
    sig = sig[:sig.index("=>")]
    assert "direct" not in sig.lower()
    calls = re.findall(r"CreateConnection[^\n]*", re.sub(r"//[^\n]*", "", body))
    assert any("new object[] { true," in c for c in calls), calls
    assert body.count("new object[] { true,") == 1


def test_bridge_tp_restores_enabled_in_finally():
    """PRD 0020: connect restores every Connector.Enabled it changed, in a finally block after the CreateConnection call."""
    body = _tp_source()
    assert "finally" in body
    fin = body[body.index("finally"):]
    assert "Enabled" in fin
    assert body.index("CreateConnection") < body.index("finally")


def test_bridge_has_no_dynamic_in_tp():
    """PRD 0020: Tanks and Pipes types are reached by reflection only: no dynamic and no compile-time TanksAndPipes reference."""
    body = _tp_source()
    assert not re.search(r"\bdynamic\b", re.sub(r"//[^\n]*", "", body))
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert not re.search(r"^\s*using\s+Demo3D\.Components\.TanksAndPipes", text, re.M)


def test_binding_access_and_lamp_wire_are_in_the_bridge_and_required(source):
    """PRD 0016: the two new tools exist in the bridge source and the service requires them."""
    for name in ("e3db_binding_access", "e3db_lamp_wire"):
        assert name in source["tools"] and name in bridge.REQUIRED_FEATURES, name


def _body(text: str, start: str, end: str) -> str:
    """Source between the first ``start`` marker and the next ``end`` marker after it."""
    i = text.index(start)
    return text[i:text.index(end, i + len(start))]


def test_configure_server_writes_the_echo_address_before_the_mode_lookup():
    """PRD 0016: a new server has no Echo properties until the address is parsed, so write first, re-read, then look up."""
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _body(text, "public McpResult<string> E3dbConfigureServer(", "static (object owner, PropertyDescriptor prop) FindEchoOperatingMode(")
    assert body.index("inner.SetValue(a, address)") < body.index("FindEchoOperatingMode(")
    assert "s.Configuration" in body[body.index("inner.SetValue(a, address)"):body.index("FindEchoOperatingMode(")]
    # a refusal after the write restores the previous address, confirms it and says so, with invalid_value
    assert "previous" in body and "Restore()" in body and "rinner.SetValue(ra, previous)" in body
    assert body.index("rinner.SetValue(ra, previous)") < body.index("FindEchoOperatingMode(")  # the local function is declared first
    assert "address was restored" in body and "InvalidValue" in body
    # the mode lookup, the set and the read-back all follow the write
    assert body.index("inner.SetValue(a, address)") < body.index("modeProp.SetValue(modeOwner, modeValue)") < body.index("modeProp.GetValue(modeOwner)")
    # the shape errors stay app_not_responding and still come before the first write
    for shape in ("has no Configuration object", "has no Address property", "null Address object"):
        assert shape in body and body.index(shape) < body.index("inner.SetValue(a, address)"), shape
    assert body.count("AppNotResponding") >= 3


def test_server_name_prefers_iserver_server_name():
    """PRD 0016: IServer.ServerName is the name the user gave; the obfuscated Configuration.Name is only the fallback."""
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _body(text, "static string ServerName(IServer s) {", "static Visual FindV(")
    assert "s?.ServerName" in body and "IsNullOrEmpty" in body
    assert body.index("s?.ServerName") < body.index('GetProperty("Name")')


def test_binding_access_checks_access_and_state_before_writing():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _body(text, "public McpResult<string> E3dbBindingAccess(", "[McpServerTool")
    assert "AllowConnectionsWrite" in body
    for arg in ("string serverName", "string tagName", "string visual", "string property", "string access"):
        assert arg in body, arg
    assert "ReadFromPLC" in body and "WriteToPLC" in body and "AccessRights" in body
    assert "FindAllBindings(" in body and "HasCustomProperty(" in body
    assert "Disconnected" in body and "UnknownArgument" in body and "InvalidValue" in body
    # access and state are refused before the first AccessRights write
    assert body.index("InvalidValue") < body.index(".AccessRights =") and body.index("Disconnected") < body.index(".AccessRights =")
    for key in ("server", "tag", "visual", "property", "access", "custom"):
        assert re.search(rf"\b{key} = ", body), key


def test_lamp_wire_adds_lit_hook_and_is_idempotent():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _body(text, "public McpResult<string> E3dbLampWire(", "// ---- tag servers ----")
    assert "AllowSceneModification" in body and "string visual" in body and "string lit" in body
    assert 'AddCustomProperty(LitProperty, typeof(bool), false' in body and 'LitProperty = "Lit"' in text
    assert "UpdatedScript" in text[text.index("static bool AttachLitHook("):text.index("public McpResult<string> E3dbLampWire(")]
    assert "UnknownArgument" in body
    assert "Visible" in body and "lit_visible" in body and "hook" in body and "property = " in body
    # unknown visuals are refused before anything is added
    assert body.index("UnknownArgument") < body.index("AddCustomProperty(LitProperty")
    assert "already" in body  # the idempotent second call says so


def test_reset_safe_scans_lift_actuators_before_and_after_the_reset():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _body(text, "public McpResult<string> E3dbResetSafe()", "[McpServerTool")
    assert body.index("ScanActuators(") < body.index("app.Reset()") < body.rindex("ScanActuators(")
    assert "actuators" in body and "time = " in body
    helper = text[text.index("static List<ActuatorRead> ScanActuators(IBuilder"):]
    helper = helper[: helper.index("[McpServerTool")]
    for token in ("IsActivated", "BladeState", "TargetBladeState", "InTransit", "Down", "Up"):
        assert token in helper, token
    for key in ("visual", "before", "after", "inconsistent_before", "inconsistent_after", "is_activated", "blade_state", "target_blade_state"):
        assert key in text, key


def test_scan_actuators_inconsistent_pairs_are_true_down_and_false_up():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    helper = text[text.index("static List<ActuatorRead> ScanActuators(IBuilder"):]
    helper = helper[: helper.index("[McpServerTool")]
    start = helper.index("r.Inconsistent =")
    condition = helper[start: helper.index(";", start)]
    assert 'activated && bs == "Down"' in condition
    assert '!activated && bs == "Up"' in condition
    # Compare whole || terms: "!activated && ..." contains "activated && ..." as a substring.
    terms = [t.strip().strip("()").strip() for t in condition.split("=", 1)[1].split("||")]
    terms = [t.removeprefix("known && ") for t in terms]
    assert 'activated && bs == "Up"' not in terms
    assert '!activated && bs == "Down"' not in terms
    assert 'activated && bs == "Down"' in terms
    assert '!activated && bs == "Up"' in terms


def test_status_document_carries_needs_save():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    status = text[text.index("public McpResult<string> E3dbStatus()"):]
    status = status[: status.index("// ---- run control ----")]
    assert "needs_save = needsSave" in status and "d.NeedsSave" in status


def test_status_carries_top_level_process_started_utc():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    status = text[text.index("public McpResult<string> E3dbStatus()"):]
    status = status[: status.index("// ---- run control ----")]
    assert "process_started_utc = processStarted" in status and "Process.GetCurrentProcess().StartTime" in status
    assert 'ToString("o"' in status and "processStarted = null" in status
    assert "process_started_utc" in text[text.index("[McpServerTool, Description(\"One-call state"):text.index("public McpResult<string> E3dbStatus()")]


def test_view_restore_is_in_the_bridge_and_required(source):
    assert "e3db_view_restore" in source["tools"] and "e3db_view_restore" in bridge.REQUIRED_FEATURES


def test_scene_setters_are_in_the_bridge_and_required(source):
    for name in ("e3db_set_load_factory", "e3db_scene", "e3db_apply_texture"):
        assert name in source["tools"] and name in bridge.REQUIRED_FEATURES, name


def test_loads_is_in_the_bridge_required_and_read_only(source):
    assert "e3db_loads" in source["tools"] and "e3db_loads" in bridge.REQUIRED_FEATURES
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = text[text.index("public McpResult<string> E3dbLoads("):text.index("public McpResult<string> E3dbScene(")]
    assert "AllowSceneRead" in body and "AllowSceneModification" not in body and "VisualIsLoad(v)" in body
    assert "PhysicsObject.IsLoad(v)" in text[text.index("static bool VisualIsLoad("):text.index("static string FactoryName(")]


def test_set_load_factory_takes_size_and_conveyor():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    sig = text[text.index("public McpResult<string> E3dbSetLoadFactory("):text.index("RunCaught(McpPermission.AllowSceneModification", text.index("public McpResult<string> E3dbSetLoadFactory("))]
    for arg in ("double? length = null", "double? width = null", "double? height = null", "string conveyor = null"):
        assert arg in sig, arg
    assert "e3db_set_load_factory" in bridge.REQUIRED_FEATURES


def test_record_methods_are_in_the_bridge_and_required(source):
    for name in ("e3db_record_start", "e3db_record_stop", "e3db_record_status"):
        assert name in source["tools"] and name in bridge.REQUIRED_FEATURES, name


def test_e3db_screenshot_is_gone_and_nothing_renders_through_generate_thumbnail(source):
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "e3db_screenshot" not in source["tools"] and "e3db_screenshot" not in bridge.REQUIRED_FEATURES
    assert "E3dbScreenshot" not in text and "GenerateThumbnail" not in text
    assert "e3db_view_shot" in source["tools"] and "e3db_view_shot" in bridge.REQUIRED_FEATURES


def test_view_shot_reports_private_mb_and_collects_every_tenth_call():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = text[text.index("public Task<McpResult<string>> E3dbViewShot"):text.index("public Task<McpResult<string>> E3dbViewRestore")]
    assert "TryGetSnapshot" in text and "SnapshotColorData" not in body
    assert "Process.GetCurrentProcess()" in body and "proc.Refresh()" in body and "PrivateMemorySize64" in body
    assert "% 10 == 0" in body and body.index("GC.Collect();") < body.index("GC.WaitForPendingFinalizers();") \
        < body.rindex("GC.Collect();") < body.index("PrivateMemorySize64")
    assert "private_mb = " in body


def test_view_shot_and_view_replies_carry_view_restore_and_redraw():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    shot = text[text.index("public Task<McpResult<string>> E3dbViewShot"):text.index("public Task<McpResult<string>> E3dbViewRestore")]
    assert "view_restore = viewRestore" in shot and 'renderer = "view-snapshot"' in shot
    view = text[text.index("public McpResult<string> E3dbView("):text.index("// ---- scene setters")]
    assert "RequestRedraw(app)" in view and "RunToTime" not in view and "StopRunning" not in view


def test_view_restore_reports_toggle_ms_and_only_the_fallback_sleeps_800():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert '[JsonPropertyName("toggle_ms")]' in text and "reply.ToggleMs" in text
    toggle = text[text.index("static async Task<long> ToggleMainWindow"):text.index("/// <summary>Let the UI process the resize")]
    # the two fixed 800 ms waits are the whole toggle; there is no polling
    assert toggle.count("Thread.Sleep(800)") == 2 and "PollResolution" not in text
    restore = text[text.index("static async Task<ViewRestoreReply> RestoreView("):text.index("static string SizeText")]
    assert "if (!first) {" in restore and "ToggleMainWindow(app, v)" in restore
    assert "toggle_ms" in text[text.index("public Task<McpResult<string>> E3dbViewShot"):text.index("public McpResult<string> E3dbView(")]


def test_group_census_is_in_the_bridge_and_required_and_is_read_only(source):
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "e3db_group_census" in source["tools"] and "e3db_group_census" in bridge.REQUIRED_FEATURES
    body = text[text.index("public McpResult<string> E3dbGroupCensus"):text.index("// ---- observation ----")]
    assert "AllowSceneRead" in body and "AllowSceneModification" not in body
    for field in ("exists", "children", "foreign", "orphans"):
        assert field in body, field
    assert "StartsWith(prefix" in body and "x.Parent" in body


def test_set_many_is_in_the_bridge_required_and_resolves_before_it_writes(source):
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "e3db_set_many" in source["tools"] and "e3db_set_many" in bridge.REQUIRED_FEATURES
    assert '[JsonPropertyName("visual")]' in text and '[JsonPropertyName("properties")]' in text
    body = text[text.index("public McpResult<string> E3dbSetMany"):text.index("public McpResult<string> E3dbSaveCopy")]
    assert "AllowSceneModification" in body and "bool dryRun = false" in body
    # every visual and property is resolved (and converted) in the plan loop, before the first SetValue
    assert body.index("ReadonlyProperty") < body.index("p.Set(") and body.index("ResolveProp(") < body.index("p.Set(")
    assert body.index("ConvertedFor(") < body.index("p.Set(") and "SameValue(after, want)" in body
    assert body.count("p.Set(") == 1 and "verified = ok" in body and "output.Add(new { visual = vname, results })" in body


def test_set_props_and_set_many_share_one_converter_and_one_comparison():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    props = text[text.index("public McpResult<string> E3dbSetProps"):text.index("public sealed class SetManyWrite")]
    many = text[text.index("public McpResult<string> E3dbSetMany"):text.index("public McpResult<string> E3dbSaveCopy")]
    for body in (props, many):
        assert "ConvertedFor(" in body and "SameValue(after, want)" in body and "ResolveProp(" in body
        assert "ConvertFromInvariantString" not in body and "Fmt(after) == Fmt(want)" not in body
    # one definition of each helper; Vector3 goes through ParseVec; Color compares ToArgb; Vector3 within 1e-4
    assert text.count("static object Converted(PropertyDescriptor pd, string text)") == 1
    assert text.count("static bool SameValue(object after, object want)") == 1
    conv = text[text.index("static object ConvertText("):text.index("static object ConvertText(") + 400]
    assert "typeof(Vector3)" in conv and "ParseVec(text" in conv
    same = text[text.index("static bool SameValue("):text.index("static string Vec(")]
    assert "ToArgb()" in same and "1e-4" in same


def test_custom_property_falls_back_to_a_dynamic_member_before_unknown_property():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = text[text.index("static PropRef ResolveProp("):text.index("static object DynGet(")]
    assert resolve.index("pds.Find(") < resolve.index("DynGet(") < resolve.index("throw UnknownProp(")
    assert "Binder.GetMember" in text and "Binder.SetMember" in text
    get = text[text.index("public McpResult<string> E3dbGetProps"):text.index("public McpResult<string> E3dbSetProps")]
    assert '["custom"] = true' in get and "p.TypeOf(v).Name" in get
    # a write converts a custom member to the type of its current value
    assert "p.Get(v) == null" in text and "TypeDescriptor.GetConverter(type)" in text


def test_is_load_uses_physics_object():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    body = text[text.index("static bool VisualIsLoad("):text.index("static string FactoryName(")]
    assert "PhysicsObject.IsLoad(v)" in body and "(v as PhysicsObject)?.Props?.IsLoad" in body
    assert body.index("PhysicsObject.IsLoad(v)") < body.index("(v as PhysicsObject)?.Props")
    assert "GetMethod(" not in body and "GetProperty(" not in body  # no reflection on Visual, which has no IsLoad member


def test_custom_property_store_lookup():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = text[text.index("static PropRef ResolveProp("):text.index("static object DynGet(")]
    # order: TypeDescriptor, the visual's custom property store, aspects, dynamic member, unknown_property
    order = ["pds.Find(", "v.HasCustomProperty(name)", "v.AllAspects", "DynGet(v, name)", "throw UnknownProp("]
    assert [resolve.index(x) for x in order] == sorted(resolve.index(x) for x in order)
    assert "TypeDescriptor.GetProperties(aspect)" in resolve and "Aspect = aspect.GetType().Name" in resolve
    ref = text[text.index("sealed class PropRef"):text.index("static void SetCustomValue(")]
    assert "GetCustomPropertyValue(Name)" in ref and "SetCustomValue(" in ref
    assert "SetCustomPropertyValue" in text[text.index("static void SetCustomValue("):text.index("static PropRef ResolveProp(")]
    assert 'Store = true, Custom = true' in resolve
    get = text[text.index("public McpResult<string> E3dbGetProps"):text.index("public McpResult<string> E3dbSetProps")]
    assert '["custom"] = true' in get and '["aspect"] = p.Aspect' in get


def test_required_features_exist_in_bridge_source(source):
    assert bridge.REQUIRED_FEATURES
    assert len(source["tools"]) >= len(bridge.REQUIRED_FEATURES)
    missing = [f for f in bridge.REQUIRED_FEATURES if f not in source["tools"]]
    assert not missing, f"REQUIRED_FEATURES not in E3dBridge.cs: {missing}"


# ---- bridge_status behaviour ----

def make(health: Optional[Dict[str, Any]] = None, tools: Optional[List[str]] = None):
    """Upstream whose tools/list is patched to ``tools`` and e3db_health answers ``health``."""
    overrides = {}
    if health is not None:
        overrides["e3db_health"] = bridge_ok(health)
    fake = FakeUpstream(overrides=overrides)
    up = Upstream("http://fake/mcp", client=fake.client())
    if tools is not None:
        up.list_tools = lambda *a, **k: [{"name": n} for n in tools]  # type: ignore[assignment]
    return fake, up


def good_health(**kw) -> Dict[str, Any]:
    h = {"bridge_version": bridge.BRIDGE_MIN_VERSION, "features": list(bridge.REQUIRED_FEATURES)}
    h.update(kw)
    return h


def test_bridge_status_ok():
    _, up = make(good_health(), tools=["e3db_health"])
    out = bridge.bridge_status(up)
    assert out["bridge_version"] == bridge.BRIDGE_MIN_VERSION


def test_bridge_status_ok_newer_version():
    _, up = make(good_health(bridge_version="0.14.0"), tools=["e3db_health"])
    assert bridge.bridge_status(up)["bridge_version"] == "0.14.0"


def test_bridge_missing_when_health_absent_from_tools_list():
    fake, up = make()  # recorded fixture tools/list has no e3db_health
    with pytest.raises(E3DError) as ei:
        bridge.bridge_status(up)
    assert ei.value.code == "bridge_missing"
    assert fake.tool_calls() == []


def test_bridge_outdated_when_version_lower():
    _, up = make(good_health(bridge_version="0.0.9"), tools=["e3db_health"])
    with pytest.raises(E3DError) as ei:
        bridge.bridge_status(up)
    assert ei.value.code == "bridge_outdated"


def test_bridge_outdated_when_required_feature_missing():
    feats = [f for f in bridge.REQUIRED_FEATURES if f != "e3db_run_for"]
    _, up = make(good_health(features=feats), tools=["e3db_health"])
    with pytest.raises(E3DError) as ei:
        bridge.bridge_status(up)
    assert ei.value.code == "bridge_outdated"
    assert "e3db_run_for" in ei.value.message


def test_bridge_outdated_when_health_reply_malformed():
    fake = FakeUpstream(overrides={"e3db_health": {"content": [{"type": "text", "text": "nope"}]}})
    up = Upstream("http://fake/mcp", client=fake.client())
    up.list_tools = lambda *a, **k: [{"name": "e3db_health"}]  # type: ignore[assignment]
    with pytest.raises(E3DError) as ei:
        bridge.bridge_status(up)
    assert ei.value.code == "bridge_outdated"


# ---- E3dBridgeRestart (second script project) ----

BRIDGE_DIR = BRIDGE_SRC.parent


def test_bridge_dir_files_match_the_shipped_sources():
    """Every file the service injects exists in bridge/, and the Linux gate's *.cs glob sees both sources."""
    for name in bridge.BRIDGE_SOURCE_FILES + bridge.RESTART_SOURCE_FILES:
        assert (BRIDGE_DIR / name).is_file(), name
    assert sorted(p.name for p in BRIDGE_DIR.glob("*.cs")) == ["E3dBridge.cs", "E3dBridgeRestart.cs", "PidProcess.cs"]
    assert {s["Name"] for s in bridge.load_restart_sources()} == set(bridge.RESTART_SOURCE_FILES)


def test_restart_project_has_one_emulate3d_test_and_no_mcp_tools():
    """The restart project is one fixture with one test; it adds no e3db_* tool (those are counted in E3dBridge.cs)."""
    text = (BRIDGE_DIR / "E3dBridgeRestart.cs").read_text(encoding="utf-8")
    assert len(re.findall(r"\[Emulate3DTest\b", text)) == 1
    assert len(re.findall(r":\s*Emulate3DTestFixture\b", text)) == 1
    assert "[McpServerTool" not in text
    assert f"{bridge.RESTART_MARKER}\" + nonce" in text and "bridge-restart.arm" in text


def test_restart_csproj_matches_the_bridge_csproj_conventions():
    """NUnit 3.14.0, the shared Demo3D.targets import and the same root namespace as E3dBridge.csproj."""
    main = (BRIDGE_DIR / "E3dBridge.csproj").read_text(encoding="utf-8")
    restart = (BRIDGE_DIR / "E3dBridgeRestart.csproj").read_text(encoding="utf-8")
    ns = re.search(r"<RootNamespace>([^<]+)</RootNamespace>", main).group(1)
    assert f"<RootNamespace>{ns}</RootNamespace>" in restart
    assert '<PackageReference Include="NUnit" Version="3.14.0" />' in restart
    assert '<Import Project="..\\Demo3D.targets" />' in restart and '<Import Project="..\\Demo3D.targets" />' in main
    assert "<AssemblyName>E3dBridgeRestart</AssemblyName>" in restart
