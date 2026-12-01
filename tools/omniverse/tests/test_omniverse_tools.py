"""Tests of tools/omniverse (run by ``make omniverse-test`` in the usd-core venv).

``pxr`` is imported plainly: if usd-core is missing these tests FAIL, they never skip.
"""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import dress  # noqa: E402
import render  # noqa: E402
import unpack_textures  # noqa: E402
from pxr import Sdf, Usd, UsdGeom  # noqa: E402  (a missing pxr is a collection error: a failure)


def test_pxr_is_importable():
    import pxr  # noqa: F401  (fails, never skips, without usd-core)

    assert Usd.GetVersion()


# ---- fixtures ----

@pytest.fixture
def export_usd(tmp_path: Path) -> Path:
    """A small export: Y-up, a moving box (time samples 3..9) and a floor, no authored time range."""
    path = tmp_path / "export.usd"
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.Xform.Define(stage, "/World")
    box = UsdGeom.Cube.Define(stage, "/World/Box1")
    op = UsdGeom.Xformable(box).AddTranslateOp()
    for t in (3, 6, 9):
        op.Set((float(t), 0.0, 0.0), t)
    UsdGeom.Cube.Define(stage, "/World/Floor")
    UsdGeom.Cube.Define(stage, "/World/FloorTrim")
    stage.GetRootLayer().Save()
    return path


# ---- dress ----

def test_dress_layer(tmp_path: Path, export_usd: Path):
    film = tmp_path / "out" / "film.usda"
    info = dress.dress(export_usd, film, dress.parse_camera("0,5,10;0,0,0"))
    assert info["sublayer"] == "../export.usd"
    stage = Usd.Stage.Open(str(film))
    assert list(stage.GetRootLayer().subLayerPaths) == ["../export.usd"]
    assert stage.GetPrimAtPath("/World/Box1").IsValid()  # composed from the sublayer
    assert stage.GetPrimAtPath(dress.DOME_PATH).GetTypeName() == "DomeLight"
    assert stage.GetPrimAtPath(dress.KEY_PATH).GetTypeName() == "DistantLight"
    cam = stage.GetPrimAtPath(dress.CAMERA_PATH)
    assert cam.GetTypeName() == "Camera"
    pos = UsdGeom.Xformable(cam).ComputeLocalToWorldTransform(0).ExtractTranslation()
    assert tuple(round(c, 6) for c in pos) == (0.0, 5.0, 10.0)
    # The camera looks down its -Z axis at the target (0,0,0): that axis points from (0,5,10) toward the origin.
    look = -UsdGeom.Xformable(cam).ComputeLocalToWorldTransform(0).TransformDir((0, 0, 1))
    assert look[2] < 0 and look[1] < 0 and abs(look[0]) < 1e-9
    # The export itself is untouched.
    assert Sdf.Layer.FindOrOpen(str(export_usd)).GetPrimAtPath("/Film") is None


def test_dress_z_up_camera_has_no_roll(tmp_path: Path):
    path = tmp_path / "z.usd"
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.Xform.Define(stage, "/World")
    stage.GetRootLayer().Save()
    film = tmp_path / "film.usda"
    dress.dress(path, film, dress.parse_camera("10,0,2;0,0,2"))
    film_stage = Usd.Stage.Open(str(film))  # keep the stage alive while the prim is used
    cam = film_stage.GetPrimAtPath(dress.CAMERA_PATH)
    m = UsdGeom.Xformable(cam).ComputeLocalToWorldTransform(0)
    up = m.TransformDir((0, 1, 0))  # the camera's up must be world +Z
    assert up[2] == pytest.approx(1.0)


def test_dress_time_range(tmp_path: Path, export_usd: Path):
    film = tmp_path / "film.usda"
    info = dress.dress(export_usd, film, dress.parse_camera("0,5,10;0,0,0"))
    assert info["time_range"] == [3.0, 9.0]
    stage = Usd.Stage.Open(str(film))
    assert (stage.GetStartTimeCode(), stage.GetEndTimeCode()) == (3.0, 9.0)


