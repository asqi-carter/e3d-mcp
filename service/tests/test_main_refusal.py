"""Startup refusal matrix. No sockets are opened: serve is always stubbed."""
from pathlib import Path

import pytest

from service.config import Config
from service.main import EXIT_REFUSED, is_loopback, main


def run(env):
    served = []
    rc = main(env, serve=served.append)
    return rc, served


def test_config_defaults():
    c = Config.from_env({}, platform="linux")
    assert c.upstream_url == "http://127.0.0.1:9080/mcp"
    assert c.bind == "127.0.0.1"
    assert c.port == 8786
    assert c.token is None
    assert c.state_dir == Path.home() / ".e3d-mcp"


def test_config_windows_state_dir():
    c = Config.from_env({"LOCALAPPDATA": r"C:\Users\x\AppData\Local"}, platform="win32")
    assert c.state_dir == Path(r"C:\Users\x\AppData\Local") / "e3d-mcp"


def test_config_overrides():
    c = Config.from_env(
        {
            "E3D_UPSTREAM_URL": "http://h:1/mcp",
            "E3D_BIND": "0.0.0.0",
            "E3D_PORT": "9000",
            "E3D_TOKEN": "t",
            "E3D_STATE_DIR": "/tmp/s",
        }
    )
    assert (c.upstream_url, c.bind, c.port, c.token) == ("http://h:1/mcp", "0.0.0.0", 9000, "t")
    assert c.state_dir == Path("/tmp/s")


def test_loopback_no_token_starts():
    rc, served = run({})
    assert rc == 0 and len(served) == 1


@pytest.mark.parametrize("bind", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
def test_loopback_variants_start_without_token(bind):
    rc, served = run({"E3D_BIND": bind})
    assert rc == 0 and served


@pytest.mark.parametrize("bind", ["0.0.0.0", "192.0.2.15", "::", "myhost.lan"])
def test_lan_no_token_refused(bind, capsys):
    with pytest.raises(SystemExit) as ei:
        main({"E3D_BIND": bind}, serve=lambda c: pytest.fail("must not serve"))
    assert ei.value.code == EXIT_REFUSED == 3
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert "E3D_TOKEN" in err


def test_empty_token_counts_as_unset(capsys):
    with pytest.raises(SystemExit) as ei:
        main({"E3D_BIND": "0.0.0.0", "E3D_TOKEN": ""}, serve=lambda c: None)
    assert ei.value.code == 3


def test_lan_with_token_starts():
    rc, served = run({"E3D_BIND": "0.0.0.0", "E3D_TOKEN": "secret"})
    assert rc == 0 and served[0].token == "secret"


def test_bad_port_refused(capsys):
    with pytest.raises(SystemExit) as ei:
        main({"E3D_PORT": "abc"}, serve=lambda c: None)
    assert ei.value.code == 3
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_is_loopback():
    assert is_loopback("127.0.0.1") and not is_loopback("0.0.0.0")


def test_main_defaults_to_serve(monkeypatch):
    import service.main as m

    seen = []
    monkeypatch.setattr(m, "serve", lambda config, *a, **k: seen.append(config))
    assert m.main({"E3D_PORT": "0"}) == 0
    assert seen and seen[0].port == 0


def test_refusal_never_reaches_default_serve(monkeypatch):
    import service.main as m

    monkeypatch.setattr(m, "serve", lambda *a, **k: pytest.fail("must not serve"))
    with pytest.raises(SystemExit) as ei:
        m.main({"E3D_BIND": "0.0.0.0"})
    assert ei.value.code == EXIT_REFUSED
