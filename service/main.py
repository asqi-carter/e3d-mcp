"""Console entry point for the e3d-mcp service."""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import sys
from typing import Any, Callable, List, Mapping, Optional, Tuple

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings

from service import mcp_app
from service.config import Config
from service.upstream import Upstream

EXIT_REFUSED = 3


def is_loopback(host: str) -> bool:
    """Return True if ``host`` is a loopback address or the name ``localhost``."""
    h = host.strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def refusal_reason(config: Config) -> Optional[str]:
    """Return a one-line reason to refuse startup, or None if startup is allowed."""
    if not is_loopback(config.bind) and not config.token:
        return (
            f"refusing to start: E3D_BIND={config.bind} is not loopback "
            "and E3D_TOKEN is not set"
        )
    return None


def transport_security(bind: str) -> TransportSecuritySettings:
    """Return FastMCP DNS-rebinding settings for ``bind``.

    A loopback bind accepts Host ``127.0.0.1:<port>``, ``localhost:<port>`` and ``[::1]:<port>`` (any
    port, so port 0 works) from loopback origins only. A non-loopback bind always has a token (see
    :func:`refusal_reason`), which a rebinding page cannot supply, so Host checking is off there.
    """
    if not is_loopback(bind):
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    names = ["127.0.0.1", "localhost", "[::1]"]
    hosts = [n for name in names for n in (name, f"{name}:*")]
    origins = [f"http://{n}:*" for n in names] + [f"https://{n}:*" for n in names]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


class BearerAuthMiddleware:
    """Pure-ASGI middleware: 401 unless ``Authorization: Bearer <token>`` matches.

    The token is compared with :func:`hmac.compare_digest`. The ``Authorization`` header is removed
    before the request reaches the wrapped app, so it is never forwarded to MCP.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    def _authorized(self, value: Optional[bytes]) -> bool:
        if value is None:
            return False
        scheme, _, presented = value.partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        return hmac.compare_digest(presented.strip(), self._token)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        auth: Optional[bytes] = None
        headers: List[Tuple[bytes, bytes]] = []
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth = value
            else:
                headers.append((key, value))
        if not self._authorized(auth):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = json.dumps({"error": "unauthorized"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(dict(scope, headers=headers), receive, send)


class _Server(uvicorn.Server):
    """uvicorn server that reports the bound port once it is listening."""

    def __init__(self, config: uvicorn.Config, ready: Optional[Callable[[int], None]]) -> None:
        super().__init__(config)
        self._ready = ready

    async def startup(self, sockets: Optional[list] = None) -> None:  # type: ignore[override]
        await super().startup(sockets=sockets)
        if self.started and self._ready is not None:
            self._ready(self.servers[0].sockets[0].getsockname()[1])


def serve(
    config: Config,
    upstream: Optional[Upstream] = None,
    ready: Optional[Callable[[int], None]] = None,
    *,
    on_server: Optional[Callable[[uvicorn.Server], None]] = None,
) -> None:
    """Serve the MCP app over streamable HTTP at ``/mcp`` on ``config.bind``:``config.port``.

    ``ready(port)`` is called once the socket is listening (port 0 picks a free port, reported
    there). ``on_server`` receives the uvicorn server before it starts, so callers can set
    ``should_exit``. With ``config.token`` set every request needs ``Authorization: Bearer <token>``.
    Blocks until the server exits.
    """
    app = mcp_app.build_app(config, upstream)
    app.settings.transport_security = transport_security(config.bind)
    asgi: Any = app.streamable_http_app()
    if config.token:
        asgi = BearerAuthMiddleware(asgi, config.token)
    server = _Server(
        uvicorn.Config(asgi, host=config.bind, port=config.port, log_level="warning", lifespan="on"),
        ready,
    )
    if on_server is not None:
        on_server(server)
    asyncio.run(server.serve())


def _default_serve(config: Config) -> None:
    """Call the module-level :func:`serve` (looked up lazily; ``main``'s parameter shadows it)."""
    serve(config)


def main(
    env: Optional[Mapping[str, str]] = None,
    serve: Optional[Callable[[Config], None]] = None,
) -> int:
    """Load config, enforce the bind/token policy, then serve.

    Returns 0 on success and exits the process with code 3 (one-line reason on
    stderr) when the bind is not loopback and no token is set.
    """
    try:
        config = Config.from_env(env)
    except ValueError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_REFUSED)
    reason = refusal_reason(config)
    if reason:
        print(reason, file=sys.stderr)
        raise SystemExit(EXIT_REFUSED)
    (serve or _default_serve)(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
