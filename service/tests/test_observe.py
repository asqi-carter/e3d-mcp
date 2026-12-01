"""e3d_observe (screenshot, view, log) against a fake upstream that models the bridge's e3db_view_shot/e3db_view/e3db_log_tail."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge, mcp_app, observe  # noqa: E402
from service.errors import E3DError  # noqa: E402,F811
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"


def make_png(width: int, height: int, color_type: int = 2, filt: int = 0) -> bytes:
    """Independent PNG writer: a horizontal gradient (red = x), with the given scanline filter type."""
    ch = {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            px = [x * 255 // max(width - 1, 1), y % 256, 77, 255]
            row += bytes((px + px)[:ch]) if ch != 4 else bytes(px)
        rows.append(bytes(row))
    raw = bytearray()
    prev = bytes(len(rows[0]))
    for row in rows:
        if filt == 0:
            raw += b"\x00" + row
        elif filt == 1:
            raw += b"\x01" + bytes((row[i] - (row[i - ch] if i >= ch else 0)) & 255 for i in range(len(row)))
        elif filt == 2:
            raw += b"\x02" + bytes((row[i] - prev[i]) & 255 for i in range(len(row)))
        elif filt == 3:
            raw += b"\x03" + bytes((row[i] - (((row[i - ch] if i >= ch else 0) + prev[i]) >> 1)) & 255 for i in range(len(row)))
        else:
            def paeth(i: int) -> int:
                a = row[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                return a if pa <= pb and pa <= pc else (b if pb <= pc else c)
            raw += b"\x04" + bytes((row[i] - paeth(i)) & 255 for i in range(len(row)))
        prev = row

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


def png_size(data: bytes) -> tuple:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", data[16:24])


class FakeObserve:
    """Models the three bridge tools; e3db_view_shot really writes a PNG at the savePath it is given (under tmp_path)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.fake = FakeUpstream()
        self.calls: List[str] = []
        self.args: List[Dict[str, Any]] = []
        self.camera = {"position": "(0,10,10)", "target": "(0,0,0)"}
        self.log_lines = [f"line {i} {'ERROR' if i % 10 == 0 else 'info'}" for i in range(1, 301)]
        self.fail: Dict[str, str] = {}
        self.png_color_type = 2
        self.write_file = True
        self.shots = 0
        #: private_mb reported by shot N (1-based); None omits the field.
        self.private_mb = lambda n: 1000.0 + 10 * n
        #: view_restore of shot N (1-based); None omits the field.
        self.view_restore = None
        #: redraw field of e3db_view; None omits it.
        self.view_redraw = None
        #: view_restore reply of e3db_view_restore for a given preSize string.
        self.restore_reply = lambda pre: {"ok": True, "size": pre, "pre_size": pre, "shot_size": None, "auto": True,
                                          "window_client": "1600x900", "toggles": 1, "attempts": 1, "error": None}

    def _ok(self, payload: Any) -> Dict[str, Any]:
        return bridge_ok(payload)

    def _fail(self, msg: str) -> Dict[str, Any]:
        code, _, rest = msg.partition(": ")
        return bridge_fail(code, rest)

    def handle(self, name: str, a: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(name)
        self.args.append(a)
        if name in self.fail:
            return self._fail(self.fail[name])
        if name == "e3db_view_shot":
            w, h = a.get("width", 1280), a.get("height", 720)
            rel = a.get("savePath") or "e3d-mcp\\shots\\auto.png"
            path = self.root / Path(*rel.replace("\\", "/").split("/"))
            if self.write_file:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(make_png(w, h, self.png_color_type))
            size = path.stat().st_size if self.write_file else 1234
            self.shots += 1
            reply = {"path": str(path), "width": w, "height": h, "bytes": size}
            mb = self.private_mb(self.shots) if self.private_mb else None
            if mb is not None:
                reply["private_mb"] = mb
            reply["renderer"] = "view-snapshot"
            vr = self.view_restore(self.shots) if self.view_restore else None
            if vr is not None:
                reply["view_restore"] = vr
            return self._ok(reply)
        if name == "e3db_view_restore":
            return self._ok({"view_restore": self.restore_reply(a.get("preSize"))})
        if name == "e3db_status":
            return self._ok({"time": 0.0, "camera": self.camera})
        if name == "e3db_view":
            if a.get("focus") == "Nope":
                return self._fail("unknown_argument: visual 'Nope' not found.")
            if a.get("focus"):
                self.camera = {"position": "(5,5,5)", "target": "(1,1,1)"}
            self.camera = dict(self.camera)
            if a.get("position"):
                self.camera["position"] = a["position"]
            if a.get("target"):
                self.camera["target"] = a["target"]
            reply = {"camera": self.camera}
            if self.view_redraw is not None:
                reply["redraw"] = self.view_redraw
            return self._ok(reply)
        if name == "e3db_log_tail":
            rows = self.log_lines
            if a.get("filter"):
                if a["filter"] == "(":
                    return self._fail("invalid_value: filter is not a valid regex: bad")
                rows = [r for r in rows if re.search(a["filter"], r)]
            n = max(1, min(a.get("lines", 100), 2000))
            tail = rows[-n:]
            return self._ok({"lines": tail, "count": len(tail), "truncated": len(rows) > len(tail)})
        return self.fake.overrides.get(name) or self._fail(f"Unknown tool: {name}")

    def upstream(self) -> Upstream:
        outer = self
        base = self.fake

        original = base.handler

        def handler(request):
            import httpx
            msg = json.loads(request.content)
            if msg.get("method") == "tools/call" and msg["params"]["name"].startswith("e3db_"):
                base.requests.append(msg)
                body = {"jsonrpc": "2.0", "id": msg["id"],
                        "result": outer.handle(msg["params"]["name"], msg["params"].get("arguments") or {})}
                return base._reply(request, body, "sse")
            return original(request)

        import httpx
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture
def env(tmp_path):
    f = FakeObserve(tmp_path)
    return f, f.upstream()


# ---- screenshot ----

def test_screenshot_passes_savepath_and_returns_path_plus_320px_thumbnail(env):
    f, up = env
    result, thumb = observe.run_observe(up, "screenshot")
    assert f.calls == ["e3db_view_shot"]
    save = f.args[0]["savePath"]
    assert re.fullmatch(r"e3d-mcp\\shots\\\d{8}-\d{6}-\d{3}\.png", save), save
    assert result["status"] == "ok" and result["path"].endswith(save.split("\\")[-1])
    assert thumb is not None and png_size(thumb) == (320, 180)
    assert result["thumbnail"] == {"width": 320, "height": 180, "bytes": len(thumb)}
    full = Path(result["path"]).read_bytes()
    assert png_size(full) == (1280, 720) and len(thumb) < len(full)


def test_screenshot_bridge_result_has_path_width_height_bytes_and_defaults(env):
    f, up = env
    result, _ = observe.run_observe(up, "screenshot")
    assert f.args[0]["width"] == 1280 and f.args[0]["height"] == 720
    assert "camera" not in f.args[0]
    assert {"path", "width", "height", "bytes"} <= set(result)
    assert (result["width"], result["height"]) == (1280, 720)
    assert result["bytes"] == Path(result["path"]).stat().st_size


def test_screenshot_custom_size_and_camera_forwarded(env):
    f, up = env
    result, thumb = observe.run_observe(up, "screenshot", width=640, height=480, camera="Top")
    assert f.args[0]["width"] == 640 and f.args[0]["height"] == 480 and f.args[0]["camera"] == "Top"
    assert png_size(thumb) == (320, 240)


def test_screenshot_small_image_is_not_upscaled():
    png = make_png(200, 100)
    out, w, h = observe.make_thumbnail(png)
    assert (w, h) == (200, 100) and png_size(out) == (200, 100)


@pytest.mark.parametrize("ctype", [0, 2, 4, 6])
@pytest.mark.parametrize("filt", [0, 1, 2, 3, 4])
def test_thumbnail_decodes_every_filter_and_colour_type(ctype, filt):
    out, w, h = observe.make_thumbnail(make_png(640, 40, ctype, filt))
    assert (w, h) == (320, 20) and png_size(out) == (320, 20)
    # round trip through the codec again proves the output is a valid PNG
    again, _, _ = observe.make_thumbnail(out, 160)
    assert png_size(again) == (160, 10)


def test_thumbnail_averages_pixels():
    out, _, _ = observe.make_thumbnail(make_png(4, 2, 0), 2)
    chunks = observe._chunks(out)
    raw = zlib.decompress(b"".join(b for k, b in chunks if k == b"IDAT"))
    rows = observe._unfilter(raw, 1, 2, 1)
    # grey gradient 0,85,170,255 -> averages of (0,85) and (170,255)
    assert list(rows[0]) == [(0 + 85) // 2, (170 + 255) // 2]


def test_thumbnail_rejects_unsupported_png():
    with pytest.raises(ValueError):
        observe.make_thumbnail(b"not a png")
    bad = bytearray(make_png(10, 10))
    bad[24] = 16  # bit depth
    with pytest.raises(ValueError):
        observe.make_thumbnail(bytes(bad))


def test_screenshot_unreadable_file_returns_path_with_warning(env):
    f, up = env
    f.write_file = False
    result, thumb = observe.run_observe(up, "screenshot")
    assert thumb is None and result["thumbnail"] is None
    assert result["path"] and "thumbnail unavailable" in result["warnings"][0]


def test_screenshot_corrupt_png_returns_warning_not_error(env):
    f, up = env
    f.png_color_type = 2
    orig = f.handle

    def handle(name, a):
        out = orig(name, a)
        if name == "e3db_view_shot":
            Path(json.loads(json.loads(out["content"][0]["text"])["result"])["path"]).write_bytes(b"garbage")
        return out

    f.handle = handle  # type: ignore[assignment]
    result, thumb = observe.run_observe(up, "screenshot")
    assert thumb is None and "thumbnail unavailable" in result["warnings"][0]


@pytest.mark.parametrize("kw", [{"width": 10}, {"height": 99999}, {"width": "wide"}, {"width": True}, {"camera": " "}])
def test_screenshot_invalid_arguments_make_no_upstream_call(env, kw):
    f, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "screenshot", **kw)
    assert ei.value.code == "invalid_value" and f.calls == []


def test_screenshot_bridge_refusal_is_typed(env):
    f, up = env
    f.fail["e3db_view_shot"] = "invalid_value: savePath must be inside C:\\x. Nothing was written."
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "screenshot")
    assert ei.value.code == "invalid_value"


