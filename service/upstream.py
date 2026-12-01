"""Client for the Emulate3D built-in MCP (the "upstream") over streamable HTTP."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

from service.config import DEFAULT_UPSTREAM_URL
from service.errors import E3DError
from service.guard import check_upstream_tool

PROTOCOL_VERSION = "2025-06-18"
EMPTY_RESULT_MESSAGE = "empty upstream result"
DEFAULT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class UpstreamResult:
    """Normalised outcome of one upstream tool call."""

    ok: bool
    value: Any = None
    error_message: Optional[str] = None
    raw_text: str = ""
    is_error: bool = False


def parse_transport_body(body: str, content_type: str = "") -> List[Dict[str, Any]]:
    """Return the JSON-RPC messages in an HTTP body (SSE ``data:`` lines or plain JSON)."""
    stripped = body.lstrip()
    is_sse = "text/event-stream" in content_type.lower() or stripped.startswith(
        ("data:", "event:", "id:", ":")
    )
    if not is_sse:
        if not stripped:
            return []
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, list) else [parsed]
    messages: List[Dict[str, Any]] = []
    data_lines: List[str] = []

    def flush() -> None:
        if data_lines:
            payload = "\n".join(data_lines).strip()
            data_lines.clear()
            if payload:
                messages.append(json.loads(payload))

    for line in body.splitlines():
        if line == "":
            flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].removeprefix(" "))
    flush()
    return messages


def _bridge_error_text(value: Any) -> Optional[str]:
    """Return ``"<code>: <message>"`` if ``value`` is a bridge ``{"e3db_error": {...}}`` payload, else None.

    ``value`` may be the decoded object or its JSON text (the bridge serialises payloads to a string).
    """
    if isinstance(value, str):
        if "e3db_error" not in value:
            return None
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or "e3db_error" not in value:
        return None
    err = value["e3db_error"]
    if not isinstance(err, dict):
        return None
    return f"{err.get('code', '')}: {err.get('message', '')}"


def normalise_tool_result(result: Dict[str, Any], tool: str = "") -> UpstreamResult:
    """Normalise a JSON-RPC ``tools/call`` result object into an :class:`UpstreamResult`.

    Built-in tools reply ``{"Result": ...}`` / ``{"ErrorMessage": ...}``; custom (bridge) tools reply
    camelCase ``{"result": ...}`` / ``{"errorMessage": ...}``. A bridge failure is a result whose payload is
    ``{"e3db_error": {"code", "message"}}`` and becomes ``ok=False`` with ``"<code>: <message>"``. An empty
    body from an ``e3db_*`` tool names the tool and says an exception escaped the bridge (see the e3d_observe log).
    """
    blocks = result.get("content") or []
    text = "".join(
        b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )
    is_error = bool(result.get("isError"))
    if not text.strip():
        message = EMPTY_RESULT_MESSAGE
        if tool.startswith("e3db_"):
            message = f"{tool} returned an empty reply (an exception escaped the bridge; see e3d_observe log)"
        return UpstreamResult(ok=False, error_message=message, raw_text=text, is_error=is_error)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
        is_json = False
    else:
        is_json = True
    if is_json and isinstance(parsed, dict):
        message = parsed.get("ErrorMessage") or parsed.get("errorMessage")
        if message:
            return UpstreamResult(
                ok=False, error_message=str(message), raw_text=text, is_error=is_error
            )
        key = "Result" if "Result" in parsed else "result" if "result" in parsed else None
        if key and not is_error:
            bridge_error = _bridge_error_text(parsed[key])
            if bridge_error is not None:
                return UpstreamResult(ok=False, error_message=bridge_error, raw_text=text)
            return UpstreamResult(ok=True, value=parsed[key], raw_text=text)
    if is_error:
        return UpstreamResult(ok=False, error_message=text, raw_text=text, is_error=True)
    return UpstreamResult(ok=True, value=text, raw_text=text)


class Upstream:
    """JSON-RPC client for the upstream MCP. ``initialize`` runs once per instance.

    Tool calls are never retried: a failed call may or may not have been applied,
    and creating calls must not be re-sent.
    """

    def __init__(
        self,
        url: str = DEFAULT_UPSTREAM_URL,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.url = url
        self._client = client or httpx.Client()
        self._lock = threading.Lock()
        self._initialized = False
        self._session_id: Optional[str] = None
        self._next_id = 0
        self.server_info: Dict[str, Any] = {}

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if self._initialized:
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(self, payload: Dict[str, Any], timeout_s: float) -> httpx.Response:
        try:
            resp = self._client.post(
                self.url, json=payload, headers=self._headers(), timeout=timeout_s
            )
        except httpx.TimeoutException as exc:
            raise E3DError(
                "app_not_responding",
                f"Upstream at {self.url} did not answer within {timeout_s:g}s.",
                hint="Emulate3D may be busy or hung; check the application window. "
                "The call was not retried and may or may not have been applied.",
                docs_anchor="app_not_responding",
            ) from exc
        except httpx.TransportError as exc:
            raise E3DError(
                "upstream_down",
                f"Cannot reach upstream at {self.url}: {exc}",
                hint="Start Emulate3D and enable its built-in MCP server.",
                docs_anchor="upstream_down",
            ) from exc
        if resp.status_code >= 400:
            raise E3DError(
                "upstream_down",
                f"Upstream at {self.url} returned HTTP {resp.status_code}.",
                hint="Check that the upstream URL points at the Emulate3D MCP endpoint.",
                docs_anchor="upstream_down",
            )
        return resp

    def _rpc(self, method: str, params: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        """Send one JSON-RPC request and return the matching response message."""
        self._next_id += 1
        req_id = self._next_id
        resp = self._post(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, timeout_s
        )
        try:
            messages = parse_transport_body(resp.text, resp.headers.get("content-type", ""))
        except ValueError as exc:
            raise E3DError(
                "upstream_down",
                f"Upstream returned an unparseable {method} response.",
                hint="The endpoint is not speaking MCP streamable HTTP.",
                docs_anchor="upstream_down",
            ) from exc
        for msg in messages:
            if isinstance(msg, dict) and msg.get("id") == req_id and (
                "result" in msg or "error" in msg
            ):
                if resp.headers.get("mcp-session-id"):
                    self._session_id = resp.headers["mcp-session-id"]
                return msg
        raise E3DError(
            "upstream_down",
            f"Upstream sent no response to {method}.",
            hint="The endpoint closed the stream without answering.",
            docs_anchor="upstream_down",
        )

    def ensure_initialized(self, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        """Run the MCP ``initialize`` handshake if it has not succeeded yet."""
        with self._lock:
            if self._initialized:
                return
            msg = self._rpc(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "e3d-mcp", "version": "0"},
                },
                timeout_s,
            )
            if "error" in msg:
                raise E3DError(
                    "upstream_down",
                    f"Upstream rejected initialize: {msg['error']}",
                    hint="Check the Emulate3D MCP server version.",
                    docs_anchor="upstream_down",
                )
            self.server_info = (msg.get("result") or {}).get("serverInfo") or {}
            self._initialized = True
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout_s)

    def reset_session(self) -> None:
        """Forget the MCP session so the next call re-runs ``initialize`` (needed after an upstream restart)."""
        with self._lock:
            self._initialized = False
            self._session_id = None
            self.server_info = {}

    def list_tools(self, timeout_s: float = DEFAULT_TIMEOUT_S) -> List[Dict[str, Any]]:
        """Return the upstream ``tools/list`` entries (raises :class:`E3DError` on failure)."""
        self.ensure_initialized(timeout_s)
        with self._lock:
            msg = self._rpc("tools/list", {}, timeout_s)
        if "error" in msg:
            raise E3DError(
                "upstream_down",
                f"Upstream rejected tools/list: {msg['error']}",
                hint="Check the Emulate3D MCP server version.",
                docs_anchor="upstream_down",
            )
        return list((msg.get("result") or {}).get("tools") or [])

    def call(
        self, tool: str, args: Optional[Dict[str, Any]] = None, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> UpstreamResult:
        """Call upstream ``tool`` once and return the normalised result.

        Raises :class:`E3DError` ``forbidden_upstream_tool`` (before any HTTP
        request) for tools the guard bans, ``upstream_down`` on connection
        failure and ``app_not_responding`` on timeout. Never retries.
        """
        check_upstream_tool(tool)
        self.ensure_initialized(timeout_s)
        with self._lock:
            msg = self._rpc("tools/call", {"name": tool, "arguments": args or {}}, timeout_s)
        if "error" in msg:
            text = json.dumps(msg["error"])
            err = msg["error"]
            detail = err.get("message", text) if isinstance(err, dict) else text
            return UpstreamResult(ok=False, error_message=str(detail), raw_text=text, is_error=True)
        return normalise_tool_result(msg.get("result") or {}, tool)
