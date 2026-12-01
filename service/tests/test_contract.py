"""Contract and drift tests: tool surface, docstrings, version."""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import service  # noqa: E402
from fake_upstream import FakeUpstream  # noqa: E402
from service import guard, mcp_app  # noqa: E402
from service.config import Config  # noqa: E402

EXPECTED_TOOLS = ["e3d_bridge", "e3d_build", "e3d_document", "e3d_find", "e3d_get", "e3d_health", "e3d_observe", "e3d_pid", "e3d_record", "e3d_replay", "e3d_run", "e3d_scene", "e3d_set", "e3d_status", "e3d_tags"]
PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _tools():
    app = mcp_app.build_app(Config(), FakeUpstream())
    return asyncio.run(app.list_tools())


def test_registered_tools_match_expected_in_order() -> None:
    """Registered tool names equal EXPECTED_TOOLS in the same order."""
    assert [t.name for t in _tools()] == EXPECTED_TOOLS


def test_registration_order_is_sorted() -> None:
    """Tools are registered in sorted order."""
    names = [t.name for t in _tools()]
    assert names == sorted(names)


def test_tool_docstrings_have_usage_guidance() -> None:
    """Every tool docstring says when to use and when not to use it."""
    for t in _tools():
        desc = t.description or ""
        assert "Use this when" in desc, t.name
        assert "Do NOT use this when" in desc, t.name


def test_version_matches_pyproject() -> None:
    """service.__version__ equals the pyproject.toml version."""
    m = re.search(r'^version\s*=\s*"([^"]+)"', PYPROJECT.read_text(), re.M)
    assert m, "version not found in pyproject.toml"
    assert service.__version__ == m.group(1)


def test_e3d_tags_is_one_tool_with_every_action_and_no_real_target_argument() -> None:
    """e3d_tags documents all twelve actions and the bind access rule; the real-target flag is not an argument."""
    tool = next(t for t in _tools() if t.name == "e3d_tags")
    desc = tool.description or ""
    for action in ("servers", "add", "configure", "connect", "disconnect", "list", "load", "unload",
                   "bind", "unbind", "read", "force"):
        assert action in desc, action
    assert "target_not_emulator" in desc
    for word in ("add(server, address?)", "read_from_plc", "write_to_plc", "custom property"):
        assert word in desc, word
    props = set(tool.inputSchema["properties"])
    assert "action" in props and "access" in props and not any("real" in p.lower() for p in props)
    assert props == set(guard.MUTATION_ARGS["e3d_tags"])