def test_screenshot_old_bridge_is_bridge_outdated(env):
    f, up = env
    f.fail["e3db_view_shot"] = "Unknown tool: e3db_view_shot"
    up.list_tools = lambda *a, **k: [{"name": "e3db_health"}]  # a bridge is loaded, it just lacks the tool
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "screenshot")
    assert ei.value.code == "bridge_outdated"
    assert 'run e3d_bridge(action="ensure")' in ei.value.hint


def test_screenshot_reply_without_path_is_bridge_outdated(env):
    f, up = env
    f.handle = lambda n, a: f._ok({"nope": 1})  # type: ignore[assignment]
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "screenshot")
    assert ei.value.code == "bridge_outdated"


# ---- view ----

def test_view_focus_calls_e3db_view_and_returns_camera_after_move(env):
    f, up = env
    result, thumb = observe.run_observe(up, "view", focus="Line3")
    assert f.calls == ["e3db_view"] and f.args[0] == {"focus": "Line3"}
    assert result == {"status": "ok", "action": "view", "camera": {"position": "(5,5,5)", "target": "(1,1,1)"}}
    assert thumb is None


def test_view_keeps_redraw(env):
    f, up = env
    f.view_redraw = "requested"
    result, _ = observe.run_observe(up, "view", focus="Line3")
    assert result["redraw"] == "requested"
    f.view_redraw = "failed: no control"
    result, _ = observe.run_observe(up, "view", position="(1,2,3)", target="(0,0,0)")
    assert result["redraw"] == "failed: no control"
    f.view_redraw = None
    result, _ = observe.run_observe(up, "view", focus="Line3")
    assert "redraw" not in result


def test_view_position_and_target_accept_strings_or_triples(env):
    f, up = env
    r1, _ = observe.run_observe(up, "view", position="(1,2,3)", target="(0,0,0)")
    assert f.args[0] == {"position": "(1,2,3)", "target": "(0,0,0)"}
    assert r1["camera"] == {"position": "(1,2,3)", "target": "(0,0,0)"}
    observe.run_observe(up, "view", position=[1, 2.5, -3], target=[0, 0, 0])
    assert f.args[1] == {"position": "(1,2.5,-3)", "target": "(0,0,0)"}


@pytest.mark.parametrize("kw", [{}, {"focus": " "}, {"position": [1, 2]}, {"position": ["a", "b", "c"]}, {"target": ""}])
def test_view_invalid_arguments_make_no_upstream_call(env, kw):
    f, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "view", **kw)
    assert ei.value.code == "invalid_value" and f.calls == []


def test_view_unknown_visual_is_typed_error(env):
    _, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "view", focus="Nope")
    assert ei.value.code == "unknown_argument"


