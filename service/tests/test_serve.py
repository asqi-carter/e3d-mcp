"""serve(): streamable HTTP on a free port, optional bearer token, driven by ci/mcpcall.py."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Iterator, Optional

import httpx
import pytest

from service import __version__
from service.config import Config
from service.main import serve
from service.tests.fake_upstream import FakeUpstream
from service.upstream import Upstream

ROOT = Path(__file__).resolve().parents[2]
MCPCALL = ROOT / "ci" / "mcpcall.py"


class Running:
    """A serve() running in a background thread; ``stop()`` sets uvicorn ``should_exit``."""

    def __init__(self, token: Optional[str], tmp_path: Path) -> None:
        self.port = 0
        self.server = None
        self._ready = threading.Event()
        cfg = Config(bind="127.0.0.1", port=0, token=token, state_dir=tmp_path)
        up = Upstream("http://fake/mcp", client=FakeUpstream().client())
        self.error: Optional[BaseException] = None

        def on_ready(port: int) -> None:
            self.port = port
            self._ready.set()

        def run() -> None:
            try:
                serve(cfg, up, on_ready, on_server=lambda s: setattr(self, "server", s))
            except BaseException as exc:  # surfaced by wait()
                self.error = exc
                self._ready.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert self._ready.wait(20), "server did not become ready"
        assert self.error is None, self.error

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(20)
        assert not self.thread.is_alive()


@pytest.fixture
def start(tmp_path) -> Iterator:
    running = []

    def _start(token: Optional[str] = None) -> Running:
        r = Running(token, tmp_path)
        running.append(r)
        return r

    yield _start
    for r in running:
        r.stop()


def mcpcall(url: str, token: Optional[str] = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "E3D_TOKEN"}
    env["E3D_MCP_URL"] = url
    if token is not None:
        env["E3D_TOKEN"] = token
    return subprocess.run(
        [sys.executable, str(MCPCALL), "e3d_health", "{}"],
        env=env, capture_output=True, text=True, timeout=60,
    )


def test_serve_without_token(start):
    r = start()
    assert r.port > 0
    proc = mcpcall(r.url)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["service_version"] == __version__


def test_localhost_host_header_accepted(start):
    r = start()
    proc = mcpcall(f"http://localhost:{r.port}/mcp")
    assert proc.returncode == 0, proc.stderr


def test_foreign_host_header_rejected(start):
    r = start()
    resp = httpx.post(r.url, json={}, headers={"Host": "evil.example:80"})
    assert resp.status_code == 421


def test_serve_with_token(start):
    r = start("s3cret")
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    headers = {"Accept": "application/json, text/event-stream"}
    assert httpx.post(r.url, json=body, headers=headers).status_code == 401
    bad = dict(headers, Authorization="Bearer wrong")
    assert httpx.post(r.url, json=body, headers=bad).status_code == 401
    basic = dict(headers, Authorization="Basic s3cret")
    assert httpx.post(r.url, json=body, headers=basic).status_code == 401

    assert mcpcall(r.url).returncode == 1  # no token: transport failure (HTTP 401)
    proc = mcpcall(r.url, "s3cret")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["service_version"] == __version__


def test_middleware_strips_authorization_before_app():
    import asyncio

    from service.main import BearerAuthMiddleware

    seen = {}

    async def inner(scope, receive, send):
        seen["headers"] = scope["headers"]

    async def noop(*a):
        return None

    mw = BearerAuthMiddleware(inner, "tok")
    scope = {"type": "http", "headers": [(b"authorization", b"Bearer tok"), (b"x-a", b"1")]}
    asyncio.run(mw(scope, noop, noop))
    assert seen["headers"] == [(b"x-a", b"1")]
