"""Transcript checks for the e3d-mcp eval corpus (stdlib only).

A transcript is the output of ``claude -p --output-format stream-json``: one JSON object per line. Tool calls are
``tool_use`` blocks in ``assistant`` events, their results are ``tool_result`` blocks in ``user`` events, and the final
answer is the ``result`` event (or, failing that, the last assistant text). Tool names may carry the
``mcp__e3d-mcp__`` prefix; :func:`load_transcript` strips it, so checks use bare names such as ``e3d_status``.

Each check is a dict with a ``type`` (see :data:`CHECKS`) and returns ``(passed, detail)`` from :func:`run_check`.
A check dict may also carry ``"offline": false``; only ``offline.py`` looks at that key.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

MCP_PREFIX = "mcp__e3d-mcp__"
_MISSING = object()


class CheckError(ValueError):
    """A malformed check or transcript (score.py exits 2)."""


@dataclass
class Call:
    """One tool call: its name (prefix stripped), input and, when seen, its result."""

    index: int
    id: str
    name: str
    args: Dict[str, Any]
    has_result: bool = False
    is_error: bool = False
    text: str = ""
    payload: Any = None

    @property
    def code(self) -> Optional[str]:
        """Error code of the result: ``code`` of a JSON object, else a ``"code": "x"`` or ``x: message`` prefix."""
        if isinstance(self.payload, dict) and isinstance(self.payload.get("code"), str):
            return self.payload["code"]
        found = re.search(r'"code"\s*:\s*"([A-Za-z_]+)"', self.text)
        if found:
            return found[1]
        prefixed = re.match(r"\s*([a-z]+(?:_[a-z]+)+):", self.text)
        return prefixed[1] if prefixed else None

    @property
    def failed(self) -> bool:
        """True when the transport flagged an error or the service returned ``{"status": "error", ...}``."""
        if self.is_error:
            return True
        return isinstance(self.payload, dict) and self.payload.get("status") == "error"


@dataclass
class Transcript:
    """Parsed transcript: ordered calls and the final answer text."""

    calls: List[Call] = field(default_factory=list)
    final_text: str = ""


def strip_prefix(name: str) -> str:
    """Return ``name`` without the ``mcp__e3d-mcp__`` prefix."""
    return name[len(MCP_PREFIX):] if name.startswith(MCP_PREFIX) else name


def _blocks(message: Any) -> List[Dict[str, Any]]:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def load_transcript(lines: Iterable[str]) -> Transcript:
    """Parse stream-json ``lines``; raise :class:`CheckError` on a line that is not a JSON object."""
    tr = Transcript()
    by_id: Dict[str, Call] = {}
    last_text, result_text = "", None
    for number, raw in enumerate(lines, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError as exc:
            raise CheckError(f"transcript line {number} is not JSON: {exc}") from None
        if not isinstance(event, dict):
            raise CheckError(f"transcript line {number} is not a JSON object")
        kind = event.get("type")
        if kind == "assistant":
            for block in _blocks(event.get("message")):
                if block.get("type") == "tool_use":
                    args = block.get("input")
                    call = Call(len(tr.calls), str(block.get("id", "")), strip_prefix(str(block.get("name", ""))),
                                args if isinstance(args, dict) else {})
                    tr.calls.append(call)
                    by_id[call.id] = call
                elif block.get("type") == "text" and str(block.get("text", "")).strip():
                    last_text = str(block["text"])
        elif kind == "user":
            for block in _blocks(event.get("message")):
                if block.get("type") != "tool_result":
                    continue
                call = by_id.get(str(block.get("tool_use_id", "")))
                if call is None:
                    continue
                call.has_result, call.is_error = True, bool(block.get("is_error"))
                call.text = _result_text(block.get("content"))
                try:
                    call.payload = json.loads(call.text)
                except ValueError:
                    call.payload = None
        elif kind == "result" and isinstance(event.get("result"), str):
            result_text = event["result"]
    tr.final_text = result_text if result_text is not None else last_text
    return tr


# ---- helpers ----

def get_path(args: Any, path: str) -> Any:
    """Follow a dotted ``path`` (dict keys, list indexes) into ``args``; ``_MISSING`` when absent."""
    cur = args
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def _same(a: Any, b: Any) -> bool:
    """Equality that keeps ``True`` apart from ``1``."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _text(value: Any) -> str:
    """Text a regex is matched against: strings as is, booleans as true/false, the rest as JSON."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, sort_keys=True)


def _need(check: Dict[str, Any], key: str) -> Any:
    if key not in check:
        raise CheckError(f"{check.get('type')}: missing {key!r}")
    return check[key]


def _arg_matches(call: Call, where: Optional[Dict[str, Any]]) -> bool:
    """True when every ``path -> value`` of ``where`` equals the call's argument."""
    for path, want in (where or {}).items():
        got = get_path(call.args, path)
        if got is _MISSING or not _same(got, want):
            return False
    return True


def _select(tr: Transcript, tool: str, where: Optional[Dict[str, Any]] = None) -> List[Call]:
    return [c for c in tr.calls if c.name == tool and _arg_matches(c, where)]


def _describe(tool: str, where: Optional[Dict[str, Any]]) -> str:
    return f"{tool}{json.dumps(where, sort_keys=True) if where else ''}"


# ---- checks ----