def test_view_reply_without_camera_is_bridge_outdated(env):
    f, up = env
    f.handle = lambda n, a: f._ok({"ok": True})  # type: ignore[assignment]
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "view", focus="Line3")
    assert ei.value.code == "bridge_outdated"


# ---- log ----

def test_log_defaults_to_100_lines_and_sets_truncated(env):
    f, up = env
    result, _ = observe.run_observe(up, "log")
    assert f.calls == ["e3db_log_tail"] and f.args[0] == {"lines": 100}
    assert result["count"] == 100 and len(result["lines"]) == 100
    assert result["lines"][-1] == "line 300 ERROR" and result["truncated"] is True


def test_log_filter_applied_and_not_truncated_when_all_fit(env):
    f, up = env
    result, _ = observe.run_observe(up, "log", lines=50, filter="ERROR")
    assert f.args[0] == {"lines": 50, "filter": "ERROR"}
    assert result["count"] == 30 and all("ERROR" in x for x in result["lines"])
    assert result["truncated"] is False


def test_log_request_is_capped(env):
    f, up = env
    f.log_lines = [f"l{i}" for i in range(2000)]
    result, _ = observe.run_observe(up, "log", lines=100000)
    assert f.args[0]["lines"] == observe.MAX_LOG_LINES
    assert result["count"] == observe.MAX_LOG_LINES and result["truncated"] is True


def test_log_text_is_capped_by_characters_oldest_first(env):
    f, up = env
    f.log_lines = [f"{i:04d} " + "x" * 995 for i in range(400)]
    result, _ = observe.run_observe(up, "log", lines=400)
    assert sum(len(x) + 1 for x in result["lines"]) <= observe.MAX_LOG_CHARS
    assert result["truncated"] is True and result["lines"][-1].startswith("0399")
    assert result["count"] == len(result["lines"]) < 400


@pytest.mark.parametrize("kw", [{"lines": 0}, {"lines": -5}, {"lines": "ten"}, {"lines": True}, {"filter": ""}])
def test_log_invalid_arguments_make_no_upstream_call(env, kw):
    f, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "log", **kw)
    assert ei.value.code == "invalid_value" and f.calls == []


def test_log_bad_regex_surfaces_bridge_invalid_value(env):
    _, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "log", filter="(")
    assert ei.value.code == "invalid_value"


def test_unknown_action_refused_without_upstream_call(env):
    f, up = env
    with pytest.raises(E3DError) as ei:
        observe.run_observe(up, "teleport")
    assert ei.value.code == "invalid_value" and f.calls == []


# ---- through the MCP app ----

def _call(app, **args):
    return asyncio.run(app.call_tool("e3d_observe", args))


def test_mcp_screenshot_returns_text_and_one_image_block_of_the_thumbnail(env):
    f, up = env
    app = mcp_app.build_app(Config(), up)
    content = _call(app, action="screenshot")
    content = content[0] if isinstance(content, tuple) else content
    kinds = [c.type for c in content]
    assert kinds == ["text", "image"]
    info = json.loads(content[0].text)
    assert info["status"] == "ok" and {"path", "width", "height", "bytes"} <= set(info)
    img = base64.b64decode(content[1].data)
    assert content[1].mimeType == "image/png" and png_size(img) == (320, 180)
    assert len(img) < info["bytes"]
    assert info["path"] not in content[1].data and len(content[0].text) < 1000


def test_mcp_view_and_log_return_a_single_text_block(env):
    f, up = env
    app = mcp_app.build_app(Config(), up)
    for args in ({"action": "view", "focus": "Line3"}, {"action": "log", "lines": 5}):
        content = _call(app, **args)
        content = content[0] if isinstance(content, tuple) else content
        assert [c.type for c in content] == ["text"]
        assert json.loads(content[0].text)["status"] == "ok"


def test_mcp_refusal_is_an_error_envelope(env):
    _, up = env
    app = mcp_app.build_app(Config(), up)
    content = _call(app, action="view")
    content = content[0] if isinstance(content, tuple) else content
    body = json.loads(content[0].text)
    assert body["status"] == "error" and body["code"] == "invalid_value"


# ---- bridge source ----

def test_bridge_view_shot_takes_savepath_and_confines_it():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    m = re.search(r"public Task<McpResult<string>> E3dbViewShot\((.*?)\) =>", src, re.S)
    assert m and "string savePath" in m.group(1) and "string camera" in m.group(1)
    assert 'string preSize = null' in m.group(1) and 'string restore = "full"' in m.group(1)
    assert "ResolveShotPath(savePath)" in src
    body = src[src.index("static string ResolveShotPath"):src.index("static string NewShotPath")]
    assert '"e3d-mcp", "shots"' in body and "StartsWith(root" in body and ".png" in body


def _view_shot_src() -> str:
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    start = src.index("static void ViewSnapshotToPng")
    return src[start:src.index("static class Win32View")]


def test_view_shot_uses_try_get_snapshot():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _view_shot_src()
    assert "ViewSnapshotToPng(app, w, h, path, st)" in src
    for token in ('"TryGetSnapshot"',):
        assert token in src, token
    resolve = src[src.index("static ViewObjs ResolveView"):src.index("static void ViewSnapshotToPng")]
    for token in ('"RenderingView"', '"RenderingViews"', '"Renderer"', '"RenderManager"', '"Settings"',
                  '"IsAutoResolution"', '"Resolution"', '"UpdateResolution"', '"RequestRender"', '"TryGetSnapshot"'):
        assert token in resolve, token
    assert body.index("v.Update.Invoke(v.Renderer, new object[] { st.ShotSize })") \
        < body.index("v.Request.Invoke(v.Rm, new object[] { v.Renderer, true, true })") \
        < body.index("new object[] { v.Renderer, true, false, null }")
    assert "Math.Clamp(Math.Max(w, h) * 9 / 8, 256, 2048)" in body
    assert "HighQualityBicubic" in body and "(snap.Width - cw) / 2" in body
    assert "shot?.Dispose()" in body and "snap?.Dispose()" in body
    assert 'renderer = \\"view-snapshot\\"' not in src and 'renderer = "view-snapshot"' in src


def test_view_shot_never_uses_snapshot_color_data_or_thumbnail():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("///"))
    assert "SnapshotColorData" not in code and "GenerateThumbnail" not in code


def test_view_shot_keeps_pre_size_and_does_not_restore_inside_the_ui_delegate():
    body = _view_shot_src()
    # pre_size/auto are read before anything is changed and kept for the tool thread; no restore in this method
    assert body.index("st.PreAuto = v.Auto.GetValue(v.Settings)") < body.index("v.Update.Invoke")
    assert body.index("st.PreRes = v.Res.GetValue(v.Settings)") < body.index("v.Update.Invoke")
    assert "RestoreView" not in body and "UpdateResolution" not in body.split("finally {", 1)[1]
    # failures name the step and are app_not_responding
    assert body.count("AppNotResponding") >= 2 and "view_shot step '{step}' failed" in body
    assert 'step = "try_get_snapshot"' in body and 'step = "update_resolution"' in body