def test_dress_time_range_authored_wins_and_fps_is_copied(tmp_path: Path, export_usd: Path):
    layer = Sdf.Layer.FindOrOpen(str(export_usd))
    layer.startTimeCode, layer.endTimeCode, layer.timeCodesPerSecond = 0, 62, 25
    layer.Save()
    film = tmp_path / "film.usda"
    dress.dress(export_usd, film, dress.parse_camera("0,5,10;0,0,0"))
    stage = Usd.Stage.Open(str(film))
    assert (stage.GetStartTimeCode(), stage.GetEndTimeCode(), stage.GetTimeCodesPerSecond()) == (0.0, 62.0, 25.0)


def test_dress_deactivate_prefix(tmp_path: Path, export_usd: Path):
    film = tmp_path / "film.usda"
    info = dress.dress(export_usd, film, dress.parse_camera("0,5,10;0,0,0"), deactivate="Floor")
    assert sorted(info["deactivated"]) == ["/World/Floor", "/World/FloorTrim"]
    stage = Usd.Stage.Open(str(film))
    assert not stage.GetPrimAtPath("/World/Floor").IsActive()
    assert stage.GetPrimAtPath("/World/Box1").IsActive()


@pytest.mark.parametrize("text", ["", "1,2,3", "1,2;3,4,5", "a,b,c;1,2,3", "1,2,3;1,2,3", "1,2,3;4,5,6;7,8,9", "nan,0,0;1,1,1"])
def test_dress_bad_camera(text):
    with pytest.raises(ValueError):
        dress.parse_camera(text)


def test_dress_cli_refuses_to_overwrite_and_missing_export(tmp_path: Path, export_usd: Path, capsys):
    film = tmp_path / "film.usda"
    assert dress.main([str(export_usd), str(film), "--camera", "0,5,10;0,0,0"]) == 0
    with pytest.raises(SystemExit) as e:
        dress.main([str(export_usd), str(film), "--camera", "0,5,10;0,0,0"])
    assert e.value.code == 2
    assert dress.main([str(tmp_path / "none.usd"), str(tmp_path / "f2.usda"), "--camera", "0,5,10;0,0,0"]) == 1


# ---- unpack_textures ----

def _raw3d(path: Path, entries: dict) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_unpack_textures_only_tN(tmp_path: Path):
    raw = _raw3d(tmp_path / "take.raw3d", {
        "Model.xml": "<m/>", "v0.dat": b"v", "i0.dat": b"i", "t0.jpg": b"jpg0", "t12.png": b"png12",
        "texture1.png": b"no", "t.png": b"no", "t1": b"no", "t1.png.bak": b"no", "sub/t3.png": b"no", "../t4.png": b"no",
        "T5.png": b"no", "t6.": b"no"})
    out = tmp_path / "Materials"
    assert unpack_textures.unpack_textures(raw, out) == ["t0.jpg", "t12.png"]
    assert sorted(p.name for p in out.iterdir()) == ["t0.jpg", "t12.png"]
    assert (out / "t12.png").read_bytes() == b"png12"
    assert not (tmp_path / "t4.png").exists()
    # A second run changes nothing and still reports both.
    assert unpack_textures.unpack_textures(raw, out) == ["t0.jpg", "t12.png"]


def test_unpack_textures_no_textures_makes_no_folder(tmp_path: Path):
    raw = _raw3d(tmp_path / "x.raw3d", {"Model.xml": "<m/>"})
    assert unpack_textures.unpack_textures(raw, tmp_path / "Materials") == []
    assert not (tmp_path / "Materials").exists()


