"""PRD 0020: e3d_document action ``save`` calls e3db_save (contract C2) and marks the document saved for the open gate."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import test_document as td  # noqa: E402
from service import document  # noqa: E402
from service.errors import E3DError  # noqa: E402
from test_document import audit, ensures, refusal, run, state  # noqa: E402,F401  (fixtures)

SAVE_PATH = "C:\\Users\\example\\Desktop\\e3ddemos\\work.demo3d"


class SaveDocs(td.FakeDocs):
    """FakeDocs plus a bridge ``e3db_save`` that models contract C2."""

    def __init__(self) -> None:
        super().__init__()
        self.doc_path: Any = SAVE_PATH
        self.saves = 0

    def call(self, tool: str, a: Dict[str, Any]) -> Dict[str, Any]:
        if tool != "e3db_save":
            return super().call(tool, a)
        self.bridge_calls.append(tool)
        if not self.doc_path:
            return self._fail("invalid_value: the document has no path (never saved): use e3db_save_copy. Nothing was written.")
        if Path(str(self.doc_path).replace("\\", "/")).name.lower() in ("mcp-base.demo3d", "e3d-ci-base.demo3d"):
            return self._fail("invalid_value: mcp-base.demo3d is a protected base document. Nothing was written.")
        self.saves += 1
        return self._ok({"path": self.doc_path, "saved": True, "needs_save": False, "bytes": 5678})

    def handler(self, request):
        import json
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] == "e3db_save":
            self.fake.requests.append(msg)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": self.call("e3db_save", msg["params"]["arguments"])}
            return self.fake._reply(request, body, "sse")
        return super().handler(request)

    def written(self):
        return [t for t in self.fake.tool_calls() if t in ("e3db_save", "e3db_save_copy", "e3db_open_document", "e3db_open_copy")]


@pytest.fixture
def docs() -> SaveDocs:
    return SaveDocs()


def test_save_calls_e3db_save_and_marks_saved(docs, audit, state):
    out = run(docs, audit, state, "save")
    assert out == {"status": "ok", "action": "save", "path": SAVE_PATH, "bytes": 5678}
    assert docs.written() == ["e3db_save"]
    sent = [r for r in docs.fake.requests if r.get("params", {}).get("name") == "e3db_save"][-1]["params"]["arguments"]
    assert sent == {}
    assert state.clean(audit, "x")  # the fake e3db_status reports the open document path "x"


def test_save_refusal_is_invalid_value(docs, audit, state):
    docs.doc_path = "C:\\Users\\example\\Desktop\\e3ddemos\\mcp-base.demo3d"
    err = refusal(docs, audit, state, "save")
    assert err.code == "invalid_value" and "protected" in err.message
    assert not state.clean(audit, "x")
    assert docs.saves == 0


def test_save_then_open_passes_gate(docs, audit, state, ensures):
    assert refusal(docs, audit, state, "open", path="C:\\m.demo3d").code == "unsaved_ai_changes"
    run(docs, audit, state, "save")
    out = run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert out["status"] == "ok" and out["document"]["opened"] is True
    audit.record("e3d_set", "Line3.Speed", "ok")  # a later mutation closes the gate again
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_save_never_saved_document_refused(docs, audit, state, ensures):
    docs.doc_path = ""
    err = refusal(docs, audit, state, "save")
    assert err.code == "invalid_value" and "never saved" in err.message and "e3db_save_copy" in err.message
    assert docs.saves == 0 and not state.clean(audit, "x")
    assert refusal(docs, audit, state, "open", path="C:\\m.demo3d").code == "unsaved_ai_changes"


def test_save_is_a_document_action_and_takes_no_arguments_beyond_action(docs, audit, state):
    assert "save" in document.DOCUMENT_ACTIONS
    assert run(docs, audit, state, "save", name="ignored")["action"] == "save"
    assert docs.written() == ["e3db_save"]
    sent = [r for r in docs.fake.requests if r.get("params", {}).get("name") == "e3db_save"][-1]["params"]["arguments"]
    assert sent == {}