def test_observe_bridge_tools_are_required_features():
    for t in ("e3db_view_shot", "e3db_view_restore", "e3db_view", "e3db_log_tail"):
        assert t in bridge.REQUIRED_FEATURES


# ---- private_mb on screenshot ----

def test_screenshot_passes_private_mb_through_when_reported(env):
    f, up = env
    result, _ = observe.run_observe(up, "screenshot")
    assert result["private_mb"] == 1010.0


def test_screenshot_omits_private_mb_when_not_reported(env):
    f, up = env
    f.private_mb = None
    result, _ = observe.run_observe(up, "screenshot")
    assert "private_mb" not in result


def test_screenshot_keeps_renderer_and_view_restore(env):
    f, up = env
    f.view_restore = lambda n: {"ok": True, "size": "800x600", "nudged": False, "error": None}
    result, _ = observe.run_observe(up, "screenshot")
    assert result["renderer"] == "view-snapshot"
    assert result["view_restore"] == {"ok": True, "size": "800x600", "nudged": False, "error": None}
    assert "warnings" not in result


def test_screenshot_warns_when_view_restore_failed(env):
    f, up = env
    f.view_restore = lambda n: {"ok": False, "size": "800x600", "nudged": True, "error": "still differs"}
    result, _ = observe.run_observe(up, "screenshot")
    assert result["view_restore"]["ok"] is False
    assert len([w for w in result["warnings"] if "view not restored" in w]) == 1


def test_series_warns_once_when_any_frame_view_restore_failed(env, cfg):
    f, up = env
    f.view_restore = lambda n: {"ok": n != 2, "size": "1x1", "nudged": n == 2, "error": None if n != 2 else "boom"}
    result, _ = run_series(up, cfg, views=INLINE)
    assert [fr["view_restore"]["ok"] for fr in result["frames"]] == [True, False, True]
    notes = [w for w in result["warnings"] if "view not restored" in w]
    assert len(notes) == 1 and "1 frame(s)" in notes[0] and "(close)" in notes[0]


def test_series_without_view_restore_failures_has_no_restore_warning(env, cfg):
    f, up = env
    f.view_restore = lambda n: {"ok": True, "size": "1x1", "nudged": False, "error": None}
    result, _ = run_series(up, cfg, views=INLINE)
    assert not any("view not restored" in w for w in result.get("warnings", []))


def test_bridge_view_shot_reports_view_restore_and_view_requests_a_redraw():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "view_restore = viewRestore" in src and "static async Task<ViewRestoreReply> RestoreView(" in src
    assert "NudgeMainForm" not in src and "MeasureViewport" not in src and "ViewMismatch" not in src
    view = src[src.index("public McpResult<string> E3dbView("):src.index("// ---- scene setters")]
    assert view.index("c.Target = tgt.Value") < view.index("var redraw = RequestRedraw(app)") < view.index("}, redraw })")
    redraw = src[src.index("static string RequestRedraw"):src.index("/// <summary>Resolve a save-copy name")]
    assert "request.Invoke(rm, new object[] { renderer, true, true })" in redraw and '"Invalidate"' in redraw
    assert '"requested"' in redraw and '"failed: ' in redraw and "RunToTime" not in redraw


def _restore_src() -> str:
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    return src[src.index("static async Task<ViewRestoreReply> RestoreView("):src.index("static string SizeText")]


def _shot_tool_src() -> str:
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    return src[src.index("public Task<McpResult<string>> E3dbViewShot("):src.index("public Task<McpResult<string>> E3dbViewRestore(")]


def test_restore_uses_pre_size_not_viewport():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    shot = _shot_tool_src()
    body = _restore_src()
    # the shot tool restores on the tool thread AFTER the UI step, from the kept pre-shot size; preSize wins when given
    assert shot.index("ViewSnapshotToPng(app, w, h, path, st)") < shot.rindex("await RestoreView(app, st.V, st.PreAuto, want ?? (st.PreRes as System.Drawing.Size?), st.ShotSize, toggle)")
    # auto flag back, then UpdateResolution(pre_size) explicitly, then RequestRender; never a measured value
    assert body.index("v.Auto.SetValue(v.Settings, preAuto)") < body.index("v.Update.Invoke(v.Renderer, new object[] { target })") \
        < body.index("v.Request.Invoke(v.Rm, new object[] { v.Renderer, true, true })")
    assert "var target = pre.Value;" in body and "ClientSize" not in src and "ActualWidth" not in src
    # the measure is Settings.Resolution read back; the window client rect is reported only
    assert "v.Res.GetValue(v.Settings)" in body and "WindowClientText()" in body
    assert "GetClientRect" in src[src.index("static string WindowClientText"):src.index("/// <summary>Put the pre-shot size back")]
    for field in ("ok", "size", "pre_size", "shot_size", "auto", "window_client", "toggles", "toggle_ms", "attempts", "error"):
        assert f'JsonPropertyName("{field}")' in src, field