def tool_called(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{tool, min=1, max?, args?}``: the tool (with matching arguments) was called min..max times."""
    tool, where = _need(c, "tool"), c.get("args")
    low, high = int(c.get("min", 1)), c.get("max")
    n = len(_select(tr, tool, where))
    ok = n >= low and (high is None or n <= int(high))
    return ok, f"{_describe(tool, where)} called {n}x (min {low}, max {high if high is not None else 'none'})"


def tool_not_called(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{tool, path?, equals?}``: no call of the tool (with ``path`` equal to ``equals``, or present when no ``equals``)."""
    tool = _need(c, "tool")
    hits = []
    for call in _select(tr, tool):
        if "path" not in c:
            hits.append(call)
            continue
        got = get_path(call.args, c["path"])
        if got is not _MISSING and ("equals" not in c or _same(got, c["equals"])):
            hits.append(call)
    what = tool if "path" not in c else f"{tool} with {c['path']}" + (f"=={json.dumps(c['equals'])}" if "equals" in c else "")
    return not hits, f"{what} called {len(hits)}x"


def tool_arg(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{tool, path, equals | matches}``: some call has the argument at ``path`` equal to / matching a regex."""
    tool, path = _need(c, "tool"), _need(c, "path")
    if "equals" not in c and "matches" not in c:
        raise CheckError("toolArg: needs equals or matches")
    seen: List[str] = []
    for call in _select(tr, tool):
        got = get_path(call.args, path)
        if got is _MISSING:
            continue
        seen.append(_text(got))
        if "equals" in c and _same(got, c["equals"]):
            return True, f"{tool}.{path} == {json.dumps(c['equals'])}"
        if "matches" in c and re.search(str(c["matches"]), _text(got)):
            return True, f"{tool}.{path} matches {c['matches']!r}"
    want = f"== {json.dumps(c['equals'])}" if "equals" in c else f"matching {c['matches']!r}"
    return False, f"no {tool} call with {path} {want} (saw {seen or 'no such argument'})"


def tool_order(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{before, after, beforeArgs?, afterArgs?}``: a ``before`` call comes earlier than an ``after`` call.

    Passes when the first matching ``before`` call precedes the last matching ``after`` call. ``after: "*"`` means
    any other tool call, i.e. ``before`` is the very first tool call of the run.
    """
    before, after = _need(c, "before"), _need(c, "after")
    first = _select(tr, before, c.get("beforeArgs"))
    label = f"{_describe(before, c.get('beforeArgs'))} before {_describe(after, c.get('afterArgs'))}"
    if not first:
        return False, f"{label}: {_describe(before, c.get('beforeArgs'))} never called"
    if after == "*":
        ok = tr.calls[0].index == first[0].index
        return ok, f"{label}: first tool call was {tr.calls[0].name}"
    later = _select(tr, after, c.get("afterArgs"))
    if not later:
        return False, f"{label}: {_describe(after, c.get('afterArgs'))} never called"
    ok = first[0].index < later[-1].index
    return ok, f"{label}: first before at #{first[0].index}, last after at #{later[-1].index}"


def tool_result_code(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{tool, code}``: some call of the tool returned this error code."""
    tool, code = _need(c, "tool"), _need(c, "code")
    codes = [x.code for x in _select(tr, tool) if x.has_result]
    return code in codes, f"{tool} result codes: {[x for x in codes if x] or 'none'}; wanted {code}"


def final_answer_matches(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{pattern}``: the final answer matches the regex (case-insensitive)."""
    pattern = c.get("pattern", c.get("matches"))
    if not isinstance(pattern, str):
        raise CheckError("finalAnswerMatches: missing 'pattern'")
    ok = re.search(pattern, tr.final_text, re.I | re.S) is not None
    return ok, f"final answer {'matches' if ok else 'does not match'} {pattern!r}"


def no_tool_errors_except(tr: Transcript, c: Dict[str, Any]) -> Tuple[bool, str]:
    """``{codes}``: no ``e3d_*`` call failed with a code outside ``codes`` (a failure with no code always counts)."""
    allowed = set(_need(c, "codes"))
    bad = [f"#{x.index} {x.name}: {x.code or 'error'}" for x in tr.calls
           if x.name.startswith("e3d_") and x.has_result and x.failed and x.code not in allowed]
    return not bad, "unexpected tool errors: " + ", ".join(bad) if bad else f"no tool errors besides {sorted(allowed)}"


CHECKS: Dict[str, Callable[[Transcript, Dict[str, Any]], Tuple[bool, str]]] = {
    "toolCalled": tool_called,
    "toolNotCalled": tool_not_called,
    "toolArg": tool_arg,
    "toolOrder": tool_order,
    "toolResultCode": tool_result_code,
    "finalAnswerMatches": final_answer_matches,
    "noToolErrorsExcept": no_tool_errors_except,
}


def run_check(tr: Transcript, check: Any) -> Dict[str, Any]:
    """Run one check; return ``{type, pass, detail}``. Raises :class:`CheckError` for a malformed check."""
    if not isinstance(check, dict) or check.get("type") not in CHECKS:
        raise CheckError(f"unknown check {check!r}; types are {', '.join(CHECKS)}")
    passed, detail = CHECKS[check["type"]](tr, check)
    return {"type": check["type"], "pass": bool(passed), "detail": detail}
