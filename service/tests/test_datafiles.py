"""service.datafiles.resolve and Config.data_dir: the one place a file argument becomes a path."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import datafiles  # noqa: E402
from service.config import Config, default_data_dir  # noqa: E402
from service.errors import E3DError  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "views" / "sub").mkdir(parents=True)
    (data / "views" / "a.json").write_text("{}")
    (data / "views" / "sub" / "b.json").write_text("{}")
    (data / "parts").mkdir()
    (tmp_path / "secret.json").write_text("{}")
    return Config(data_dir=data)


def test_bare_name_and_relative_path_resolve_inside_the_subfolder(cfg):
    assert datafiles.resolve(cfg, "views", "a.json") == (cfg.data_dir / "views" / "a.json").resolve()
    assert datafiles.resolve(cfg, "views", "sub/b.json").name == "b.json"
    assert datafiles.resolve(cfg, "views", "sub\\b.json").name == "b.json"


def test_must_exist_false_allows_a_new_file_but_true_refuses_a_missing_one(cfg):
    p = datafiles.resolve(cfg, "views", "new.json", must_exist=False)
    assert p.parent == (cfg.data_dir / "views").resolve() and not p.exists()
    with pytest.raises(E3DError) as ei:
        datafiles.resolve(cfg, "views", "new.json")
    assert ei.value.code == "invalid_value"


@pytest.mark.parametrize("name", [
    "../secret.json", "..\\secret.json", "sub/../../../secret.json", "..", "a..json", "/etc/passwd", "\\windows\\x",
    "C:\\x.json", "c:x.json", "\\\\host\\share\\x.json", "", "   ", "a//b.json", "sub/", "x\x00.json", "x\n.json", None, 5,
])
def test_unsafe_names_are_refused_with_invalid_value(cfg, name):
    for must_exist in (True, False):
        with pytest.raises(E3DError) as ei:
            datafiles.resolve(cfg, "views", name, must_exist=must_exist)
        assert ei.value.code == "invalid_value"


def test_absolute_path_to_an_existing_file_is_refused_even_inside_the_folder(cfg):
    inside = str(cfg.data_dir / "views" / "a.json")
    with pytest.raises(E3DError) as ei:
        datafiles.resolve(cfg, "views", inside)
    assert ei.value.code == "invalid_value" and "absolute" in ei.value.message


def test_refusal_reads_nothing(cfg, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("filesystem touched")
    monkeypatch.setattr(Path, "resolve", boom)
    monkeypatch.setattr(Path, "is_file", boom)
    monkeypatch.setattr(Path, "read_bytes", boom)
    monkeypatch.setattr(Path, "read_text", boom)
    for name in ("../x", "/abs", "C:\\x", "a/../b"):
        with pytest.raises(E3DError):
            datafiles.resolve(cfg, "views", name)


def test_symlink_escaping_the_folder_is_refused(cfg, tmp_path):
    link = cfg.data_dir / "views" / "out.json"
    try:
        link.symlink_to(tmp_path / "secret.json")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(E3DError) as ei:
        datafiles.resolve(cfg, "views", "out.json")
    assert ei.value.code == "invalid_value" and "outside" in ei.value.message


def test_subfolders_are_separate_and_unknown_subfolder_is_a_programming_error(cfg):
    assert datafiles.resolve(cfg, "parts", "x.json", must_exist=False).parent.name == "parts"
    with pytest.raises(E3DError):
        datafiles.resolve(cfg, "parts", "a.json")  # a.json is in views/, not parts/
    with pytest.raises(ValueError):
        datafiles.resolve(cfg, "shots", "a.json")


# ---- Config.data_dir ----

def test_data_dir_env_override():
    assert Config.from_env({"E3D_DATA_DIR": "/srv/e3d"}, "linux").data_dir == Path("/srv/e3d")


def test_data_dir_default_is_home_e3d_mcp_off_windows():
    assert Config.from_env({}, "linux").data_dir == Path.home() / "e3d-mcp"
    assert default_data_dir({}, "darwin") == Path.home() / "e3d-mcp"


def test_data_dir_default_on_windows_is_documents_e3d_mcp():
    env = {"USERPROFILE": "C:\\Users\\op"}
    assert Config.from_env(env, "win32").data_dir == Path("C:\\Users\\op") / "Documents" / "e3d-mcp"
    assert default_data_dir({}, "win32") == Path.home() / "Documents" / "e3d-mcp"


def test_empty_data_dir_env_falls_back_to_default():
    assert Config.from_env({"E3D_DATA_DIR": ""}, "linux").data_dir == Path.home() / "e3d-mcp"