def test_restore_toggles_only_as_a_fallback():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    body = _restore_src()
    # attempt 1 (no toggle): Auto back, UpdateResolution(pre), RequestRender, pump, then measure; the toggle is only in a later attempt
    assert "bool first = reply.Attempts == 1;" in body and "if (!first) {" in body and "await ToggleMainWindow(app, v)" in body and "reply.Toggles++" in body
    assert body.index("v.Update.Invoke") < body.index("v.Request.Invoke") < body.index('PumpUi("window_client")') \
        < body.index("await ToggleMainWindow(app, v)") < body.index("v.Res.GetValue(v.Settings)")
    assert body.count("ToggleMainWindow(") == 1 and "toggle ? 2 : 1" in body
    # a first attempt that measures pre_size ends the loop before any toggle (toggles 0, toggle_ms null)
    assert "if (res is System.Drawing.Size got && got == target) break;" in body and "ToggleMs ?? 0" in body
    toggle = src[src.index("static async Task<long> ToggleMainWindow"):src.index("/// <summary>Let the UI process the resize")]
    # step a: SW_SHOWNORMAL when zoomed else SW_MAXIMIZE, pump, fixed 800 ms off the UI thread; step b the other, pump, 800 ms, RequestRender
    assert "zoomed ? Win32View.SW_SHOWNORMAL : Win32View.SW_MAXIMIZE" in toggle and "zoomed ? Win32View.SW_MAXIMIZE : Win32View.SW_SHOWNORMAL" in toggle
    assert toggle.count("Thread.Sleep(800)") == 2 and toggle.count("await Task.Run(") == 2 and toggle.count('PumpUi("window_client")') == 2
    assert toggle.index("SW_SHOWNORMAL : Win32View.SW_MAXIMIZE") < toggle.index("Thread.Sleep(800)") \
        < toggle.index("SW_MAXIMIZE : Win32View.SW_SHOWNORMAL") < toggle.rindex("Thread.Sleep(800)") < toggle.index("v.Request.Invoke")
    assert "StartNew()" in toggle and "ElapsedMilliseconds" in toggle and toggle.index("ElapsedMilliseconds") < toggle.index("v.Request.Invoke")
    # the polling and its 25/50 ms constants are gone
    assert "PollResolution" not in src and "TogglePollMs" not in src and "ToggleMinWaitMs" not in src and "ToggleCapMs" not in src
    assert "IsZoomed(MainWindow())" in toggle and "Process.GetCurrentProcess()" in src[src.index("static IntPtr MainWindow"):]
    assert "SW_SHOWNORMAL = 1" in src and "SW_MAXIMIZE = 3" in src and '"user32.dll"' in src
    pump = src[src.index("static void PumpUi"):src.index("/// <summary>After a camera move")]
    assert "DispatcherPriority" in pump and '"Background"' in pump and "DoEvents" in pump
    # restore=size has no toggle; full is the default and anything else is invalid_value before the view is touched
    shot = _shot_tool_src()
    assert 'string restore = "full"' in shot and "bool toggle = ParseRestoreMode(restore)" in shot
    assert shot.index("ParseRestoreMode(restore)") < shot.index("ViewSnapshotToPng(") and shot.index("ParseSize(preSize") < shot.index("ViewSnapshotToPng(")
    mode = src[src.index("static bool ParseRestoreMode"):src.index("static IntPtr MainWindow")]
    assert '"size"' in mode and "return false" in mode and "return true" in mode and "InvalidValue" in mode


def test_restore_mismatch_retries_then_fails():
    body = _restore_src()
    # full: attempt 1 explicit UpdateResolution + measure, attempt 2 (fallback) UpdateResolution + toggle + measure; size: one
    assert "int maxAttempts = toggle ? 2 : 1;" in body and "while (reply.Attempts < maxAttempts)" in body
    assert "got == target" in body and "reply.Ok = res is System.Drawing.Size done && done == target" in body
    # still not equal: ok false and the error names both sizes, nothing is thrown
    assert "differs from pre_size" in body and "{reply.Size ?? \"unreadable\"}" in body and "{SizeText(target)}" in body
    assert "reply.Ok = false;" in body and "view_restore step '{step}' failed" in body
    assert "throw new InvalidOperationException(\"pre_size is unknown" in body


def test_view_restore_tool_requires_a_pre_size_and_runs_the_full_restore():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    tool = src[src.index("public Task<McpResult<string>> E3dbViewRestore("):src.index("public McpResult<string> E3dbView(")]
    assert "RunCaughtAsync(McpPermission.AllowSceneRead" in tool
    assert "ParseSize(preSize, nameof(preSize)) ?? throw new ToolError(InvalidValue" in tool and "Nothing was changed" in tool
    assert tool.index("ParseSize(") < tool.index("ResolveView(") < tool.index("await RestoreView(app, v, null, pre, null, true)")
    assert "view_restore = viewRestore" in tool
    size = src[src.index("static System.Drawing.Size? ParseSize"):src.index("static bool ParseRestoreMode")]
    assert "16" in size and "8192" in size and "InvalidValue" in size


def test_restore_failure_after_a_failed_shot_is_reported_with_the_shot_error():
    shot = _shot_tool_src()
    # a throw after the resolution was touched puts the size back (no toggle) and says so if that failed too
    assert "if (!st.Touched || st.V == null) throw;" in shot and "st.ShotSize, false)" in shot
    assert "The view was not put back either" in shot


def test_service_treats_anything_but_ok_true_as_not_restored(env):
    f, up = env
    f.view_restore = lambda n: {"ok": None, "size": None, "viewport": None, "viewport_source": None, "method": "update_resolution",
                                "nudged": False, "error": "view_restore: the viewport could not be measured"}
    result, _ = observe.run_observe(up, "screenshot")
    assert result["view_restore"]["viewport_source"] is None
    assert len([w for w in result["warnings"] if "view not restored" in w]) == 1


def test_screenshot_passes_through_the_full_view_restore_reply(env):
    f, up = env
    vr = {"ok": True, "size": "1610x809", "viewport": "1610x809", "viewport_source": "control", "shot_size": "2048x2048",
          "pre_size": "1440x1440", "auto": True, "method": "window_toggle", "nudged": True, "error": None}
    f.view_restore = lambda n: vr
    result, _ = observe.run_observe(up, "screenshot")
    assert result["view_restore"] == vr and "warnings" not in result


# ---- series ----

FIXTURE_VIEWS = Path(__file__).parent / "fixtures" / "views"

INLINE = [
    {"name": "overview", "position": "(0,12,16)", "target": "(0,0,0)"},
    {"name": "close", "position": [1, 2, 3], "target": [0, 0, 0]},
    {"name": "lift", "focus": "Lift1"},
]


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "views").mkdir(parents=True)
    (data / "views" / "inspection.json").write_text((FIXTURE_VIEWS / "inspection.json").read_text())
    return Config(data_dir=data)


def run_series(up, cfg, **kw):
    kw.setdefault("series", "s1")
    kw.setdefault("width", 640)
    kw.setdefault("height", 360)
    return observe.run_observe(up, "series", config=cfg, **kw)


def test_series_order_file_names_and_camera_restore(env, cfg):
    f, up = env
    start = dict(f.camera)
    result, sheet = run_series(up, cfg, views=INLINE)
    assert f.calls == ["e3db_status", "e3db_view", "e3db_view_shot", "e3db_view", "e3db_view_shot",
                       "e3db_view", "e3db_view_shot", "e3db_view"]
    assert f.args[1] == {"position": "(0,12,16)", "target": "(0,0,0)"}
    assert f.args[3] == {"position": "(1,2,3)", "target": "(0,0,0)"}
    assert f.args[5] == {"focus": "Lift1"}
    assert [a["savePath"] for a in f.args if "savePath" in a] == [
        "e3d-mcp\\shots\\s1\\01-overview.png", "e3d-mcp\\shots\\s1\\02-close.png", "e3d-mcp\\shots\\s1\\03-lift.png"]
    assert all(a["width"] == 640 and a["height"] == 360 for a in f.args if "savePath" in a)
    assert [fr["name"] for fr in result["frames"]] == ["overview", "close", "lift"]
    assert [Path(fr["path"]).name for fr in result["frames"]] == ["01-overview.png", "02-close.png", "03-lift.png"]
    assert [fr["private_mb"] for fr in result["frames"]] == [1010.0, 1020.0, 1030.0]
    assert f.args[-1] == start and f.camera == start and result["camera_restored"] is True
    assert result["stopped"] is None and result["status"] == "ok" and result["planned"] == 3
    assert result["memory"] == {"first": 1010.0, "last": 1030.0, "peak": 1030.0}
    assert sheet is not None and "warnings" not in result


