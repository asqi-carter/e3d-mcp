#!/usr/bin/env python3
"""Minimal streamable-HTTP MCP client for the e3d-mcp service (stdlib only).

Usage: ``mcpcall.py [--timeout S] <tool> [<json-args>]``. ``--timeout S`` (seconds, a positive number) is the client
timeout for each HTTP request; without it ``E3D_MCP_TIMEOUT_S`` is used, else 1800. A bad value is a usage error (exit 2).
A timeout is reported as an exit 1 error that names the seconds and the ``--timeout`` flag. ``<json-args>`` is a JSON object, ``@path`` (read the
JSON from a file, which avoids PowerShell quote stripping) or ``-`` (read it from stdin). The result
JSON is printed on stdout: the tool's ``structuredContent`` if present, else its text parsed as JSON,
else ``{"text": ...}``. Exit codes: 0 call answered (a typed refusal is still an answer), 1 transport
or protocol failure, 2 usage error. Override the endpoint with ``E3D_MCP_URL``. When ``E3D_TOKEN`` is set it is sent as
``Authorization: Bearer $E3D_TOKEN``.
"""
from __future__ import annotations

import json
import os
import math
import socket
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_URL = "http://127.0.0.1:8786/mcp"
PROTOCOL_VERSION = "2025-06-18"
TIMEOUT_S = 1800.0
TIMEOUT_ENV = "E3D_MCP_TIMEOUT_S"


def parse_timeout(raw: str, source: str) -> float:
    """Parse a timeout in seconds; raise ``ValueError`` naming ``source`` unless it is a finite number > 0."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"bad timeout {raw!r} from {source}: expected a positive number of seconds") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"bad timeout {raw!r} from {source}: expected a positive number of seconds")
    return value


def _fmt_s(seconds: float) -> str:
    return f"{seconds:g}"


class McpCallError(Exception):
    """Transport or protocol failure talking to the MCP endpoint."""


def _parse_body(body: str, content_type: str) -> List[Dict[str, Any]]:
    """Return the JSON-RPC messages in a response body (plain JSON or an SSE stream)."""
    if "text/event-stream" in content_type:
        messages: List[Dict[str, Any]] = []
        data: List[str] = []
        for line in body.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                try:
                    messages.append(json.loads("\n".join(data)))
                except ValueError:
                    pass
                data = []
        return messages
    if not body.strip():
        return []
    parsed = json.loads(body)
    return parsed if isinstance(parsed, list) else [parsed]


class Client:
    """One MCP session: ``initialize`` once, then ``tools/call``."""

    def __init__(self, url: str = DEFAULT_URL, timeout_s: float = TIMEOUT_S) -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.session_id: Optional[str] = None
        self._next_id = 0

    def _post(self, payload: Dict[str, Any]) -> urllib.request.addinfourl:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        token = os.environ.get("E3D_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            return urllib.request.urlopen(req, timeout=self.timeout_s)
        except urllib.error.HTTPError as exc:
            raise McpCallError(f"HTTP {exc.code} from {self.url}: {exc.read().decode('utf-8', 'replace')[:300]}") from exc
        except (urllib.error.URLError, OSError) as exc:
            if isinstance(exc, socket.timeout) or isinstance(getattr(exc, "reason", None), socket.timeout):
                raise self._timeout_error() from exc
            raise McpCallError(f"cannot reach {self.url}: {exc}") from exc

    def _timeout_error(self) -> McpCallError:
        return McpCallError(f"timed out after {_fmt_s(self.timeout_s)} s waiting for {self.url}; "
                            f"raise it with --timeout S (or {TIMEOUT_ENV})")

    def _rpc(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        resp = self._post({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            with resp:
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid
                body = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("content-type", "")
        except socket.timeout as exc:
            raise self._timeout_error() from exc
        try:
            messages = _parse_body(body, ctype)
        except ValueError as exc:
            raise McpCallError(f"unparseable {method} response") from exc
        for msg in messages:
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    raise McpCallError(f"{method} failed: {json.dumps(msg['error'])}")
                return msg.get("result") or {}
        raise McpCallError(f"no response to {method}")

    def initialize(self) -> None:
        """Run the initialize handshake and send ``notifications/initialized``."""
        self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                 "clientInfo": {"name": "e3d-ci-mcpcall", "version": "0"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}).close()

    def call_tool(self, tool: str, args: Dict[str, Any]) -> Any:
        """Call ``tool`` and return its result as JSON-compatible data."""
        result = self._rpc("tools/call", {"name": tool, "arguments": args})
        if isinstance(result.get("structuredContent"), dict):
            out = result["structuredContent"]
            # FastMCP wraps non-object returns as {"result": ...}
            return out["result"] if set(out) == {"result"} else out
        text = "".join(b.get("text", "") for b in result.get("content") or []
                       if isinstance(b, dict) and b.get("type") == "text")
        try:
            return json.loads(text)
        except ValueError:
            out = {"text": text}
            if result.get("isError"):
                out["isError"] = True
            return out


def _load_args(raw: str) -> Dict[str, Any]:
    """Resolve the ``<json-args>`` argument (inline JSON, ``@file`` or ``-`` for stdin)."""
    if raw == "-":
        raw = sys.stdin.read()
    elif raw.startswith("@"):
        with open(raw[1:], "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    args = json.loads(raw) if raw.strip() else {}
    if not isinstance(args, dict):
        raise ValueError("json-args must be a JSON object")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point: ``mcpcall.py [--timeout S] <tool> [<json-args>]``."""
    argv = list(sys.argv[1:] if argv is None else argv)
    timeout_raw: Optional[str] = None
    timeout_src = "--timeout"
    if argv and argv[0].startswith("--timeout"):
        if argv[0] == "--timeout":
            if len(argv) < 2:
                print("mcpcall: --timeout needs a value (seconds)", file=sys.stderr)
                return 2
            timeout_raw, argv = argv[1], argv[2:]
        elif argv[0].startswith("--timeout="):
            timeout_raw, argv = argv[0][len("--timeout="):], argv[1:]
    if not argv or len(argv) > 2 or argv[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    if timeout_raw is None and os.environ.get(TIMEOUT_ENV, "").strip():
        timeout_raw, timeout_src = os.environ[TIMEOUT_ENV], TIMEOUT_ENV
    try:
        timeout_s = parse_timeout(timeout_raw, timeout_src) if timeout_raw is not None else TIMEOUT_S
    except ValueError as exc:
        print(f"mcpcall: {exc}", file=sys.stderr)
        return 2
    try:
        args = _load_args(argv[1] if len(argv) > 1 else "{}")
    except (ValueError, OSError) as exc:
        print(f"mcpcall: bad json-args: {exc}", file=sys.stderr)
        return 2
    client = Client(os.environ.get("E3D_MCP_URL", DEFAULT_URL), timeout_s)
    try:
        client.initialize()
        result = client.call_tool(argv[0], args)
    except McpCallError as exc:
        print(f"mcpcall: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
