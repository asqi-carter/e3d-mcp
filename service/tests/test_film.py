"""e3d_record (start, stop, status, path) against a fake upstream that models the bridge's recording, run, view and shot tools."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge as bridge_mod, film, guard, observe  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

RECORD_TOOLS = ("e3db_record_start", "e3db_record_stop", "e3db_record_status")
OMNI_TOOLS = ("e3db_connector", "e3db_connector_install", "e3db_export_usd")
RECORDINGS = "C:\\Users\\x\\Documents\\e3d-mcp\\recordings"
MODEL_TOOLS = RECORD_TOOLS + OMNI_TOOLS + ("e3db_run_for", "e3db_view", "e3db_view_shot", "e3db_view_restore", "e3db_status")
BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"


def _png(width: int = 8, height: int = 6) -> bytes:
    return observe._encode_png(width, height, 2, [bytes([40, 80, 120]) * width for _ in range(height)])


class FakeFilm:
    """Mimics the recording tools and the run/view/shot tools the camera path uses; every call is kept in ``calls``."""

    def __init__(self, shots: Path) -> None:
        self.shots = shots
        self.t = 0.0
        self.camera = {"position": "(1,2,3)", "target": "(0,0,0)"}
        self.recording: Optional[Dict[str, Any]] = None
        self.existing = {"taken"}
        self.stop_reply: Dict[str, Any] = {"bytes": 1234, "is_zip": True, "entries": 5}
        self.calls: List[Any] = []
        self.fail: Dict[str, Any] = {}
        self.fail_after: Dict[str, int] = {}
        self.run_offset = 0.0
        self.view_restore = None  # reply field of e3db_view_shot; None omits it
        self.restore_ok = True    # ok of the e3db_view_restore reply
        self.fake = FakeUpstream()
        # Omniverse connector state: installed, the feed answer ("ok" | "signin" | "cannot"), what the next install does.
        self.connector_installed = False
        self.feed = "ok"
        self.install_lands = True
        self.export_reply: Dict[str, Any] = {"usd_bytes": 4096, "textures": 3, "wall_ms": 1234}
        self.timeouts: Dict[str, Any] = {}
        self.hang: set = set()

    def names(self) -> List[str]:
        return [t for t, _ in self.calls]

    def call(self, tool: str, a: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((tool, a))
        count = self.names().count(tool)
        if tool in self.fail and count > self.fail_after.get(tool, 0):
            return bridge_fail(*self.fail[tool])
        if tool == "e3db_record_start":
            if a["name"] in self.existing:
                return bridge_fail("invalid_value", f"{a['name']}.raw3d already exists and is never overwritten. Nothing was started.")
            if self.recording:
                return bridge_fail("invalid_value", "A recording is already running. Nothing was started.")
            path = f"C:\\Users\\x\\Documents\\e3d-mcp\\recordings\\{a['name']}.raw3d"
            self.recording = {"name": a["name"], "path": path, "t": self.t}
            return bridge_ok({"name": a["name"], "path": path, "recording": True, "model_t": self.t})
        if tool == "e3db_record_stop":
            if not self.recording:
                return bridge_fail("invalid_value", "No recording is running. Nothing was stopped.")
            rec, self.recording = self.recording, None
            return bridge_ok({"name": rec["name"], "path": rec["path"], "model_t_start": rec["t"], "model_t_end": self.t,
                              **self.stop_reply})
        if tool == "e3db_record_status":
            r = self.recording
            return bridge_ok({"recording": r is not None, "name": r and r["name"], "path": r and r["path"],
                              "model_t_start": r and r["t"], "model_t": self.t, "bytes": 10 if r else 0})
        if tool == "e3db_connector":
            return bridge_ok({"installed": self.connector_installed, "type": "Demo3D.Components.NvidiaOmniverse" if self.connector_installed else None,
                              "version": "2.1.0.0" if self.connector_installed else None, "assembly": None})
        if tool == "e3db_connector_install":
            if self.connector_installed:
                return bridge_ok({"status": "already_installed", "version": "2.1.0.0"})
            if self.feed == "signin":
                return bridge_fail("capability_missing", "The package feed needs the store sign-in before it lists packages. Nothing was installed.")
            if self.feed == "cannot":
                return bridge_fail("capability_missing", "The package manager cannot install Emulate3D.NvidiaOmniverse 2.1.0 (sign-in, licence or edition). Nothing was installed.")
            self.connector_installed = self.install_lands
            return bridge_ok({"status": "install_started", "version": "2.1.0", "task": "RanToCompletion"})
        if tool == "e3db_export_usd":
            if not self.connector_installed:
                return bridge_fail("capability_missing", "The Omniverse connector is not installed. Nothing was written.")
            # like the bridge: a relative name is resolved under the recordings folder
            raw_full = a["raw"] if ":" in a["raw"] else "C:\\Users\\x\\Documents\\e3d-mcp\\recordings\\" + a["raw"]
            usd_full = a["usd"] if ":" in a["usd"] else "C:\\Users\\x\\Documents\\e3d-mcp\\recordings\\" + a["usd"]
            if usd_full in self.existing:
                return bridge_fail("invalid_value", f"{usd_full} already exists and is never overwritten. Nothing was written.")
            self.existing.add(usd_full)
            return bridge_ok({"raw": raw_full, "usd": usd_full, "materials": usd_full.rsplit("\\", 1)[0] + "\\Materials", **self.export_reply})
        if tool == "e3db_run_for":
            t0 = self.t
            self.t += a["seconds"]
            return bridge_ok({"status": "ok", "t0": t0, "t1": self.t + self.run_offset, "target": t0 + a["seconds"],
                              "wall_ms": 5, "mode": a["mode"]})
        if tool == "e3db_view":
            self.camera = {"position": a["position"], "target": a["target"]}
            return bridge_ok({"camera": self.camera})
        if tool == "e3db_status":
            return bridge_ok({"time": self.t, "camera": self.camera})
        if tool == "e3db_view_restore":
            return bridge_ok({"view_restore": {"ok": self.restore_ok, "size": a["preSize"], "pre_size": a["preSize"], "toggles": 1,
                                               "attempts": 1, "error": None if self.restore_ok else "Settings.Resolution 1x1 differs from pre_size"}})
        # e3db_view_shot
        out = self.shots / a["savePath"].replace("\\", "/").split("shots/", 1)[-1] if "shots" in a["savePath"] else self.shots / a["savePath"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_png())
        reply = {"path": str(out), "width": a["width"], "height": a["height"], "bytes": out.stat().st_size,
                 "renderer": "view-snapshot", "private_mb": 100.0}
        if self.view_restore is not None:
            reply["view_restore"] = self.view_restore
        return bridge_ok(reply)

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] in MODEL_TOOLS:
            self.fake.requests.append(msg)
            name = msg["params"]["name"]
            self.timeouts[name] = request.extensions.get("timeout")
            if name in self.hang:
                raise httpx.ReadTimeout("export still running", request=request)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": self.call(msg["params"]["name"], msg["params"]["arguments"])}
            return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))


@pytest.fixture
def model(tmp_path) -> FakeFilm:
    return FakeFilm(tmp_path / "shots")


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(data_dir=tmp_path / "data", state_dir=tmp_path / "state")


@pytest.fixture
def audit(cfg) -> AuditLog:
    return AuditLog(cfg.state_dir)


def run(model: FakeFilm, audit: AuditLog, action: str, **kw: Any):
    return film.run_record(model.upstream(), audit, action, **kw)


def audit_lines(cfg: Config) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in (cfg.state_dir / "audit.jsonl").read_text().splitlines()]


KEYS = [{"t": 0, "position": [0, 5, 10], "target": [0, 0, 0]}, {"t": 2, "position": [10, 5, 10], "target": [0, 1, 0]}]


# ---- start: names ----

@pytest.mark.parametrize("bad", ["", " ", "a/b", "a\\b", "..", "a..b", "C:x", "x y", "-x", ".x", "x.", "é", "a" * 65, None, 3])
def test_record_name_refuses_what_is_not_bare(bad, model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "start", name=bad)
    assert ei.value.code == "invalid_value" and "Nothing was written." in ei.value.message
    assert model.calls == []


def test_record_name(model, audit):
    result, image = run(model, audit, "start", name="take-1.v2")
    assert image is None
    assert result == {"status": "ok", "action": "start", "name": "take-1.v2",
                      "path": "C:\\Users\\x\\Documents\\e3d-mcp\\recordings\\take-1.v2.raw3d", "recording": True, "model_t": 0.0}
    assert model.calls == [("e3db_record_start", {"name": "take-1.v2"})]
    assert film.check_record_name("take-2.RAW3D") == "take-2"  # the suffix is accepted and removed


def test_record_name_never_overwrites_and_one_at_a_time(model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "start", name="taken")
    assert ei.value.code == "invalid_value" and "never overwritten" in ei.value.message
    run(model, audit, "start", name="a")
    with pytest.raises(E3DError) as ei:
        run(model, audit, "start", name="b")
    assert ei.value.code == "invalid_value" and "already running" in ei.value.message


def test_record_invalid_value_replies_carry_the_record_hint(model, audit):
    """Bridge-originated invalid_value replies get the bare-name hint, not the invariant-culture enum hint."""
    for action, kw in (("start", {"name": "taken"}), ("stop", {})):
        with pytest.raises(E3DError) as ei:
            run(model, audit, action, **kw)
        assert ei.value.code == "invalid_value"
        assert "bare name" in ei.value.hint and "invariant" not in ei.value.hint
    with pytest.raises(E3DError) as ei:
        run(model, audit, "start", name="taken")
    assert ei.value.to_dict()["hint"] == film.RECORD_INVALID_HINT


# ---- stop: read-back ----

def test_stop_readback(model, audit):
    run(model, audit, "start", name="take")
    model.t = 12.5
    result, _ = run(model, audit, "stop")
    assert result["status"] == "ok" and result["action"] == "stop"
    assert result["path"].endswith("take.raw3d") and result["bytes"] == 1234 and result["entries"] == 5
    assert result["is_zip"] is True and result["duration_s"] == 12.5 and result["model_t"] == [0.0, 12.5]
    assert "problems" not in result


def test_stop_not_zip(model, audit):
    model.stop_reply = {"bytes": 800, "is_zip": False, "entries": 0}
    run(model, audit, "start", name="take")
    result, _ = run(model, audit, "stop")
    assert result["status"] == "unverified" and result["bytes"] == 800
    assert any("not a zip" in p for p in result["problems"])


def test_stop_empty_file_is_unverified(model, audit):
    model.stop_reply = {"bytes": 0, "is_zip": False, "entries": 0}
    run(model, audit, "start", name="take")
    result, _ = run(model, audit, "stop")
    assert result["status"] == "unverified" and any("empty" in p for p in result["problems"])


def test_stop_zip_without_entries_is_unverified(model, audit):
    model.stop_reply = {"bytes": 22, "is_zip": True, "entries": 0}
    run(model, audit, "start", name="take")
    result, _ = run(model, audit, "stop")
    assert result["status"] == "unverified" and any("no entries" in p for p in result["problems"])


def test_stop_without_start_is_refused_and_a_short_reply_is_bridge_outdated(model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "stop")
    assert ei.value.code == "invalid_value"
    model.stop_reply = {"bytes": 5}
    run(model, audit, "start", name="take")
    with pytest.raises(E3DError) as ei:
        run(model, audit, "stop")
    assert ei.value.code == "bridge_outdated"


def test_status_is_read_only_and_reports_the_recording(model, audit):
    idle, _ = run(model, audit, "status")
    assert idle["recording"] is False and idle["name"] is None and idle["status"] == "ok"
    run(model, audit, "start", name="take")
    live, _ = run(model, audit, "status")
    assert live["recording"] is True and live["name"] == "take" and live["bytes"] == 10
    assert set(model.names()) == {"e3db_record_status", "e3db_record_start"}


# ---- path: interpolation ----

def test_path_interpolation():
    ts = [0.0, 2.0, 4.0]
    pts = [(0.0, 0.0, 0.0), (10.0, 0.0, 4.0), (10.0, 10.0, 4.0)]
    assert film.interpolate(ts, pts, 1.0, "linear") == (5.0, 0.0, 2.0)
    assert film.interpolate(ts, pts, 3.0, "linear") == (10.0, 5.0, 4.0)
    assert film.interpolate(ts, pts, -1.0) == pts[0] and film.interpolate(ts, pts, 9.0) == pts[-1]  # clamped
    for t, p in zip(ts, pts):
        got = film.interpolate(ts, pts, t, "catmull_rom")
        assert got == pytest.approx(p)  # passes through every keyframe
    mid = film.interpolate(ts, pts, 1.0, "catmull_rom")
    assert mid != pytest.approx((5.0, 0.0, 2.0)) and 0 < mid[0] < 10  # smooth, not the straight line
    assert film.interpolate([0.0, 4.0], [(0.0, 0.0, 0.0), (8.0, 4.0, 0.0)], 1.0, "catmull_rom") == pytest.approx((2.0, 1.0, 0.0))
    with pytest.raises(ValueError):
        film.interpolate(ts, pts, 1.0, "cubic")


def test_path_runs_every_frame_and_restores_the_camera(model, cfg, audit):
    result, sheet = run(model, audit, "path", keyframes=KEYS, fps=2, series="orbit", width=320, height=180)
    assert result["status"] == "ok" and result["planned"] == 4 and result["frames"]["count"] == 4
    assert result["model_t"] == [0.0, 2.0] and result["stopped"] is None and result["unverified"] == []
    assert result["camera_restored"] is True and model.camera == {"position": "(1,2,3)", "target": "(0,0,0)"}
    assert result["frames"]["first"].endswith("0001.png") and result["frames"]["last"].endswith("0004.png")
    body = model.calls[1:-1]  # after the e3db_status read, before the camera restore
    assert [t for t, _ in body] == ["e3db_run_for", "e3db_view", "e3db_view_shot"] * 4
    assert all(a["seconds"] == 0.5 and a["mode"] == "Fast" for t, a in body if t == "e3db_run_for")
    views = [a for t, a in body if t == "e3db_view"]
    assert views[0] == {"position": "(2.5,5,10)", "target": "(0,0.25,0)"}  # frame 1 is at t = 0.5 of 2 (a quarter of the way)
    assert views[1] == {"position": "(5,5,10)", "target": "(0,0.5,0)"}  # frame 2 is at t = 1.0 (halfway)
    assert views[-1] == {"position": "(10,5,10)", "target": "(0,1,0)"}
    assert body[2][1] == {"width": 320, "height": 180, "savePath": "e3d-mcp\\shots\\orbit\\0001.png", "restore": "size"}
    assert sheet is not None and result["sheet"]["frames"] == 4


def test_path_warns_once_when_a_frame_view_restore_failed(model, audit):
    model.view_restore = {"ok": False, "size": "10x10", "nudged": True, "error": "still differs"}
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="orbit", width=320, height=180)
    notes = [w for w in result["warnings"] if "view not restored" in w]
    assert len(notes) == 1 and "4 frame(s)" in notes[0]


def test_path_has_no_restore_warning_when_view_restore_is_ok(model, audit):
    model.view_restore = {"ok": True, "size": "10x10", "nudged": False, "error": None}
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="orbit", width=320, height=180)
    assert not any("view not restored" in w for w in result.get("warnings", []))


def test_path_catmull_rom_moves_the_camera_off_the_straight_line(model, audit):
    keys = [{"t": 0, "position": "(0,0,0)", "target": [0, 0, 0]}, {"t": 2, "position": [10, 0, 0], "target": [0, 0, 0]},
            {"t": 4, "position": [10, 10, 0], "target": [0, 0, 0]}]
    result, _ = run(model, audit, "path", keyframes=keys, fps=1, series="s", interpolation="catmull_rom")
    assert result["interpolation"] == "catmull_rom" and result["frames"]["count"] == 4
    views = [a["position"] for t, a in model.calls if t == "e3db_view" and a["position"] != "(1,2,3)"]
    assert views[1] == "(10,0,0)" and views[3] == "(10,10,0)"
    assert views[0] != "(5,0,0)"


# ---- path: fps and size rules ----

@pytest.mark.parametrize("fps", [0, -1, 3, 5, 7, 24, 25, 30, 33, 64, True, "8", None, float("nan")])
def test_path_fps_rule(fps, model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", keyframes=KEYS, fps=fps, series="s")
    assert ei.value.code == "invalid_value"
    assert model.calls == []


@pytest.mark.parametrize("fps", [1, 2, 4, 8, 16, 32, 6.4])
def test_path_fps_rule_accepts_multiples_of_a_tick(fps):
    assert film.check_fps(fps) == pytest.approx(1.0 / fps)
    assert abs(film.check_fps(fps) / (1 / 32) - round(film.check_fps(fps) / (1 / 32))) < 1e-9


def test_path_at_most_600_frames(model, audit):
    ok_keys = [{"t": 0, "position": [0, 0, 0], "target": [1, 0, 0]}, {"t": 75, "position": [1, 0, 0], "target": [1, 0, 0]}]
    assert film.frame_count(film.check_keyframes(ok_keys), 8) == 600
    too_long = [ok_keys[0], {**ok_keys[1], "t": 75.125}]
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", keyframes=too_long, fps=8, series="s")
    assert ei.value.code == "invalid_value" and "600" in ei.value.message
    assert model.calls == []


def test_path_too_short_for_one_frame(model, audit):
    short = [KEYS[0], {**KEYS[1], "t": 0.1}]
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", keyframes=short, fps=1, series="s")
    assert ei.value.code == "invalid_value" and model.calls == []


@pytest.mark.parametrize("bad", [
    None, [], [KEYS[0]], "x", [KEYS[0], 3],
    [KEYS[0], {**KEYS[1], "t": 0}],  # not increasing
    [KEYS[0], {**KEYS[1], "t": -1}],
    [KEYS[0], {**KEYS[1], "t": True}],
    [KEYS[0], {**KEYS[1], "t": "2"}],
    [KEYS[0], {**KEYS[1], "position": [1, 2]}],
    [KEYS[0], {**KEYS[1], "position": [1, 2, "x"]}],
    [KEYS[0], {**KEYS[1], "target": None}],
    [KEYS[0], {**KEYS[1], "position": "(1,2)"}],
    [KEYS[0], {**KEYS[1], "roll": 3}],
    [KEYS[0], {"t": 2, "position": [0, 0, 0]}],
])
def test_path_refuses_bad_keyframes_before_any_call(bad, model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", keyframes=bad, fps=2, series="s")
    assert ei.value.code == "invalid_value" and model.calls == []


@pytest.mark.parametrize("kw", [{"series": None}, {"series": "../x"}, {"series": "a/b"}, {"interpolation": "cubic"},
                                {"width": 10}, {"height": 99999}])
def test_path_refuses_bad_series_size_and_interpolation(kw, model, audit):
    args = {"keyframes": KEYS, "fps": 2, "series": "s", **kw}
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", **args)
    assert ei.value.code == "invalid_value" and model.calls == []


PRE = {"ok": True, "size": "1440x1440", "pre_size": "1440x1440", "shot_size": "2048x2048", "auto": True,
       "window_client": "1600x900", "toggles": 0, "attempts": 1, "error": None}


def test_path_restores_after_batch(model, audit):
    model.view_restore = PRE
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="orbit")
    shots = [a for t, a in model.calls if t == "e3db_view_shot"]
    assert all(a["restore"] == "size" for a in shots)
    assert "preSize" not in shots[0] and all(a["preSize"] == "1440x1440" for a in shots[1:])
    assert model.names().count("e3db_view_restore") == 1
    assert model.names()[-2:] == ["e3db_view_restore", "e3db_view"]  # once, after the last frame, before the camera goes back
    assert model.calls[-2][1] == {"preSize": "1440x1440"}
    assert result["view_restore"]["ok"] is True and "warnings" not in result


def test_path_restores_after_an_error_and_warns_when_the_restore_is_not_ok(model, audit):
    model.view_restore = PRE
    model.restore_ok = False
    model.fail["e3db_run_for"] = ("app_not_responding", "busy")
    model.fail_after["e3db_run_for"] = 2
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="s")
    assert result["stopped"] == "error" and model.names().count("e3db_view_restore") == 1
    assert result["view_restore"]["ok"] is False
    assert len([w for w in result["warnings"] if "after the batch" in w]) == 1


def test_path_stops_cleanly_on_a_bridge_error_after_the_first_frame(model, audit):
    model.fail["e3db_run_for"] = ("app_not_responding", "busy")
    model.fail_after["e3db_run_for"] = 2
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="s")
    assert result["stopped"] == "error" and result["frames"]["count"] == 2 and result["error"]["code"] == "app_not_responding"
    assert result["camera_restored"] is True and model.camera == {"position": "(1,2,3)", "target": "(0,0,0)"}


def test_path_error_on_the_first_frame_raises_and_still_restores_the_camera(model, audit):
    model.fail["e3db_view_shot"] = ("app_not_responding", "no view")
    with pytest.raises(E3DError) as ei:
        run(model, audit, "path", keyframes=KEYS, fps=2, series="s")
    assert ei.value.code == "app_not_responding"
    assert model.camera == {"position": "(1,2,3)", "target": "(0,0,0)"}


def test_path_reports_a_run_step_that_missed_its_target(model, audit):
    model.run_offset = 0.5
    result, _ = run(model, audit, "path", keyframes=KEYS, fps=2, series="s")
    assert result["status"] == "unverified" and result["unverified"] == [1, 2, 3, 4]
    assert any("did not end" in w for w in result["warnings"])


def test_path_sheet_has_at_most_12_frames(model, audit):
    keys = [KEYS[0], {**KEYS[1], "t": 10}]
    result, sheet = run(model, audit, "path", keyframes=keys, fps=2, series="long")
    assert result["frames"]["count"] == 20 and result["sheet"]["frames"] == film.SHEET_MAX_FRAMES and sheet


# ---- guard, audit, wiring ----

def test_unknown_action_and_stray_arguments_are_refused(model, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "pause")
    assert ei.value.code == "invalid_value" and ei.value.did_you_mean == list(film.RECORD_ACTIONS)
    with pytest.raises(E3DError) as ei:
        run(model, audit, "stop", name="x")
    assert ei.value.code == "invalid_value" and "does not take name" in ei.value.message
    with pytest.raises(E3DError) as ei:
        run(model, audit, "start", name="x", fps=2)
    assert ei.value.code == "invalid_value"
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_record", {"action": "start", "nmae": "x"})
    assert ei.value.code == "unknown_argument" and "name" in ei.value.did_you_mean
    assert model.calls == []
    assert set(guard.MUTATION_ARGS["e3d_record"]) == {
        "action", "name", "keyframes", "fps", "series", "width", "height", "interpolation",
        "confirm", "raw", "usd", "timeout_s", "duration_s"}


def test_one_audit_line_per_call(model, cfg, audit):
    run(model, audit, "start", name="take")
    run(model, audit, "status")
    run(model, audit, "stop")
    run(model, audit, "path", keyframes=KEYS, fps=2, series="orbit")
    with pytest.raises(E3DError):
        run(model, audit, "start", name="a/b")
    lines = audit_lines(cfg)
    assert [(x["tool"], x["target"], x["outcome"]) for x in lines] == [
        ("e3d_record", "start:take", "ok"), ("e3d_record", "status", "read"), ("e3d_record", "stop", "ok"),
        ("e3d_record", "path:orbit", "ok"), ("e3d_record", "start:a/b", "refused")]
    assert lines[-1]["code"] == "invalid_value"


def test_observe_stays_read_only(model):
    assert "path" not in observe.ACTIONS and "start" not in observe.ACTIONS
    result = observe.record_status(model.upstream())
    assert result["recording"] is False and model.names() == ["e3db_record_status"]
    model.calls.clear()
    bad = FakeFilm(model.shots)
    bad.call = lambda tool, a: bridge_ok({"nope": 1})  # type: ignore[method-assign]
    with pytest.raises(E3DError) as ei:
        observe.record_status(bad.upstream())
    assert ei.value.code == "bridge_outdated"


def test_new_tools_are_required_features():
    for name in RECORD_TOOLS:
        assert name in bridge_mod.REQUIRED_FEATURES


# ---- bridge source ----

def _method_body(name: str) -> str:
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    start = text.index(f"public McpResult<string> {name}(")
    nxt = re.search(r"^\s*\[McpServerTool|^\s*// ----", text[start:], re.M)
    return text[start:start + nxt.start()] if nxt else text[start:]


def test_bridge_record_methods_run_on_the_ui_thread_and_catch_inside():
    for method in ("E3dbRecordStart", "E3dbRecordStop", "E3dbRecordStatus"):
        body = _method_body(method)
        assert "RunCaught(McpPermission." in body, method
        assert "Run(McpPermission" not in body.replace("RunCaught(McpPermission", ""), method
    assert "app.StartVideoRecording(path)" in _method_body("E3dbRecordStart")
    assert "app.StopVideoRecording()" in _method_body("E3dbRecordStop")


def test_bridge_start_refuses_before_it_starts():
    start = _method_body("E3dbRecordStart")
    assert start.index("ResolveRecordingPath(name)") < start.index("already running") < start.index("StartVideoRecording")
    resolve = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = resolve[resolve.index("static string ResolveRecordingPath("):]
    resolve = resolve[:resolve.index("static string NewShotPath")]
    assert "File.Exists(full)" in resolve and "never overwritten" in resolve and '"recordings"' in resolve and ".raw3d" in resolve
    assert resolve.index("File.Exists(full)") < resolve.index("CreateDirectory")


def test_bridge_stop_reads_the_file_back_as_a_zip():
    stop = _method_body("E3dbRecordStop")
    assert "ZipFile.OpenRead(path)" in stop and "Entries.Count" in stop
    assert stop.index("StopVideoRecording") < stop.index("ZipFile.OpenRead")
    for field in ("bytes", "is_zip", "entries", "model_t_start", "model_t_end"):
        assert field in stop, field


# ---- Omniverse connector and USD export ----

RAW = RECORDINGS + "\\take-1.raw3d"
USD = RECORDINGS + "\\take-1.usd"
OWN_USD = RECORDINGS + "\\take-1\\take-1.usd"  # default export: own folder, so its own Materials\\


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(film.time, "sleep", lambda s: None)


def test_capability_missing_is_an_error_code_with_a_hint():
    from service.errors import ERROR_CODES
    assert "capability_missing" in ERROR_CODES
    err = film.core.bridge_error("capability_missing: The feed needs the store sign-in.")
    assert err.code == "capability_missing" and err.hint and err.message == "The feed needs the store sign-in."


def test_connector_reports_version_and_is_a_read(model, cfg, audit):
    out, _ = run(model, audit, "connector")
    assert out["installed"] is False and out["version"] is None and model.names() == ["e3db_connector"]
    model.connector_installed = True
    out, _ = run(model, audit, "connector")
    assert out["installed"] is True and out["version"] == "2.1.0.0"
    assert [x["outcome"] for x in audit_lines(cfg)] == ["read", "read"]


def test_connector_reply_without_installed_is_bridge_outdated(model, audit):
    model.call = lambda tool, a: bridge_ok({"x": 1})  # type: ignore[method-assign]
    with pytest.raises(E3DError) as ei:
        run(model, audit, "connector")
    assert ei.value.code == "bridge_outdated"


def test_connector_install_idempotent(model, audit):
    model.connector_installed = True
    out, _ = run(model, audit, "connector_install", confirm=True)
    assert out["status"] == "already_installed" and out["called_install"] is False and out["version"] == "2.1.0.0"
    assert "e3db_connector_install" not in model.names()  # already_installed makes no install call
    model.connector_installed = False
    out, _ = run(model, audit, "connector_install", confirm=True)
    assert out["status"] == "ok" and out["installed"] is True and out["called_install"] is True
    assert model.names().count("e3db_connector_install") == 1
    again, _ = run(model, audit, "connector_install", confirm=True)
    assert again["status"] == "already_installed" and model.names().count("e3db_connector_install") == 1


def test_install_needs_confirm(model, cfg, audit):
    for kw in ({}, {"confirm": False}):
        out, _ = run(model, audit, "connector_install", **kw)
        assert out["status"] == "plan" and out["called_install"] is False and "confirm=true" in out["hint"]
        assert any("CanInstall" in line for line in out["plan"])
    assert "e3db_connector_install" not in model.names() and model.connector_installed is False
    assert [x["outcome"] for x in audit_lines(cfg)] == ["read", "read"]
    with pytest.raises(E3DError) as ei:
        run(model, audit, "connector_install", confirm="yes")
    assert ei.value.code == "invalid_value" and "e3db_connector_install" not in model.names()


@pytest.mark.parametrize("feed", ["signin", "cannot"])
def test_install_sign_in_is_capability_missing(feed, model, cfg, audit):
    model.feed = feed
    with pytest.raises(E3DError) as ei:
        run(model, audit, "connector_install", confirm=True)
    assert ei.value.code == "capability_missing" and "Nothing was installed" in ei.value.message and ei.value.hint
    assert audit_lines(cfg)[-1]["outcome"] == "refused" and audit_lines(cfg)[-1]["code"] == "capability_missing"


def test_install_started_but_not_resolving_is_unverified(model, audit, no_wait, monkeypatch):
    model.install_lands = False
    monkeypatch.setattr(film, "INSTALL_WAIT_S", 0.0)
    out, _ = run(model, audit, "connector_install", confirm=True)
    assert out["status"] == "unverified" and out["installed"] is False and out["problems"]


def test_connector_actions_refuse_stray_arguments(model, audit):
    for action, kw in (("connector", {"confirm": True}), ("connector_install", {"raw": RAW}), ("usd_export", {"confirm": True, "raw": RAW})):
        with pytest.raises(E3DError) as ei:
            run(model, audit, action, **kw)
        assert ei.value.code == "invalid_value"
    assert model.calls == []


def test_usd_export_no_connector(model, cfg, audit):
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=RAW)
    assert ei.value.code == "capability_missing" and "Nothing was written" in ei.value.message
    assert audit_lines(cfg)[-1]["outcome"] == "refused"


@pytest.mark.parametrize("raw, usd", [
    ("sub\\take-1.raw3d", None),                                          # relative path, not a bare name
    ("C:\\Users\\x\\Documents\\take-1.raw3d", None),                  # not in recordings
    ("C:\\Users\\x\\Documents\\e3d-mcp\\shots\\take-1.raw3d", None),   # a sibling folder
    (RECORDINGS + "\\..\\take-1.raw3d", None),                           # traversal
    ("C:\\Users\\x\\Documents\\e3d-mcp\\recordings", None),            # the folder itself
    (RECORDINGS + "\\take-1.zip", None),                                 # wrong extension
    (RAW, "C:\\Users\\x\\Documents\\out.usd"),                         # usd outside
    (RAW, RECORDINGS + "\\..\\x.usd"), (RAW, RECORDINGS + "\\x.usda"), (RAW, RECORDINGS + "\\x.raw3d"),
    (3, None), ("", None), (None, None), (RAW, 5),
])
def test_usd_export_paths_confined(raw, usd, model, cfg, audit):
    model.connector_installed = True
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=raw, usd=usd)
    assert ei.value.code == "invalid_value" and "Nothing was written" in ei.value.message
    assert model.calls == []
    assert audit_lines(cfg)[-1]["outcome"] == "refused"


@pytest.mark.parametrize("bad", [0, -1, 3601, True, "5"])
def test_usd_export_timeout_argument(bad, model, audit):
    model.connector_installed = True
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=RAW, timeout_s=bad)
    assert ei.value.code == "invalid_value" and model.calls == []


def test_usd_export_own_folder_and_forward_slashes(model, audit):
    model.connector_installed = True
    out, _ = run(model, audit, "usd_export", raw=RAW.replace("\\", "/"))
    assert out["usd"] == OWN_USD and out["raw"] == RAW
    assert model.calls[0] == ("e3db_export_usd", {"raw": RAW, "usd": OWN_USD})


@pytest.mark.parametrize("name", ["line-run-40s", "line-run-40s.raw3d", "LINE-RUN-40S.RAW3D"])
def test_usd_export_bare_name(name, model, audit):
    model.connector_installed = True
    out, _ = run(model, audit, "usd_export", raw=name)
    stem = name[:-len(".raw3d")] if name.lower().endswith(".raw3d") else name
    assert model.calls[0] == ("e3db_export_usd", {"raw": stem + ".raw3d", "usd": f"{stem}\\{stem}.usd"})
    assert out["raw"] == f"{RECORDINGS}\\{stem}.raw3d" and out["usd"] == f"{RECORDINGS}\\{stem}\\{stem}.usd"
    assert out["materials"] == f"{RECORDINGS}\\{stem}\\Materials"  # each export has its own Materials folder


def test_usd_export_bare_name_still_validated(model, audit):
    model.connector_installed = True
    for bad in ("a b", "bad*name", "..", "x..y"):
        with pytest.raises(E3DError) as ei:
            run(model, audit, "usd_export", raw=bad)
        assert ei.value.code == "invalid_value"
    assert model.calls == []


def _fake_pxr(monkeypatch, count: int = 42, fail: bool = False, samples=(), start: float = 0.0, end: float = 0.0,
              save_fails: bool = False, vis_samples=(), tcps: float = 24.0, fps: Optional[float] = None):
    """A stand-in ``pxr`` package (``pxr.Usd`` is a separate module, as in the real one) whose stage traverses ``count`` prims.

    ``samples`` are the times of an ``xformOp:translate`` attribute, ``vis_samples`` those of a ``visibility`` attribute.
    """
    import types

    state = types.SimpleNamespace(start=start, end=end, saves=0, fps=tcps if fps is None else fps)

    def attr(name, times):
        return types.SimpleNamespace(GetName=lambda: name, GetTimeSamples=lambda: list(times))

    def prims():
        for i in range(count):
            attrs = [attr("xformOp:translate", samples), attr("visibility", vis_samples)] if i == 0 else [attr("size", [99.0])]
            yield types.SimpleNamespace(GetAttributes=lambda attrs=attrs: attrs)

    class Layer:
        def Save(self):
            if save_fails:
                raise RuntimeError("read-only")
            state.saves += 1

    class Stage:
        @staticmethod
        def Open(path):
            if fail:
                raise RuntimeError("cannot open")
            return types.SimpleNamespace(
                Traverse=prims, GetRootLayer=Layer, GetTimeCodesPerSecond=lambda: tcps,
                GetFramesPerSecond=lambda: state.fps, SetFramesPerSecond=lambda v: setattr(state, "fps", v),
                GetStartTimeCode=lambda: state.start, GetEndTimeCode=lambda: state.end,
                SetStartTimeCode=lambda v: setattr(state, "start", v), SetEndTimeCode=lambda v: setattr(state, "end", v))

    mod = types.ModuleType("pxr")  # the bare package does not load Usd: only pxr.Usd by name works
    usd_mod = types.ModuleType("pxr.Usd")
    usd_mod.Stage = Stage
    monkeypatch.setitem(sys.modules, "pxr", mod)
    monkeypatch.setitem(sys.modules, "pxr.Usd", usd_mod)
    return state


def test_usd_export_readback(model, cfg, audit, monkeypatch):
    model.connector_installed = True
    _fake_pxr(monkeypatch, count=42)
    out, _ = run(model, audit, "usd_export", raw=RAW, usd=USD)
    assert out == {"status": "ok", "action": "usd_export", "raw": RAW, "usd": USD, "usd_bytes": 4096, "textures": 3,
                   "materials": RECORDINGS + "\\Materials", "prim_count": 42, "time_codes": [0.0, 0.0],
                   "time_codes_source": None, "time_codes_authored": False, "duration_s": 0.0, "frames_per_second": 24.0, "wall_ms": 1234}
    assert audit_lines(cfg)[-1]["target"] == "usd_export:take-1.raw3d" and audit_lines(cfg)[-1]["outcome"] == "ok"
    # An existing usd is never overwritten: the retry needs a new name.
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=RAW, usd=USD)
    assert ei.value.code == "invalid_value"


def test_usd_export_without_pxr_has_null_prim_count_and_a_warning(model, audit, monkeypatch):
    model.connector_installed = True
    monkeypatch.setitem(sys.modules, "pxr", None)  # `import pxr` raises ImportError
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["status"] == "ok" and out["prim_count"] is None and out["usd_bytes"] == 4096 and out["textures"] == 3
    assert out["time_codes"] is None and out["time_codes_authored"] is False
    assert out["time_codes_source"] is None and out["duration_s"] is None
    assert len(out["warnings"]) == 1 and "usd-core" in out["warnings"][0] and "omniverse" in out["warnings"][0]


def test_count_prims_imports_usd_submodule(monkeypatch):
    import types
    mod = types.ModuleType("pxr")  # like the real package: no `Usd` attribute until pxr.Usd is imported
    monkeypatch.setitem(sys.modules, "pxr", mod)
    _fake = _fake_pxr(monkeypatch, count=7)
    monkeypatch.delattr(sys.modules["pxr"], "Usd", raising=False)
    assert film.count_prims("x.usd") == (7, None)


def test_usd_export_unreadable_usd_is_a_null_count_not_a_failure(model, audit, monkeypatch):
    model.connector_installed = True
    _fake_pxr(monkeypatch, fail=True)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["status"] == "ok" and out["prim_count"] is None and "could not open" in out["warnings"][0]
    assert out["time_codes"] is None and out["time_codes_authored"] is False and len(out["warnings"]) == 1


def test_time_codes_authored(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 10, 40, 20], start=0.0, end=0.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [0.0, 40.0] and out["time_codes_authored"] is True and "warnings" not in out
    assert out["time_codes_source"] == "xform" and out["duration_s"] == round(40 / 24, 6)
    assert (state.start, state.end, state.saves) == (0.0, 40.0, 1)


def test_frames_per_second_follows_time_codes_per_second(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 40], start=0.0, end=0.0, tcps=24.0, fps=60.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["frames_per_second"] == 24.0 and out["time_codes_authored"] is True
    assert (state.fps, state.saves) == (24.0, 1)


def test_frames_per_second_fixed_even_when_range_is_set(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 40], start=5.0, end=30.0, tcps=24.0, fps=30.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [5.0, 30.0] and out["time_codes_authored"] is True and out["frames_per_second"] == 24.0
    assert (state.fps, state.saves) == (24.0, 1)


def test_frames_per_second_equal_is_left_alone(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 40], start=5.0, end=30.0, tcps=24.0, fps=24.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes_authored"] is False and out["frames_per_second"] == 24.0 and state.saves == 0


def test_time_codes_ignore_visibility(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[2, 10, 40], vis_samples=[0, 500], start=0.0, end=0.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [2.0, 40.0] and out["time_codes_source"] == "xform"
    assert (state.start, state.end) == (2.0, 40.0)


def test_time_codes_end_beyond_xform_max_is_pulled_in(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 40], vis_samples=[900], start=0.0, end=900.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [0.0, 40.0] and out["time_codes_authored"] is True and state.saves == 1


def test_time_codes_clamped_to_duration(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 20, 240], start=0.0, end=0.0, tcps=24.0)
    out, _ = run(model, audit, "usd_export", raw=RAW, duration_s=5)
    assert out["time_codes"] == [0.0, 120.0] and out["duration_s"] == 5.0 and out["time_codes_authored"] is True
    assert (state.start, state.end) == (0.0, 120.0)
    # a duration longer than the samples never extends the range
    _fake_pxr(monkeypatch, samples=[0, 20], start=0.0, end=0.0, tcps=24.0)
    out, _ = run(model, audit, "usd_export", raw=RAW, usd=RECORDINGS + "\\take-3.usd", duration_s=60)
    assert out["time_codes"] == [0.0, 20.0]


def test_usd_export_bad_duration_is_refused_before_any_call(model, audit):
    model.connector_installed = True
    for bad in (0, -1, True, "5", float("nan")):
        with pytest.raises(E3DError) as ei:
            run(model, audit, "usd_export", raw=RAW, duration_s=bad)
        assert ei.value.code == "invalid_value"
    assert model.calls == []


def test_time_codes_left_when_set(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[0, 40], start=5.0, end=30.0)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [5.0, 30.0] and out["time_codes_authored"] is False
    assert (state.start, state.end, state.saves) == (5.0, 30.0, 0)


def test_usd_export_without_samples_authors_nothing(model, audit, monkeypatch):
    model.connector_installed = True
    state = _fake_pxr(monkeypatch, samples=[])
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["time_codes"] == [0.0, 0.0] and out["time_codes_authored"] is False and state.saves == 0
    assert out["time_codes_source"] is None


def test_usd_export_unsaveable_range_is_a_warning(model, audit, monkeypatch):
    model.connector_installed = True
    _fake_pxr(monkeypatch, samples=[0, 40], save_fails=True)
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["status"] == "ok" and out["time_codes"] == [0.0, 0.0] and out["time_codes_authored"] is False
    assert "could not be saved" in out["warnings"][0]


def test_usd_export_empty_usd_is_unverified(model, audit, monkeypatch):
    model.connector_installed = True
    model.export_reply = {"usd_bytes": 0, "textures": 0, "wall_ms": 10}
    out, _ = run(model, audit, "usd_export", raw=RAW)
    assert out["status"] == "unverified" and out["problems"] and out["prim_count"] is None and out["textures"] == 0


def test_usd_export_short_reply_is_bridge_outdated(model, audit):
    model.connector_installed = True
    model.export_reply = {"wall_ms": 1}
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=RAW)
    assert ei.value.code == "bridge_outdated"


def test_export_timeout(model, cfg, audit):
    model.connector_installed = True
    out, _ = run(model, audit, "usd_export", raw=RAW)  # default wait
    assert model.timeouts["e3db_export_usd"]["read"] == 300.0
    model.hang.add("e3db_export_usd")
    with pytest.raises(E3DError) as ei:
        run(model, audit, "usd_export", raw=RAW, usd=RECORDINGS + "\\take-2.usd", timeout_s=7)
    assert model.timeouts["e3db_export_usd"]["read"] == 7.0
    assert ei.value.code == "app_not_responding" and "may still be running" in ei.value.hint
    assert audit_lines(cfg)[-1]["outcome"] == "refused"


# ---- bridge source: connector and export ----

def test_omniverse_tools_are_required_features_and_in_the_bridge():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    for name, method in (("e3db_connector", "E3dbConnector"), ("e3db_connector_install", "E3dbConnectorInstall"),
                         ("e3db_export_usd", "E3dbExportUsd")):
        assert name in bridge_mod.REQUIRED_FEATURES and f"public McpResult<string> {method}(" in text, name


def test_bridge_omniverse_methods_run_on_the_ui_thread_and_catch_inside():
    for method in ("E3dbConnector", "E3dbConnectorInstall", "E3dbExportUsd"):
        body = _method_body(method)
        assert "RunCaught(McpPermission." in body, method
        assert "Run(McpPermission" not in body.replace("RunCaught(McpPermission", ""), method


def test_bridge_connector_resolves_the_named_type():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    assert '"Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse"' in text
    assert "t != null" in _method_body("E3dbConnector") and "Version" in _method_body("E3dbConnector")


def test_bridge_install_is_idempotent_checks_can_install_then_installs_the_last_version():
    body = _method_body("E3dbConnectorInstall")
    order = ["already_installed", "AllVersionsFor(ConnectorPackage)", "LastOrDefault()", "GetPackageManager(null)", "CanInstall(last)", "Invoke(pm"]
    positions = [body.index(x) for x in order]
    assert positions == sorted(positions)
    assert body.index("already_installed") < body.index("GetPackageManager")  # no package call when installed
    assert "CapabilityMissing" in body and '"Emulate3D.NvidiaOmniverse"' in BRIDGE_SRC.read_text(encoding="utf-8")
    assert "Login" not in body  # it never signs in


def test_bridge_export_uses_the_connector_and_confines_the_paths():
    body = _method_body("E3dbExportUsd")
    assert "ResolveRecordingFile(raw" in body and "ResolveRecordingFile(usd" in body
    assert "Activator.CreateInstance(type, app)" in body and "new object[] { rawPath, usdPath, false }" in body
    assert body.index("ResolveRecordingFile(usd") < body.index("FindConnectorType()") < body.index("Invoke(exporter")
    assert "CapabilityMissing" in body
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = text[text.index("static string ResolveRecordingFile("):]
    resolve = resolve[:resolve.index("/// <summary>Unzip")]
    assert "Replace('/', '\\\\')" in resolve and '"recordings"' in resolve and "StartsWith(root" in resolve
    assert "already exists and is never overwritten" in resolve and "GetExtension(full)" in resolve
    unpack = text[text.index("static int UnpackTextures("):]
    assert r"^t\d+\.[A-Za-z0-9]+$" in unpack and "Materials" in body


def test_bridge_recording_file_resolves_relative_names_under_the_recordings_folder():
    text = BRIDGE_SRC.read_text(encoding="utf-8")
    resolve = text[text.index("static string ResolveRecordingFile("):]
    resolve = resolve[:resolve.index("/// <summary>Unzip")]
    # a bare name or relative path is combined with the recordings root before it is made absolute
    assert "Path.GetFullPath(Path.Combine(root, path.Replace('/', '\\\\')))" in resolve
    # containment rules are unchanged
    assert "StartsWith(root + Path.DirectorySeparatorChar" in resolve and "must be inside" in resolve
    assert "GetExtension(full)" in resolve and "already exists and is never overwritten" in resolve
    # the new file's folder is created, only after every check has passed
    create = "Directory.CreateDirectory(Path.GetDirectoryName(full))"
    assert "if (!mustExist) " + create in resolve
    assert resolve.index("already exists and is never overwritten") < resolve.index(create)