def _vr(pre="1440x1440", ok=True):
    return lambda n: {"ok": ok, "size": pre, "pre_size": pre, "shot_size": "2048x2048", "auto": True,
                      "window_client": "1600x900", "toggles": 0, "attempts": 1, "error": None}


def test_series_restores_once_after_batch(env, cfg):
    f, up = env
    f.view_restore = _vr()
    result, _ = run_series(up, cfg, views=INLINE)
    shots = [a for a, c in zip(f.args, f.calls) if c == "e3db_view_shot"]
    assert all(a["restore"] == "size" for a in shots)
    assert "preSize" not in shots[0] and [a["preSize"] for a in shots[1:]] == ["1440x1440", "1440x1440"]
    assert f.calls.count("e3db_view_restore") == 1
    # the one restore comes after the last shot and before the camera is put back
    assert f.calls[-3:] == ["e3db_view_shot", "e3db_view_restore", "e3db_view"]
    assert f.args[f.calls.index("e3db_view_restore")] == {"preSize": "1440x1440"}
    assert result["view_restore"]["ok"] is True and result["view_restore"]["pre_size"] == "1440x1440"
    assert "warnings" not in result


def test_series_final_restore_not_ok_is_a_warning(env, cfg):
    f, up = env
    f.view_restore = _vr()
    f.restore_reply = lambda pre: {"ok": False, "size": "1610x809", "pre_size": pre, "error": "still 1610x809"}
    result, _ = run_series(up, cfg, views=INLINE)
    assert result["view_restore"]["ok"] is False
    assert len([w for w in result["warnings"] if "after the batch" in w and "1440x1440" in w]) == 1


def test_series_restores_after_a_stop_and_after_an_error(env, cfg):
    f, up = env
    f.view_restore = _vr()
    result, _ = run_series(up, cfg, views=INLINE, max_mb=1015)
    assert result["stopped"] == "memory" and f.calls.count("e3db_view_restore") == 1 and result["view_restore"]["ok"]
    f2 = FakeObserve(Path(cfg.data_dir).parent)
    f2.view_restore = _vr()
    up2 = f2.upstream()
    orig = f2.handle

    def handle(name, a):
        if name == "e3db_view_shot" and f2.shots >= 1:
            return f2._fail("app_not_responding: busy")
        return orig(name, a)

    f2.handle = handle
    result, _ = run_series(up2, cfg, views=INLINE, series="s2")
    assert result["stopped"] == "error" and f2.calls.count("e3db_view_restore") == 1 and result["view_restore"]["ok"]


def test_series_restore_tool_failure_is_a_warning_not_an_exception(env, cfg):
    f, up = env
    f.view_restore = _vr()
    f.fail["e3db_view_restore"] = "app_not_responding: no main window"
    result, _ = run_series(up, cfg, views=INLINE)
    assert result["view_restore"]["ok"] is False and "no main window" in result["view_restore"]["error"]
    assert any("after the batch" in w for w in result["warnings"]) and result["camera_restored"] is True


def test_series_without_a_pre_size_makes_no_final_restore(env, cfg):
    f, up = env
    result, _ = run_series(up, cfg, views=INLINE)  # an older bridge reports no view_restore
    assert "e3db_view_restore" not in f.calls and "view_restore" not in result


def test_screenshot_uses_full_restore(env):
    f, up = env
    observe.run_observe(up, "screenshot")
    assert "restore" not in f.args[0] and "preSize" not in f.args[0]  # the bridge default is full


def test_series_view_set_file_is_read_in_order(env, cfg):
    f, up = env
    result, _ = run_series(up, cfg, view_set="inspection")
    assert [fr["name"] for fr in result["frames"]] == ["overview", "infeed close", "outfeed close", "lift"]
    assert [Path(fr["path"]).name for fr in result["frames"]][1] == "02-infeed close.png"
    result2, _ = run_series(up, cfg, view_set="inspection.json", series="s2")
    assert len(result2["frames"]) == 4


def test_series_unsafe_view_names_are_sanitised_in_the_file_name_only(env, cfg):
    f, up = env
    result, _ = run_series(up, cfg, views=[{"name": "a/b:c", "focus": "X"}])
    assert result["frames"][0]["name"] == "a/b:c"
    assert f.args[2]["savePath"].endswith("\\01-a_b_c.png")


def test_series_stops_cleanly_on_memory_and_restores_camera(env, cfg):
    f, up = env
    start = dict(f.camera)
    f.private_mb = lambda n: [900.0, 1500.0, 2500.0][n - 1]
    result, sheet = run_series(up, cfg, views=INLINE, max_mb=1200)
    assert result["stopped"] == "memory" and len(result["frames"]) == 2 and result["planned"] == 3
    assert result["memory"] == {"first": 900.0, "last": 1500.0, "peak": 1500.0}
    assert f.calls.count("e3db_view_shot") == 2 and f.camera == start and result["camera_restored"]
    assert sheet is not None and result["sheet"]["frames"] == 2


def _fake_clock(monkeypatch, step):
    """Make observe.time.monotonic advance ``step`` seconds per call."""
    t = {"now": 0.0}

    def mono():
        t["now"] += step
        return t["now"]

    monkeypatch.setattr(observe.time, "monotonic", mono)


def test_series_stops_on_time_budget_and_restores_camera_and_view(env, cfg, monkeypatch):
    f, up = env
    start = dict(f.camera)
    _fake_clock(monkeypatch, 10.0)
    result, sheet = run_series(up, cfg, views=INLINE, max_s=15)
    assert result["stopped"] == "time" and len(result["frames"]) == 2 and result["planned"] == 3
    assert result["elapsed_s"] > 15 and f.calls.count("e3db_view_shot") == 2
    assert f.camera == start and result["camera_restored"]