def test_unpack_textures_refuses_a_different_existing_file(tmp_path: Path):
    raw = _raw3d(tmp_path / "x.raw3d", {"t0.png": b"new-data"})
    out = tmp_path / "Materials"
    out.mkdir()
    (out / "t0.png").write_bytes(b"old")
    with pytest.raises(FileExistsError):
        unpack_textures.unpack_textures(raw, out)
    assert (out / "t0.png").read_bytes() == b"old"
    assert unpack_textures.unpack_textures(raw, out, force=True) == ["t0.png"]


def test_unpack_textures_cli_default_folder_is_beside_the_raw(tmp_path: Path, capsys):
    raw = _raw3d(tmp_path / "x.raw3d", {"t1.png": b"p"})
    assert unpack_textures.main([str(raw)]) == 0
    assert (tmp_path / "Materials" / "t1.png").is_file()
    assert "1 texture(s)" in capsys.readouterr().out


# ---- render ----

@pytest.fixture
def stage_file(tmp_path: Path) -> Path:
    p = tmp_path / "film.usda"
    p.write_text("#usda 1.0\n")
    return p


def _argv(stage: Path, tmp_path: Path, **over):
    a = {"--camera": "/Film/Camera", "--frames": "0-62", "--spp": "64", "--size": "1280x720", "--out": str(tmp_path / "frames")}
    a.update(over)
    return [str(stage)] + [x for k, v in a.items() if v is not None for x in (k, v)]


