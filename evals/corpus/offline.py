#!/usr/bin/env python3
"""Run a task's reference calls offline and score them: ``offline.py <task.json> [--out transcript.jsonl]``.

Builds the real service app (``service.mcp_app.build_app``) on a temporary state dir, with a ``FakeUpstream`` that
answers with the task's ``upstream`` replies, calls each ``reference`` tool in order, writes a stream-json transcript
and scores it with ``score.py``. Checks marked ``"offline": false`` (they need a real final answer) are skipped.
Prints the score as JSON; exit 0 pass, 1 fail, 2 malformed task.

``upstream`` maps an upstream tool name to the raw MCP ``tools/call`` result (build it with ``bridge_ok`` /
``bridge_fail`` from ``service/tests/fake_upstream.py``), or to a list of such results that are served one per call
(the last one repeats). ``e3db_health`` defaults to a current bridge when a task does not give it, and every
``upstream`` tool is added to ``tools/list`` so ``e3d_bridge ensure`` sees the bridge.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

from checks import MCP_PREFIX, CheckError  # noqa: E402
from score import load_task, score  # noqa: E402

FINAL_TEXT = "offline reference run"


def _scripted_upstream(replies: Dict[str, Any]):
    """Return a ``FakeUpstream`` whose ``tools/call`` replies come from ``replies`` (single result or list of results)."""
    from service import bridge as bridge_mod
    from service.tests.fake_upstream import FakeUpstream, bridge_ok, load_fixture

    class Scripted(FakeUpstream):
        """FakeUpstream with per-task replies, in-order sequences and the task's tools in ``tools/list``."""

        def __init__(self) -> None:
            super().__init__()
            self.single: Dict[str, Any] = {}
            self.queues: Dict[str, List[Any]] = {}
            merged = dict(replies)
            merged.setdefault("e3db_health", bridge_ok({
                "bridge_version": bridge_mod.BRIDGE_MIN_VERSION, "features": list(bridge_mod.REQUIRED_FEATURES)}))
            for tool, reply in merged.items():
                if isinstance(reply, list):
                    if not reply:
                        raise CheckError(f"upstream[{tool!r}] is an empty list")
                    self.queues[tool] = list(reply)
                else:
                    self.single[tool] = reply
            self.overrides = dict(self.single)

        def handler(self, request):
            msg = json.loads(request.content)
            method = msg.get("method")
            if method == "tools/list" and "id" in msg:
                self.requests.append(msg)
                body = dict(load_fixture("tools_list")["response"])
                tools = list(body["result"]["tools"])
                have = {t.get("name") for t in tools}
                tools += [{"name": n} for n in sorted({*self.single, *self.queues} - have)]
                body = {"jsonrpc": "2.0", "id": msg["id"], "result": {**body["result"], "tools": tools}}
                return self._reply(request, body, "sse")
            if method == "tools/call":
                name = msg["params"]["name"]
                queue = self.queues.get(name)
                if queue:
                    self.overrides[name] = queue.pop(0) if len(queue) > 1 else queue[0]
            return super().handler(request)

    return Scripted()


def _flatten(result: Any) -> str:
    """Text of a ``call_tool`` result (a list of content blocks, or ``(blocks, structured)``)."""
    blocks = result[0] if isinstance(result, tuple) else result
    return "".join(getattr(b, "text", "") for b in blocks if getattr(b, "type", None) == "text")


def _validate(task: Dict[str, Any]) -> None:
    upstream, reference = task.get("upstream"), task.get("reference")
    if not isinstance(upstream, dict):
        raise CheckError("task needs an 'upstream' object")
    if not isinstance(reference, list) or not reference:
        raise CheckError("task needs a non-empty 'reference' list")
    for step in reference:
        if not isinstance(step, dict) or not isinstance(step.get("tool"), str) or not isinstance(step.get("args", {}), dict):
            raise CheckError(f"bad reference step {step!r}: need {{tool, args}}")


async def _run_reference(task: Dict[str, Any], state_dir: Path) -> List[Dict[str, Any]]:
    """Call every reference step through the app and return the stream-json events."""
    from service import mcp_app
    from service.config import Config
    from service.upstream import Upstream

    fake = _scripted_upstream(task["upstream"])
    config = Config(state_dir=state_dir, data_dir=state_dir / "data")
    app = mcp_app.build_app(config, Upstream("http://offline.invalid/mcp", client=fake.client()))
    events: List[Dict[str, Any]] = [{"type": "system", "subtype": "init", "session_id": "offline",
                                     "tools": [MCP_PREFIX + t.name for t in await app.list_tools()]}]
    for n, step in enumerate(task["reference"], 1):
        use_id = f"toolu_offline_{n:02d}"
        events.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": use_id, "name": MCP_PREFIX + step["tool"], "input": step.get("args", {})}]}})
        try:
            text, is_error = _flatten(await app.call_tool(step["tool"], step.get("args", {}))), False
        except Exception as exc:  # noqa: BLE001 - a rejected call is a recorded tool error, not a crash
            text, is_error = str(exc), True
        events.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": use_id, "is_error": is_error,
             "content": [{"type": "text", "text": text}]}]}})
    events.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": FINAL_TEXT}]}})
    events.append({"type": "result", "subtype": "success", "is_error": False, "result": FINAL_TEXT})
    return events


def run_offline(task: Dict[str, Any], out: Optional[Path] = None) -> Dict[str, Any]:
    """Run ``task``'s reference calls offline, optionally write the transcript to ``out``, and return the score."""
    _validate(task)
    logging.disable(logging.INFO)
    with tempfile.TemporaryDirectory(prefix="e3d-eval-") as tmp:
        events = asyncio.run(_run_reference(task, Path(tmp)))
    lines = [json.dumps(e) for e in events]
    if out is not None:
        Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return score(task, lines, skip_offline_false=True)


def main(argv: List[str]) -> int:
    """Command line entry point; returns the exit code."""
    args = list(argv)
    out: Optional[Path] = None
    if "--out" in args:
        i = args.index("--out")
        if i + 1 >= len(args):
            print("offline.py: --out needs a file name", file=sys.stderr)
            return 2
        out = Path(args[i + 1])
        del args[i:i + 2]
    if len(args) != 1:
        print("usage: offline.py <task.json> [--out transcript.jsonl]", file=sys.stderr)
        return 2
    try:
        result = run_offline(load_task(Path(args[0])), out)
    except (CheckError, OSError) as exc:
        print(f"offline.py: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