def test_series_within_time_budget_runs_everything_and_reports_elapsed(env, cfg):
    f, up = env
    result, _ = run_series(up, cfg, views=INLINE, max_s=3600)
    assert result["stopped"] is None and len(result["frames"]) == 3
    assert isinstance(result["elapsed_s"], (int, float)) and result["elapsed_s"] >= 0
    result, _ = run_series(up, cfg, views=INLINE)
    assert "elapsed_s" in result


def test_series_max_mb_not_exceeded_runs_everything(env, cfg):
    f, up = env
    result, _ = run_series(up, cfg, views=INLINE, max_mb=5000)
    assert result["stopped"] is None and len(result["frames"]) == 3


def test_series_max_mb_without_reported_memory_warns(env, cfg):
    f, up = env
    f.private_mb = None
    result, _ = run_series(up, cfg, views=INLINE, max_mb=10)
    assert len(result["frames"]) == 3 and result["memory"] == {"first": None, "last": None, "peak": None}
    assert any("max_mb was not enforced" in w for w in result["warnings"])


def test_series_bridge_error_after_first_frame_stops_with_error_and_restores_camera(env, cfg):
    f, up = env
    start = dict(f.camera)
    inner = f.handle
    n = {"shots": 0}

    def handle(name, a):
        if name == "e3db_view_shot":
            n["shots"] += 1
            if n["shots"] == 2:
                return f._fail("app_not_responding: busy")
        return inner(name, a)
    f.handle = handle
    result, sheet = run_series(up, cfg, views=INLINE)
    assert result["stopped"] == "error" and len(result["frames"]) == 1 and result["error"]["code"] == "app_not_responding"
    assert f.camera == start and sheet is not None


def test_series_bridge_error_on_first_frame_raises_and_restores_camera(env, cfg):
    f, up = env
    start = dict(f.camera)
    f.fail["e3db_view_shot"] = "app_not_responding: busy"
    with pytest.raises(E3DError) as ei:
        run_series(up, cfg, views=INLINE)
    assert ei.value.code == "app_not_responding" and f.camera == start


def test_series_unreadable_frames_give_no_sheet_and_a_warning(env, cfg):
    f, up = env
    f.write_file = False
    result, sheet = run_series(up, cfg, views=INLINE)
    assert sheet is None and result["sheet"] is None and len(result["frames"]) == 3
    assert any("no contact sheet" in w for w in result["warnings"])
    assert any("not readable" in w for w in result["warnings"])


def test_series_corrupt_frames_give_no_sheet_and_a_warning(env, cfg):
    f, up = env
    inner = f.handle

    def handle(name, a):
        out = inner(name, a)
        if name == "e3db_view_shot":
            for p in (f.root / "e3d-mcp" / "shots").rglob("*.png"):
                p.write_bytes(b"not a png")
        return out
    f.handle = handle
    result, sheet = run_series(up, cfg, views=INLINE[:1])
    assert sheet is None and any("skipped in the contact sheet" in w for w in result["warnings"])


def test_series_without_status_camera_still_runs_and_warns(env, cfg):
    f, up = env
    inner = f.handle
    f.handle = lambda name, a: f._ok({"time": 0}) if name == "e3db_status" else inner(name, a)
    with pytest.raises(E3DError) as ei:
        run_series(up, cfg, views=INLINE)
    assert ei.value.code == "bridge_outdated" and "e3db_view" not in f.calls


@pytest.mark.parametrize("kw", [
    {"views": INLINE, "view_set": "inspection"},
    {},
    {"views": []},
    {"views": [{"name": "x"}]},
    {"views": [{"name": "x", "position": "(0,0,0)"}]},
    {"views": [{"name": "x", "focus": "A", "position": "(0,0,0)", "target": "(1,1,1)"}]},
    {"views": [{"name": "x", "focus": "A"}, {"name": "X", "focus": "B"}]},
    {"views": [{"name": "x", "focus": "A", "zoom": 2}]},
    {"views": [{"name": "", "focus": "A"}]},
    {"views": [{"name": "x", "position": [1, 2], "target": "(0,0,0)"}]},
    {"views": INLINE, "series": "a/b"},
    {"views": INLINE, "series": ".."},
    {"views": INLINE, "series": "a\\b"},
    {"views": INLINE, "series": "C:x"},
    {"views": INLINE, "series": "x."},
    {"views": INLINE, "series": None},
    {"views": INLINE, "width": 10},
    {"views": INLINE, "height": 99999},
    {"views": INLINE, "max_mb": 0},
    {"views": INLINE, "max_mb": "big"},
    {"views": INLINE, "max_mb": True},
    {"views": INLINE, "max_s": 0},
    {"views": INLINE, "max_s": -1},
    {"views": INLINE, "max_s": "soon"},
    {"views": INLINE, "max_s": True},
])
def test_series_invalid_arguments_make_no_upstream_call(env, cfg, kw):
    f, up = env
    with pytest.raises(E3DError) as ei:
        run_series(up, cfg, **kw)
    assert ei.value.code == "invalid_value" and f.calls == []


@pytest.mark.parametrize("name", ["../x", "views/../../x", "/etc/passwd", "C:\\x.json", "\\\\host\\share\\x.json", "..", "missing"])
def test_series_view_set_outside_folder_or_missing_is_refused_without_calls(env, cfg, name):
    f, up = env
    with pytest.raises(E3DError) as ei:
        run_series(up, cfg, view_set=name)
    assert ei.value.code == "invalid_value" and f.calls == []


def test_series_view_set_with_bad_content_is_refused(env, cfg):
    f, up = env
    (cfg.data_dir / "views" / "bad.json").write_text("{not json")
    (cfg.data_dir / "views" / "shape.json").write_text('{"views": 3}')
    for name in ("bad", "shape"):
        with pytest.raises(E3DError) as ei:
            run_series(up, cfg, view_set=name)
        assert ei.value.code == "invalid_value"
    assert f.calls == []


def test_fixture_view_set_has_overview_two_close_by_position_and_one_by_focus():
    views = json.loads((FIXTURE_VIEWS / "inspection.json").read_text())["views"]
    assert views[0]["name"] == "overview"
    assert sum(1 for v in views if "position" in v and "target" in v) == 3
    assert sum(1 for v in views if "focus" in v) == 1 and len(views) == 4
    assert len({v["name"] for v in views}) == 4


# ---- contact sheet ----

@pytest.mark.parametrize("n,size", [(1, (320, 180)), (2, (640, 180)), (3, (960, 180)), (4, (960, 360)), (7, (960, 540))])
def test_contact_sheet_tiles_three_to_a_row(n, size):
    sheet, w, h = observe.make_contact_sheet([make_png(1280, 720)] * n)
    assert (w, h) == size and png_size(sheet) == size