def test_render_dry_run_plan(stage_file: Path, tmp_path: Path):
    """--dry-run prints the plan and works with Kit made unimportable."""
    code = (
        "import sys; sys.modules['omni'] = None; sys.modules['carb'] = None; "
        f"sys.path.insert(0, {str(TOOLS)!r}); import render; "
        "sys.exit(render.main(sys.argv[1:]))")
    argv = _argv(stage_file, tmp_path, **{"--mp4": str(tmp_path / "film.mp4")}) + ["--dry-run"]
    done = subprocess.run([sys.executable, "-c", code] + argv, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    plan = json.loads(done.stdout)
    assert plan["dry_run"] is True and plan["camera"] == "/Film/Camera"
    assert plan["frames"] == [0, 62] and plan["frame_count"] == 63 and plan["spp"] == 64 and plan["size"] == [1280, 720]
    assert plan["files"][0].endswith("frame_0000.png") and plan["files"][1].endswith("frame_0062.png")
    assert plan["ffmpeg"][0] == "ffmpeg" and plan["ffmpeg"][-1] == str(tmp_path / "film.mp4")
    assert not (tmp_path / "frames").exists()  # a dry run writes nothing


def test_render_dry_run_does_not_call_kit(stage_file: Path, tmp_path: Path, monkeypatch, capsys):
    def boom(plan):
        raise AssertionError("Kit must not run on --dry-run")

    monkeypatch.setattr(render, "render_with_kit", boom)
    assert render.main(_argv(stage_file, tmp_path) + ["--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["mp4"] is None


def test_render_module_imports_no_kit_at_top_level():
    import ast

    tree = ast.parse((TOOLS / "render.py").read_text())
    top = {n.names[0].name.split(".")[0] for n in tree.body if isinstance(n, ast.Import)}
    top |= {n.module.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom) and n.module}
    assert not top & {"omni", "carb", "pxr", "isaacsim"}


@pytest.mark.parametrize("over", [
    {"--frames": "5-2"}, {"--frames": "a-b"}, {"--frames": "-3"}, {"--frames": ""},
    {"--size": "0x720"}, {"--size": "1280"}, {"--size": "axb"}, {"--size": "99999x10"},
    {"--spp": "0"}, {"--spp": "-1"}, {"--spp": "x"}, {"--spp": "99999999"},
    {"--camera": "Film/Camera"}, {"--camera": "/Film/"}, {"--camera": "/Film//Camera"},
    {"--mp4": "film.avi"},
])
def test_render_bad_args(over, stage_file: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(render, "render_with_kit", lambda plan: pytest.fail("Kit ran after a bad argument"))
    with pytest.raises(SystemExit) as e:
        render.main(_argv(stage_file, tmp_path, **over))
    assert e.value.code == 2


@pytest.mark.parametrize("drop", ["--camera", "--frames", "--spp", "--size", "--out"])
def test_render_missing_required_argument(drop, stage_file: Path, tmp_path: Path):
    with pytest.raises(SystemExit) as e:
        render.main(_argv(stage_file, tmp_path, **{drop: None}))
    assert e.value.code == 2


def test_render_missing_stage(tmp_path: Path):
    with pytest.raises(SystemExit) as e:
        render.main(_argv(tmp_path / "none.usda", tmp_path))
    assert e.value.code == 2


def test_render_single_frame_and_real_run_failure_is_one_line(stage_file: Path, tmp_path: Path, monkeypatch, capsys):
    assert render.parse_frames("7") == (7, 7)
    monkeypatch.setattr(render, "render_with_kit", lambda plan: (_ for _ in ()).throw(ImportError("No module named 'omni'")))
    assert render.main(_argv(stage_file, tmp_path)) == 1
    assert "error: ImportError" in capsys.readouterr().err


# ---- the service's USD read-back (service/film.py) against a real stage ----

@pytest.fixture(scope="module")
def film():
    """``service.film`` with a stand-in ``httpx`` (the usd-core venv does not carry the service's dependencies)."""
    import types

    sys.modules.setdefault("httpx", types.ModuleType("httpx"))
    sys.path.insert(0, str(TOOLS.parents[1]))
    from service import film as film_mod
    return film_mod


def _sampled_usda(path: Path, start: float, end: float, samples=range(0, 41, 8)) -> Path:
    """A usda with a moving cube sampled at ``samples`` and the given (possibly equal) time range."""
    stage = Usd.Stage.CreateNew(str(path))
    op = UsdGeom.Xformable(UsdGeom.Cube.Define(stage, "/World/Box")).AddTranslateOp()
    for t in samples:
        op.Set((float(t), 0.0, 0.0), t)
    stage.SetStartTimeCode(start)
    stage.SetEndTimeCode(end)
    stage.GetRootLayer().Save()
    return path


def stage_tcps(path: Path) -> float:
    """The stage's timeCodesPerSecond."""
    return Usd.Stage.Open(str(path)).GetTimeCodesPerSecond()


def test_film_authors_the_time_range_from_the_samples(film, tmp_path: Path):
    usda = _sampled_usda(tmp_path / "export.usda", 0, 0)  # samples 0..40, start == end == 0
    first = film.author_time_codes(str(usda))
    assert tuple(first)[:3] == ([0.0, 40.0], True, None)
    assert first.source == "xform" and first.duration_s == round(40 / stage_tcps(usda), 6)
    stage = Usd.Stage.Open(str(usda))
    assert (stage.GetStartTimeCode(), stage.GetEndTimeCode()) == (0.0, 40.0)
    assert tuple(film.author_time_codes(str(usda)))[:3] == ([0.0, 40.0], False, None)  # set now: left alone


def test_film_leaves_a_set_range_and_a_static_stage_alone(film, tmp_path: Path):
    usda = _sampled_usda(tmp_path / "set.usda", 2, 30)
    before = usda.read_text()
    assert tuple(film.author_time_codes(str(usda)))[:3] == ([2.0, 30.0], False, None)
    assert usda.read_text() == before
    static = _sampled_usda(tmp_path / "static.usda", 0, 0, samples=())
    assert tuple(film.author_time_codes(str(static)))[:3] == ([0.0, 0.0], False, None)


def test_film_reads_prims_with_the_bare_pxr_package(film, tmp_path: Path):
    # `import pxr` alone does not load pxr.Usd; the service must import it by name
    usda = _sampled_usda(tmp_path / "export.usda", 0, 0)
    assert film.count_prims(str(usda)) == (2, None)  # /World and /World/Box
