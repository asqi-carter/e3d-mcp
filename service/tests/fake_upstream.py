"""Fake upstream MCP server backed by the recorded fixtures, via httpx.MockTransport."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "upstream"


def load_fixture(name: str) -> Dict[str, Any]:
    """Load ``<name>.json`` from the upstream fixture directory."""
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _text_result(text: str) -> Dict[str, Any]:
    """Wrap ``text`` as a ``tools/call`` result with one text content block."""
    return {"content": [{"type": "text", "text": text}]}


def bridge_ok(payload: Any) -> Dict[str, Any]:
    """Live reply of a custom ``e3db_*`` tool: ``{"result": "<payload as JSON text>"}`` (camelCase)."""
    return _text_result(json.dumps({"result": json.dumps(payload)}))


def bridge_fail(code: str, msg: str) -> Dict[str, Any]:
    """Bridge >= 0.4.0 failure: ``result`` carries ``{"e3db_error": {"code", "message"}}``, no errorMessage."""
    return bridge_ok({"e3db_error": {"code": code, "message": msg}})


def lamp_wire_reply(visual: str, lit: str, already: bool = False) -> Dict[str, Any]:
    """Canned reply shaped like ``e3db_lamp_wire`` (bridge 0.12.0): the Lit property, the hook and the lit shell's Visible (not a live capture)."""
    return bridge_ok({"visual": visual, "lit": lit, "property": "Lit", "value": False, "lit_visible": False,
                      "hook": "CustomProperty.UpdatedScript.NativeListeners + persisted LitTarget", "already_wired": already})


class FakeUpstream:
    """Serves ``initialize``, ``tools/list`` and ``tools/call`` from fixtures.

    ``handlers`` maps a tool name to ``fn(arguments) -> result`` for stateful fakes.
    ``tools/call`` for tool ``X`` answers with ``call_X.json``'s ``response``.
    ``transport`` is ``"fixture"`` (use each fixture's ``raw_transport``), ``"sse"``
    or ``"json"``. ``fail`` may be ``"refused"`` or ``"timeout"`` and applies to
    every request (or only to ``tools/call`` when ``fail_only_tools`` is set).
    Every request body is recorded in ``requests``.
    """

    def __init__(
        self,
        transport: str = "fixture",
        fail: Optional[str] = None,
        fail_only_tools: bool = False,
        overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        handlers: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
    ) -> None:
        self.transport = transport
        self.fail = fail
        self.fail_only_tools = fail_only_tools
        self.overrides = overrides or {}
        self.handlers = handlers or {}
        self.requests: List[Dict[str, Any]] = []

    def methods(self) -> List[str]:
        """Return the JSON-RPC method of every request seen, in order."""
        return [r.get("method", "") for r in self.requests]

    def tool_calls(self) -> List[str]:
        """Return the tool name of every ``tools/call`` seen, in order."""
        return [r["params"]["name"] for r in self.requests if r.get("method") == "tools/call"]

    def tool_args(self, tool: str) -> List[Dict[str, Any]]:
        """Return the ``arguments`` of every ``tools/call`` of ``tool``, in order."""
        return [r["params"].get("arguments", {}) for r in self.requests
                if r.get("method") == "tools/call" and r["params"]["name"] == tool]

    def _reply(self, request: httpx.Request, body: Dict[str, Any], raw: str) -> httpx.Response:
        mode = raw if self.transport == "fixture" else self.transport
        headers = {"mcp-session-id": "fake-session"}
        if mode == "sse":
            payload = f"event: message\r\ndata: {json.dumps(body)}\r\n\r\n"
            headers["content-type"] = "text/event-stream"
            return httpx.Response(200, content=payload.encode(), headers=headers, request=request)
        return httpx.Response(200, json=body, headers=headers, request=request)

    def handler(self, request: httpx.Request) -> httpx.Response:
        """MockTransport handler."""
        msg = json.loads(request.content)
        self.requests.append(msg)
        method = msg.get("method")
        if self.fail and (not self.fail_only_tools or method == "tools/call"):
            if self.fail == "refused":
                raise httpx.ConnectError("connection refused", request=request)
            raise httpx.ReadTimeout("timed out", request=request)
        if "id" not in msg:
            return httpx.Response(202, request=request)
        if method == "initialize":
            fx = load_fixture("initialize")
        elif method == "tools/list":
            fx = load_fixture("tools_list")
        elif method == "tools/call":
            name = msg["params"]["name"]
            if name in self.handlers:
                result = self.handlers[name](msg["params"].get("arguments", {}))
                return self._reply(request, {"jsonrpc": "2.0", "id": msg["id"], "result": result}, "sse")
            if name in self.overrides:
                body = {"jsonrpc": "2.0", "id": msg["id"], "result": self.overrides[name]}
                return self._reply(request, body, "sse")
            if not (FIXTURE_DIR / f"call_{name}.json").exists():
                body = {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
                return self._reply(request, body, "sse")
            fx = load_fixture(f"call_{name}")
        else:
            body = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "no such method"}}
            return self._reply(request, body, "sse")
        body = dict(fx["response"])
        body["id"] = msg["id"]
        return self._reply(request, body, fx.get("raw_transport", "sse"))

    def client(self) -> httpx.Client:
        """Return an ``httpx.Client`` wired to this fake."""
        return httpx.Client(transport=httpx.MockTransport(self.handler))