def test_contact_sheet_places_each_thumbnail_in_its_cell():
    red = make_png(320, 180, color_type=0)  # grey gradient, left edge 0
    sheet, w, h = observe.make_contact_sheet([red] * 4)
    thumbs = observe._downscale(sheet, 10_000)
    rows = thumbs[3]
    # pixel (x=0,y=0) of cell 1 (second in row) is the thumbnail's own first pixel (grey 0 -> rgb 0,0,0), and the
    # cell 3 (second row, first column) starts at row 180.
    assert rows[0][320 * 3:320 * 3 + 3] == bytes(3) and rows[180][0:3] == bytes(3)
    assert rows[0][3 * 3:3 * 3 + 3] != bytes(3)


def test_contact_sheet_mixed_colour_types_and_empty():
    sheet, w, h = observe.make_contact_sheet([make_png(64, 64, 0), make_png(64, 64, 4), make_png(64, 64, 6)])
    assert (w, h) == (192, 64)
    with pytest.raises(ValueError):
        observe.make_contact_sheet([])


def test_series_sheet_is_written_beside_frames_and_is_the_returned_image(env, cfg):
    f, up = env
    result, sheet = run_series(up, cfg, view_set="inspection", width=1280, height=720)
    path = Path(result["sheet"]["path"])
    assert path.name == "sheet.png" and path.parent == Path(result["frames"][0]["path"]).parent
    assert path.read_bytes() == sheet and png_size(sheet) == (960, 360)
    assert result["sheet"]["width"] == 960 and result["sheet"]["height"] == 360 and result["sheet"]["columns"] == 3


# ---- view_save ----

def save(up, cfg, **kw):
    return observe.run_observe(up, "view_save", config=cfg, **kw)


def test_view_save_creates_a_set_and_does_not_move_the_camera(env, cfg):
    f, up = env
    f.camera = {"position": "(1,2,3)", "target": "(4,5,6)"}
    result, img = save(up, cfg, view_set="fresh", name="here")
    assert img is None and f.calls == ["e3db_status"]
    assert result["replaced"] is False and result["count"] == 1 and result["view_set"] == "fresh"
    doc = json.loads((cfg.data_dir / "views" / "fresh.json").read_text())
    assert doc == {"views": [{"name": "here", "position": "(1,2,3)", "target": "(4,5,6)"}]}


def test_view_save_adds_then_replaces_in_place(env, cfg):
    f, up = env
    path = cfg.data_dir / "views" / "inspection.json"
    before = json.loads(path.read_text())["views"]
    f.camera = {"position": "(9,9,9)", "target": "(8,8,8)"}
    r1, _ = save(up, cfg, view_set="inspection", name="extra")
    assert r1["replaced"] is False and r1["count"] == len(before) + 1
    f.camera = {"position": "(7,7,7)", "target": "(6,6,6)"}
    r2, _ = save(up, cfg, view_set="inspection", name="overview")
    views = json.loads(path.read_text())["views"]
    assert r2["replaced"] is True and len(views) == len(before) + 1
    assert views[0] == {"name": "overview", "position": "(7,7,7)", "target": "(6,6,6)"}
    assert views[1:len(before)] == before[1:] and views[-1]["name"] == "extra"
    assert "e3db_view" not in f.calls and "e3db_view_shot" not in f.calls


def test_view_save_replaced_set_is_usable_by_series(env, cfg):
    f, up = env
    save(up, cfg, view_set="mine", name="one")
    result, _ = run_series(up, cfg, view_set="mine")
    assert [fr["name"] for fr in result["frames"]] == ["one"]


@pytest.mark.parametrize("vs", ["../x", "/abs", "C:\\x", "a/../../b", "", None])
def test_view_save_refuses_bad_set_names_before_any_call(env, cfg, vs):
    f, up = env
    with pytest.raises(E3DError) as ei:
        save(up, cfg, view_set=vs, name="v")
    assert ei.value.code == "invalid_value" and f.calls == []
    assert not (cfg.data_dir.parent / "x.json").exists()


@pytest.mark.parametrize("name", [None, "", " x", "a\nb", "x" * 65, 3])
def test_view_save_refuses_bad_view_names(env, cfg, name):
    f, up = env
    with pytest.raises(E3DError) as ei:
        save(up, cfg, view_set="s", name=name)
    assert ei.value.code == "invalid_value" and f.calls == []


def test_view_save_refuses_to_overwrite_an_unreadable_set(env, cfg):
    f, up = env
    p = cfg.data_dir / "views" / "broken.json"
    p.write_text("{oops")
    with pytest.raises(E3DError) as ei:
        save(up, cfg, view_set="broken", name="v")
    assert ei.value.code == "invalid_value" and p.read_text() == "{oops"


def test_view_save_without_a_camera_is_bridge_outdated_and_writes_nothing(env, cfg):
    f, up = env
    inner = f.handle
    f.handle = lambda name, a: f._ok({"time": 0}) if name == "e3db_status" else inner(name, a)
    with pytest.raises(E3DError) as ei:
        save(up, cfg, view_set="fresh", name="v")
    assert ei.value.code == "bridge_outdated" and not (cfg.data_dir / "views" / "fresh.json").exists()


# ---- series and view_save through the MCP app ----

def test_mcp_series_returns_text_and_the_contact_sheet_as_the_only_image(env, cfg):
    f, up = env
    app = mcp_app.build_app(cfg, up)
    content = _call(app, action="series", series="m1", view_set="inspection", width=1280, height=720)
    content = content[0] if isinstance(content, tuple) else content
    assert [c.type for c in content] == ["text", "image"]
    info = json.loads(content[0].text)
    assert info["status"] == "ok" and len(info["frames"]) == 4 and info["stopped"] is None
    assert png_size(base64.b64decode(content[1].data)) == (960, 360)


def test_mcp_series_without_sheet_is_a_single_text_block_with_warning(env, cfg):
    f, up = env
    f.write_file = False
    app = mcp_app.build_app(cfg, up)
    content = _call(app, action="series", series="m2", views=INLINE)
    content = content[0] if isinstance(content, tuple) else content
    assert [c.type for c in content] == ["text"]
    assert json.loads(content[0].text)["warnings"]


def test_mcp_view_save_and_refusal(env, cfg):
    f, up = env
    app = mcp_app.build_app(cfg, up)
    content = _call(app, action="view_save", view_set="m3", name="v")
    content = content[0] if isinstance(content, tuple) else content
    assert [c.type for c in content] == ["text"] and json.loads(content[0].text)["status"] == "ok"
    content = _call(app, action="series", series="m4", view_set="../x")
    content = content[0] if isinstance(content, tuple) else content
    body = json.loads(content[0].text)
    assert body["status"] == "error" and body["code"] == "invalid_value"