def test_e3d_observe_is_one_tool_with_every_action() -> None:
    """e3d_observe documents screenshot|view|log, the thumbnail-not-full-image rule, and the log cap."""
    tool = next(t for t in _tools() if t.name == "e3d_observe")
    desc = tool.description or ""
    for word in ("screenshot", "view", "log", "320-px", "truncated", "never returned"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert "action" in props and props["width"]["default"] == 1280 and props["height"]["default"] == 720
    assert props["lines"]["default"] == 100


def test_e3d_observe_documents_series_and_view_save_and_their_arguments() -> None:
    """e3d_observe lists series and view_save, the stop/restore/sheet rules, and takes the new arguments."""
    tool = next(t for t in _tools() if t.name == "e3d_observe")
    desc = tool.description or ""
    for word in ("series(views | view_set, series, width, height, max_mb?)", "view_save(view_set, name)", "private_mb",
                 'stopped="memory"', "put back", "contact sheet", "only", "sheet.png", "three to a row", "E3D_DATA_DIR",
                 "never moves the", "invalid_value", "<NN>-<view name>.png"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert {"views", "view_set", "series", "max_mb", "name"} <= set(props)
    assert props["width"]["default"] == 1280 and props["height"]["default"] == 720
    assert "Use this when" in desc and "Do NOT use this when" in desc


def test_observe_actions_are_exactly_the_documented_ones() -> None:
    """The dispatcher's action list matches the tool description."""
    from service import observe
    assert observe.ACTIONS == ("screenshot", "view", "log", "series", "view_save")
    desc = next(t for t in _tools() if t.name == "e3d_observe").description or ""
    assert all(a in desc for a in observe.ACTIONS)


def test_config_has_data_dir_from_env() -> None:
    """Config.data_dir is read from E3D_DATA_DIR."""
    assert Config.from_env({"E3D_DATA_DIR": "/x/data"}, "linux").data_dir == Path("/x/data")


def test_e3d_build_is_one_tool_with_every_action_and_the_safety_rules() -> None:
    """e3d_build documents check|push|census|remove, the schema, the 1 mm verdict, replace and the guard registration."""
    tool = next(t for t in _tools() if t.name == "e3d_build")
    desc = tool.description or ""
    for word in ("check", "push", "census", "remove", "parts_file", "E3D_DATA_DIR", "E3D_BuildKit_", "_e3d_Basics",
                 "batches of sixty", "1 mm", "unverified", "orphans", "foreign", "replace=True", "invalid_value",
                 "<group>__<name>", "origin + at", "physics is off"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert set(props) == {"action", "parts", "parts_file", "group", "replace"}
    assert props["replace"]["default"] is False
    assert set(props) == set(guard.MUTATION_ARGS["e3d_build"])
    assert "Use this when" in desc and "Do NOT use this when" in desc


def test_e3d_build_documents_the_lamp_kind_and_how_to_bind_it() -> None:
    """PRD 0016: the e3d_build description names the lamp kind, its fields, the wire call and the bind step."""
    desc = next(t for t in _tools() if t.name == "e3d_build").description or ""
    for word in ("lamp", "color", "dark", "<group>__<name>_lit", "e3db_lamp_wire", "lamps", "<group>__<name>.Lit",
                 "e3d_tags", "bind", "read_from_plc", "partial"):
        assert word in desc, word


def test_e3d_replay_is_one_tool_with_check_run_and_the_safety_rules() -> None:
    """e3d_replay documents check|run, the mapping kinds, the 1/32 s rule, the stop rules, the result and the guard registration."""
    tool = next(t for t in _tools() if t.name == "e3d_replay")
    desc = tool.description or ""
    for word in ("check", "run", "E3D_DATA_DIR", "mapping_file", "time_column", "step_s", "value", "delta", "rising", "lookup",
                 "when_true", "unmatched", "e3db_get_props", "e3db_reset_safe", "e3db_set_many", "e3db_run_for", "e3db_view_shot",
                 "frames_per_row", "1/32 s", "invalid_value", "max_rows", "timeout_s", "next_row", "start_row", "unverified",
                 "start_state", "synthetic", "replay/runs/", "JSONL", "never returned inline", "memory"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert set(props) == {"action", "csv", "mapping", "mapping_file", "start_row", "max_rows", "reset", "warmup_s",
                          "frames_per_row", "series", "view", "width", "height", "timeout_s"}
    assert set(tool.inputSchema["required"]) == {"action", "csv"}
    assert props["start_row"]["default"] == 0 and props["reset"]["default"] is False and props["frames_per_row"]["default"] == 0
    assert set(props) == set(guard.MUTATION_ARGS["e3d_replay"])
    assert "Use this when" in desc and "Do NOT use this when" in desc


def test_e3d_record_is_one_tool_with_every_action_and_the_safety_rules() -> None:
    """e3d_record documents start|stop|status|path, the name and no-overwrite rules, the 1/32 s and 600 frame limits, unverified and the guard registration."""
    from service import film
    tool = next(t for t in _tools() if t.name == "e3d_record")
    desc = tool.description or ""
    for action in film.RECORD_ACTIONS:
        assert action in desc, action
    for interpolation in film.INTERPOLATIONS:
        assert interpolation in desc, interpolation
    for word in ("raw3d", "recordings", "bare name", "never overwritten", "invalid_value", "unverified", "is_zip", "entries",
                 "1/32 s", "600", "e3db_run_for", "e3db_view_shot", "contact sheet", "camera is put back", "read-only",
                 "RUNS the model", "e3d_observe"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    for word in ("capability_missing", "confirm=true", "already_installed", "Documents\\e3d-mcp\\recordings", "prim_count", "pxr",
                 "usd_bytes", "textures", "timeout_s=300"):
        assert word in desc, word
    assert set(props) == {"action", "name", "keyframes", "fps", "series", "width", "height", "interpolation",
                          "confirm", "raw", "usd", "timeout_s", "duration_s"}
    assert set(tool.inputSchema["required"]) == {"action"}
    assert set(props) == set(guard.MUTATION_ARGS["e3d_record"])
    assert "Use this when" in desc and "Do NOT use this when" in desc


def test_e3d_observe_stays_read_only_and_has_no_record_actions() -> None:
    """Recording and the camera path advance the model or write files, so e3d_observe neither takes nor lists them."""
    tool = next(t for t in _tools() if t.name == "e3d_observe")
    assert not {"keyframes", "fps", "interpolation"} & set(tool.inputSchema["properties"])
    from service import observe
    assert not {"start", "stop", "status", "path"} & set(observe.ACTIONS)


def test_e3d_scene_is_one_tool_with_every_action_and_the_safety_rules() -> None:
    """e3d_scene documents load_type|scene|texture|get, the colour forms, the textures folder, the read-back verdict and the guard registration."""
    from service import scene
    tool = next(t for t in _tools() if t.name == "e3d_scene")
    desc = tool.description or ""
    for action in scene.SCENE_ACTIONS:
        assert action in desc, action
    for word in ("#RRGGBB", "E3D_DATA_DIR", "textures", "invalid_value", "added=false", "unverified", "problems",
                 "read-back", "writes nothing", "no items", "show_floor"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert set(props) == {"action", "creator", "template", "top_color", "bottom_color", "show_floor", "visual", "image",
                          "length", "width", "height", "conveyor", "verify_s"}
    assert set(tool.inputSchema["required"]) == {"action"}
    assert set(props) == set(guard.MUTATION_ARGS["e3d_scene"])
    assert "Use this when" in desc and "Do NOT use this when" in desc


def test_e3d_document_is_one_tool_with_every_action_and_the_safety_rules() -> None:
    """e3d_document documents save_copy|open|open_copy|new, the protected name, overwrite, the gate and the re-ensure."""
    tool = next(t for t in _tools() if t.name == "e3d_document")
    desc = tool.description or ""
    for word in ("save_copy", "open", "open_copy", "new", "mcp-base", "overwrite=True", "unsaved_ai_changes", "e3d_bridge ensure"):
        assert word in desc, word
    props = tool.inputSchema["properties"]
    assert set(props) == {"action", "name", "path", "overwrite", "template"}
    assert props["overwrite"]["default"] is False


def test_e3d_bridge_is_one_tool_with_status_ensure_and_the_compile_rule() -> None:
    """e3d_bridge documents status|ensure, the compile-error refusal, no restart, and the manual restart hint."""
    tool = next(t for t in _tools() if t.name == "e3d_bridge")
    desc = tool.description or ""
    for word in ("status", "ensure", "bridge_compile_failed", "first 10 errors", "NOT restarted", "Web Configuration", "30 s"):
        assert word in desc, word
    assert set(tool.inputSchema["properties"]) == {"action", "run_document_tests"}
    assert tool.inputSchema["properties"]["run_document_tests"]["default"] is False
    for word in ("run_document_tests", "every scripted test", "E3dBridgeRestart", "blocking_projects"):
        assert word in desc, word
    assert "run_document_tests" in guard.MUTATION_ARGS["e3d_bridge"]


def test_pyproject_ships_bridge_package_data() -> None:
    """pyproject.toml lists the E3dBridge and E3dBridgeRestart .cs and .csproj files as package data."""
    text = PYPROJECT.read_text()
    assert '"bridge"' in text
    for name in ("E3dBridge.cs", "E3dBridge.csproj", "E3dBridgeRestart.cs", "E3dBridgeRestart.csproj"):
        assert f'"{name}"' in text, name


def test_bridge_tool_set_lists_the_prd_0016_tools() -> None:
    """PRD 0016, 0019, 0020: the service pins the bridge tools and bridge 0.14.0 as the minimum."""
    from service import bridge

    assert bridge.BRIDGE_MIN_VERSION == "0.14.0"
    for name in ("e3db_binding_access", "e3db_lamp_wire", "e3db_get_many", "e3db_tp", "e3db_save"):
        assert name in bridge.REQUIRED_FEATURES, name


def test_e3d_pid_documents_every_action() -> None:
    """PRD 0018, 0019, 0020: e3d_pid documents every action, its inputs, which actions write, the run-look-adjust order and the sample_s rule."""
    tool = next(t for t in _tools() if t.name == "e3d_pid")
    desc = tool.description or ""
    for word in ("check", "plan", "push", "verify", "tagmap", "solve", "tune", "apply", "bind", "loopcheck", "record", "rules",
                 "unmatched", "parts_source", "graph_file", "plc_tags_file", "tagmap_file", "E3D_DATA_DIR", "20 MB",
                 "placeholder", "e3d_build", "flow order", "action=\"bind\"", "invalid_value", "replace",
                 "params", "params_file", "design", "loops", "writes", "property_map", "dry_run", "server", "address", "spec",
                 "trend_file", "trend_csv", "timeout_s", "params_out", "unmapped_fields", "Run, look, adjust",
                 "binary fraction", "1/32", "Writes to the model or runs it", "Read-only",
                 "start", "process", "tanks_and_pipes", "reset: false"):
        assert word in desc, word
    assert "not done by this tool yet" not in desc
    assert desc.index("solve, tune, push, apply, bind, loopcheck, record, rules") > 0
    assert "Use this when" in desc and "Do NOT use this when" in desc
    props = tool.inputSchema["properties"]
    assert props["parts_source"]["default"] == "primitive" and props["replace"]["default"] is False
    assert props["dry_run"]["default"] is False
    assert set(props) == set(guard.MUTATION_ARGS["e3d_pid"])
