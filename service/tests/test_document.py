"""e3d_document against a fake upstream that models the bridge's save/open/new/status tools."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import bridge as bridge_mod, core, document, mcp_app  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import Upstream  # noqa: E402

DOC_TOOLS = ("e3db_save_copy", "e3db_open_document", "e3db_open_copy", "e3db_new_document", "e3db_status")
BRIDGE_SRC = Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs"
DEMOS = "C:\\Users\\example\\Desktop\\e3ddemos"
DEFAULT_TEMPLATE = f"{DEMOS}\\e3d-ci-base.demo3d"


class FakeDocs:
    """Mimics the bridge's document tools: a set of saved files and an ai_modified flag."""

    def __init__(self) -> None:
        self.files = {"existing": 100, "mcp-base": 999}
        self.ai_modified = True
        self.needs_save: Any = "absent"  # e3db_status.document.needs_save: a bool, None (null) or "absent" (key missing)
        self.restart_scheduled = False  # the 0.6.0 bridge reports server_restart_scheduled on open
        self.status_reply: Any = None  # override the e3db_status reply payload
        self.process_started: Any = "absent"  # e3db_status.process_started_utc: a string, None (null) or "absent"
        self.bridge_calls: List[str] = []
        self.fake = FakeUpstream()

    def _ok(self, payload: Any) -> Dict[str, Any]:
        return bridge_ok(payload)

    def _fail(self, msg: str) -> Dict[str, Any]:
        code, _, rest = msg.partition(": ")
        return bridge_fail(code, rest)

    def _restart(self) -> Dict[str, Any]:
        return {"server_restart_scheduled": True} if self.restart_scheduled else {}

    def call(self, tool: str, a: Dict[str, Any]) -> Dict[str, Any]:
        self.bridge_calls.append(tool)
        if tool == "e3db_status":
            if self.status_reply is not None:
                return self._ok(self.status_reply)
            doc: Dict[str, Any] = {"name": "m", "path": "x", "ai_modified": self.ai_modified}
            if self.needs_save != "absent":
                doc["needs_save"] = self.needs_save
            payload: Dict[str, Any] = {"document": doc}
            if self.process_started != "absent":
                payload["process_started_utc"] = self.process_started
            return self._ok(payload)
        if tool == "e3db_save_copy":
            name = a["name"]
            if name in self.files and not a.get("overwrite"):
                return self._fail(f"invalid_value: {DEMOS}\\{name}.demo3d exists (pass overwrite=true). Nothing was written.")
            self.files[name] = 1234
            return self._ok({"path": f"{DEMOS}\\{name}.demo3d", "exported": True, "exists": True, "bytes": 1234})
        if tool == "e3db_open_document":
            return self._ok({"opened": True, "path": a["path"], "name": Path(a["path"]).stem, **self._restart()})
        if tool == "e3db_open_copy":
            name = a["name"]
            if name == "mcp-base":
                return self._fail("invalid_value: mcp-base is protected and is never written. Nothing was written.")
            if name in self.files and not a.get("overwrite"):
                return self._fail(f"invalid_value: {DEMOS}\\{name}.demo3d exists (pass overwrite=true). Nothing was opened.")
            self.files[name] = 4321
            return self._ok({"opened": True, "path": f"{DEMOS}\\{name}.demo3d", "name": name,
                             "template": a.get("template", DEFAULT_TEMPLATE), **self._restart()})
        if tool == "e3db_new_document":
            raise AssertionError("e3db_new_document must never be called")
        raise AssertionError(tool)

    def handler(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if msg.get("method") == "tools/call" and msg["params"]["name"] in DOC_TOOLS:
            self.fake.requests.append(msg)
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": self.call(msg["params"]["name"], msg["params"]["arguments"])}
            return self.fake._reply(request, body, "sse")
        return self.fake.handler(request)

    def upstream(self) -> Upstream:
        return Upstream("http://fake/mcp", client=httpx.Client(transport=httpx.MockTransport(self.handler)))

    def written(self) -> List[str]:
        return [t for t in self.fake.tool_calls() if t in ("e3db_save_copy", "e3db_open_document", "e3db_open_copy", "e3db_new_document")]


@pytest.fixture
def docs() -> FakeDocs:
    return FakeDocs()


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path)


@pytest.fixture
def state() -> document.DocumentState:
    return document.DocumentState()


@pytest.fixture
def ensures(monkeypatch) -> List[str]:
    """Replace ensure_bridge with a recorder that reports success."""
    calls: List[str] = []

    def fake_ensure(up: Upstream) -> Dict[str, Any]:
        calls.append("ensure")
        return {"status": "ok", "changed": True}

    monkeypatch.setattr(bridge_mod, "ensure_bridge", fake_ensure)
    return calls


def _open_copy_call(docs) -> Dict[str, Any]:
    """The last e3db_open_copy tools/call request (status reads follow it)."""
    return [r for r in docs.fake.requests if r.get("params", {}).get("name") == "e3db_open_copy"][-1]


def run(docs, audit, state, action, **kw):
    return document.run_document(docs.upstream(), audit, state, action, **kw)


def refusal(docs, audit, state, action, **kw) -> E3DError:
    with pytest.raises(E3DError) as ei:
        run(docs, audit, state, action, **kw)
    return ei.value


# ---- save_copy ----

def test_save_copy_writes_named_copy_with_evidence(docs, audit, state):
    out = run(docs, audit, state, "save_copy", name="loop-v2")
    assert out["status"] == "ok" and out["name"] == "loop-v2" and out["bytes"] == 1234
    assert out["path"] == f"{DEMOS}\\loop-v2.demo3d"
    assert docs.written() == ["e3db_save_copy"]
    sent = [r for r in docs.fake.requests if r.get("params", {}).get("name") == "e3db_save_copy"][-1]["params"]["arguments"]
    assert sent == {"name": "loop-v2", "overwrite": False}


def test_save_copy_mcp_base_refused_even_with_overwrite(docs, audit, state):
    err = refusal(docs, audit, state, "save_copy", name="mcp-base", overwrite=True)
    assert err.code == "invalid_value" and "mcp-base" in err.message
    assert docs.written() == [] and docs.files["mcp-base"] == 999


@pytest.mark.parametrize("name", ["MCP-Base", "mcp-base.demo3d", "MCP-BASE.DEMO3D"])
def test_save_copy_mcp_base_variants_refused(docs, audit, state, name):
    assert refusal(docs, audit, state, "save_copy", name=name, overwrite=True).code == "invalid_value"
    assert docs.written() == []


@pytest.mark.parametrize("name", ["mcp-base.", "mcp-base ", " mcp-base", "a.", "a "])
def test_save_copy_trailing_dot_or_space_refused(docs, audit, state, name):
    assert refusal(docs, audit, state, "save_copy", name=name, overwrite=True).code == "invalid_value"
    assert docs.written() == []


@pytest.mark.parametrize("name", [
    "a/b", "a\\b", "../x", "..", "x..y", "..\\x", "/etc/passwd", "C:\\x", "C:x", "sub/../x", "a\x00b",
])
def test_save_copy_rejects_path_separators_and_dotdot(docs, audit, state, name):
    err = refusal(docs, audit, state, "save_copy", name=name, overwrite=True)
    assert err.code == "invalid_value" and "Nothing was written" in err.message
    assert docs.written() == []


@pytest.mark.parametrize("name", [None, "", "   ", 5, ["a"]])
def test_save_copy_requires_a_string_name(docs, audit, state, name):
    assert refusal(docs, audit, state, "save_copy", name=name).code == "invalid_value"
    assert docs.written() == []


def test_save_copy_overwrite_must_be_bool(docs, audit, state):
    assert refusal(docs, audit, state, "save_copy", name="x", overwrite="yes").code == "invalid_value"
    assert docs.written() == []


def test_save_copy_never_overwrites_unless_asked(docs, audit, state):
    err = refusal(docs, audit, state, "save_copy", name="existing")
    assert err.code == "invalid_value" and "overwrite" in err.message
    assert docs.files["existing"] == 100
    assert run(docs, audit, state, "save_copy", name="existing", overwrite=True)["status"] == "ok"
    assert docs.files["existing"] == 1234


def test_save_copy_that_did_not_export_is_an_error_and_not_a_save(docs, audit, state, monkeypatch):
    real = docs.call
    monkeypatch.setattr(docs, "call", lambda t, a: docs._ok({"path": "p", "exported": False, "exists": False, "bytes": 0})
                        if t == "e3db_save_copy" else real(t, a))
    assert refusal(docs, audit, state, "save_copy", name="x").code == "app_not_responding"
    assert not state.clean(audit)


# ---- open / new gate ----

def test_open_refused_with_unsaved_ai_changes(docs, audit, state, ensures):
    err = refusal(docs, audit, state, "open", path="C:\\m.demo3d")
    assert err.code == "unsaved_ai_changes" and "save_copy" in err.hint
    assert docs.written() == [] and ensures == []


def test_open_copy_refused_with_unsaved_ai_changes(docs, audit, state, ensures):
    err = refusal(docs, audit, state, "open_copy", name="work")
    assert err.code == "unsaved_ai_changes" and "save_copy" in err.hint
    assert docs.written() == [] and ensures == []


def test_new_is_refused_without_calling_upstream(docs, audit, state, ensures):
    for ai_modified in (True, False):
        docs.ai_modified = ai_modified
        err = refusal(docs, audit, state, "new")
        assert err.code == "invalid_value" and "open_copy" in err.hint and "Nothing was changed" in err.message
    assert docs.fake.tool_calls() == [] and docs.bridge_calls == [] and ensures == []


def test_open_and_new_allowed_when_not_ai_modified(docs, audit, state, ensures):
    docs.ai_modified = False
    assert run(docs, audit, state, "open", path="C:\\m.demo3d")["status"] == "ok"
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"
    assert docs.written() == ["e3db_open_document", "e3db_open_copy"]


def test_open_allowed_after_save_copy_with_no_later_mutation(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="keep")
    out = run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert out["status"] == "ok" and out["document"]["opened"] is True and out["document"]["path"] == "C:\\m.demo3d"


def test_open_copy_allowed_after_save_copy_with_no_later_mutation(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="keep")
    assert run(docs, audit, state, "open_copy", name="work")["document"]["opened"] is True


def test_mutation_after_save_copy_blocks_open_again(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="keep")
    audit.record("e3d_set", "Line3.Speed", "ok")  # any later mutation
    assert refusal(docs, audit, state, "open", path="C:\\m.demo3d").code == "unsaved_ai_changes"
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"
    run(docs, audit, state, "save_copy", name="keep2")
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_refused_calls_and_failed_saves_do_not_invalidate_a_good_save(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="keep")
    refusal(docs, audit, state, "save_copy", name="mcp-base", overwrite=True)
    refusal(docs, audit, state, "save_copy", name="existing")
    audit.record("e3d_set", "Line3.Speed", "refused", code="unknown_property")
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_save_copy_in_another_service_process_does_not_count(docs, audit, ensures):
    run(docs, audit, document.DocumentState(), "save_copy", name="keep")
    assert refusal(docs, audit, document.DocumentState(), "open_copy", name="work").code == "unsaved_ai_changes"


def test_gate_fails_closed_when_status_unreadable(docs, audit, state, ensures):
    for reply in ({"document": {"name": "m"}}, {"nodoc": 1}, {"document": {"ai_modified": "false"}}):
        docs.status_reply = reply
        assert refusal(docs, audit, state, "open_copy", name="work").code == "bridge_outdated"
    assert docs.written() == []


def test_needs_save_false_does_not_clear_ai_work(docs, audit, state, ensures):
    # rerun 6: an e3d_set write left NeedsSave false while AIModified was true; NeedsSave is not trusted
    docs.ai_modified, docs.needs_save = True, False
    assert refusal(docs, audit, state, "open", path="C:\\m.demo3d").code == "unsaved_ai_changes"
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"
    assert docs.written() == []


def test_ai_modified_and_needs_save_refuses(docs, audit, state, ensures):
    docs.ai_modified, docs.needs_save = True, True
    assert refusal(docs, audit, state, "open", path="C:\\m.demo3d").code == "unsaved_ai_changes"
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"
    assert docs.written() == []


def test_needs_save_without_ai_modified_is_clean(docs, audit, state, ensures):
    docs.ai_modified, docs.needs_save = False, True  # the user's own edits, not AI work
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_needs_save_missing_falls_back_to_ai_modified(docs, audit, state, ensures):
    for missing in ("absent", None, "yes"):  # key missing, null, not a bool
        docs.ai_modified, docs.needs_save = True, missing
        assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"
    docs.ai_modified, docs.needs_save = False, None
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_ai_modified_must_be_bool_even_with_needs_save(docs, audit, state, ensures):
    docs.status_reply = {"document": {"path": "x", "ai_modified": "false", "needs_save": False}}
    assert refusal(docs, audit, state, "open_copy", name="work").code == "bridge_outdated"


def test_gate_fails_closed_when_bridge_missing(audit, state, ensures):
    fake = FakeUpstream()  # fixture upstream has no e3db_status: "Unknown tool"
    up = Upstream("http://fake/mcp", client=fake.client())
    with pytest.raises(E3DError) as ei:
        document.run_document(up, audit, state, "open_copy", name="work")
    assert ei.value.code == "bridge_missing"  # tools/list has no e3db_health
    assert 'run e3d_bridge(action="ensure")' in ei.value.hint
    assert fake.tool_calls() == ["e3db_status"] and ensures == []


def test_open_validates_path_before_anything_is_called(docs, audit, state, ensures):
    docs.ai_modified = False
    for path in (None, "", "C:\\m.txt"):
        assert refusal(docs, audit, state, "open", path=path).code == "invalid_value"
    assert docs.fake.tool_calls() == []


# ---- ensure after open ----

def test_successful_open_runs_bridge_ensure(docs, audit, state, ensures):
    docs.ai_modified = False
    out = run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert ensures == ["ensure"] and out["bridge"] == {"status": "ok", "changed": True}


def test_successful_open_copy_also_runs_bridge_ensure(docs, audit, state, ensures):
    docs.ai_modified = False
    run(docs, audit, state, "open_copy", name="work")
    assert ensures == ["ensure"]


def test_open_down_warning_text(docs, audit, state, monkeypatch):
    docs.ai_modified = False
    monkeypatch.setattr(document, "SERVER_WAIT_S", 0.0)

    def down(up):
        raise E3DError("upstream_down", "no server", hint="h", docs_anchor="upstream_down")

    monkeypatch.setattr(bridge_mod, "ensure_bridge", down)
    for action, kw, doc in (("open", {"path": "C:\\m.demo3d"}, "m"), ("open_copy", {"name": "work"}, "work")):
        out = run(docs, audit, state, action, **kw)
        assert out["status"] == "partial" and out["bridge"]["code"] == "upstream_down"
        assert f"the web server stopped after the open; run start-e3d -Document {doc}.demo3d -RestartServer" in out["warning"]
        assert "MCP off" not in out["warning"]


def test_open_copy_waits_for_server(docs, audit, state, ensures, monkeypatch):
    docs.ai_modified = False
    order: List[str] = []
    up = docs.upstream()
    attempts = {"n": 0}
    real_list = up.list_tools

    def flaky_list(timeout_s: float = 5.0):
        attempts["n"] += 1
        if attempts["n"] < 4:  # the web server is still restarting
            raise E3DError("upstream_down", "refused", hint="h", docs_anchor="upstream_down")
        order.append("up")
        return real_list(timeout_s)

    clock = {"t": 1000.0}
    sleeps: List[float] = []
    monkeypatch.setattr(up, "list_tools", flaky_list)
    monkeypatch.setattr(document.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(document.time, "sleep", lambda s: (sleeps.append(s), clock.__setitem__("t", clock["t"] + s)))
    monkeypatch.setattr(bridge_mod, "ensure_bridge", lambda u: (order.append("ensure"), {"status": "ok"})[1])
    out = document.run_document(up, audit, state, "open_copy", name="work")
    assert attempts["n"] == 4 and order == ["up", "ensure"] and out["status"] == "ok"
    assert len(sleeps) == 3 and sum(sleeps) < document.SERVER_WAIT_S


def test_open_polls_at_most_30_seconds_then_ensures(docs, audit, state, monkeypatch):
    docs.ai_modified = False
    up = docs.upstream()
    clock = {"t": 0.0}
    monkeypatch.setattr(up, "list_tools", lambda timeout_s=5.0: (_ for _ in ()).throw(
        E3DError("upstream_down", "refused", hint="h", docs_anchor="upstream_down")))
    monkeypatch.setattr(document.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(document.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    seen: List[float] = []
    monkeypatch.setattr(bridge_mod, "ensure_bridge", lambda u: (seen.append(clock["t"]), {"status": "ok"})[1])
    document.run_document(up, audit, state, "open_copy", name="work")
    assert document.SERVER_WAIT_S == 30.0 and 30.0 <= seen[0] < 32.0


def test_open_waits_for_the_scheduled_restart_to_begin(docs, audit, state, ensures, monkeypatch):
    docs.ai_modified = False
    sleeps: List[float] = []
    monkeypatch.setattr(document.time, "sleep", sleeps.append)
    docs.restart_scheduled = True
    run(docs, audit, state, "open_copy", name="work")
    assert sleeps and sleeps[0] == document.SERVER_SETTLE_S


def test_open_with_other_ensure_failure_has_no_web_configuration_warning(docs, audit, state, monkeypatch):
    docs.ai_modified = False
    monkeypatch.setattr(bridge_mod, "ensure_bridge", lambda up: (_ for _ in ()).throw(
        E3DError("bridge_missing", "no bridge", hint="h", docs_anchor="bridge_missing")))
    assert "Web Configuration" not in run(docs, audit, state, "open", path="C:\\m.demo3d")["warning"]


def test_save_copy_does_not_run_ensure(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="x")
    assert ensures == []


def test_ensure_failure_is_reported_not_raised(docs, audit, state, monkeypatch):
    docs.ai_modified = False

    def boom(up):
        raise E3DError("bridge_missing", "no bridge", hint="h", docs_anchor="bridge_missing")

    monkeypatch.setattr(bridge_mod, "ensure_bridge", boom)
    out = run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert out["status"] == "partial" and out["bridge"]["code"] == "bridge_missing" and "ensure" in out["warning"]


def test_default_ensure_reports_missing_bridge_after_open(docs, audit, state):
    docs.ai_modified = False  # real bridge.ensure_bridge: fixture tools/list has no e3db_health
    out = run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert out["status"] == "partial" and out["bridge"]["code"] == "bridge_missing"


def test_refused_open_does_not_call_ensure(docs, audit, state, ensures):
    refusal(docs, audit, state, "open", path="C:\\m.demo3d")
    assert ensures == []


# ---- guard / audit / tool ----

def test_unknown_action_and_unknown_argument(docs, audit, state):
    err = refusal(docs, audit, state, "delete")
    assert err.code == "invalid_value" and err.did_you_mean == ["save_copy", "open", "new", "open_copy", "save"]
    with pytest.raises(E3DError) as ei:
        from service import guard
        guard.check_mutation("e3d_document", {"action": "new", "force": True})
    assert ei.value.code == "unknown_argument"


def test_every_call_is_audited_with_names_only(docs, audit, state, ensures):
    run(docs, audit, state, "save_copy", name="keep")
    refusal(docs, audit, state, "save_copy", name="mcp-base", overwrite=True)
    lines = [json.loads(l) for l in audit.path.read_text().splitlines()]
    assert [(l["tool"], l["target"], l["outcome"]) for l in lines] == [
        ("e3d_document", "keep", "ok"), ("e3d_document", "mcp-base", "refused")]
    assert lines[1]["code"] == "invalid_value"


def test_tool_returns_error_envelope_and_save_then_new_works_end_to_end(docs, tmp_path, ensures):
    app = mcp_app.build_app(Config(state_dir=tmp_path), docs.upstream())

    def call(**kw):
        res = asyncio.run(app.call_tool("e3d_document", kw))
        content = res[1] if isinstance(res, tuple) else res
        return content["result"] if isinstance(content, dict) and "result" in content else json.loads(content[0].text)

    out = call(action="save_copy", name="mcp-base", overwrite=True)
    assert out["status"] == "error" and out["code"] == "invalid_value"
    assert call(action="new")["code"] == "invalid_value"
    assert call(action="open_copy", name="work")["code"] == "unsaved_ai_changes"
    assert call(action="save_copy", name="keep")["status"] == "ok"
    assert call(action="open_copy", name="work")["status"] == "ok" and ensures == ["ensure"]


# ---- open_copy ----

def test_open_copy_copies_then_opens(docs, audit, state, ensures):
    docs.ai_modified = False
    out = run(docs, audit, state, "open_copy", name="work")
    assert out["status"] == "ok" and out["action"] == "open_copy"
    assert out["document"] == {"opened": True, "path": f"{DEMOS}\\work.demo3d", "name": "work", "template": DEFAULT_TEMPLATE}
    assert docs.written() == ["e3db_open_copy"] and ensures == ["ensure"]
    assert _open_copy_call(docs)["params"]["arguments"] == {"name": "work", "overwrite": False}


def test_open_copy_passes_template_and_overwrite(docs, audit, state, ensures):
    docs.ai_modified = False
    out = run(docs, audit, state, "open_copy", name="existing", template="D:\\t\\base.demo3d", overwrite=True)
    assert out["document"]["template"] == "D:\\t\\base.demo3d"
    assert _open_copy_call(docs)["params"]["arguments"] == {"name": "existing", "overwrite": True, "template": "D:\\t\\base.demo3d"}


def test_open_copy_refuses_mcp_base_and_existing(docs, audit, state, ensures):
    docs.ai_modified = False
    for name in ("mcp-base", "MCP-Base.demo3d"):
        assert refusal(docs, audit, state, "open_copy", name=name, overwrite=True).code == "invalid_value"
    assert docs.written() == []
    err = refusal(docs, audit, state, "open_copy", name="existing")  # bridge-side refusal: the file lives on the app host
    assert err.code == "invalid_value" and "overwrite" in err.message
    assert docs.files["existing"] == 100 and ensures == []


@pytest.mark.parametrize("name", [None, "", "a/b", "..\\x", "C:\\x", "a."])
def test_open_copy_validates_name_before_calling_anything(docs, audit, state, name):
    docs.ai_modified = False
    assert refusal(docs, audit, state, "open_copy", name=name).code == "invalid_value"
    assert docs.fake.tool_calls() == []


@pytest.mark.parametrize("template", ["", "  ", "..\\x", "a/../x.demo3d", "sub\\..\\x", "C:x", "\\x.demo3d", "/x", 5])
def test_open_copy_validates_template_before_calling_anything(docs, audit, state, template):
    docs.ai_modified = False
    assert refusal(docs, audit, state, "open_copy", name="work", template=template).code == "invalid_value"
    assert docs.fake.tool_calls() == []


@pytest.mark.parametrize("template,expected", [
    (None, None),
    ("base", "base.demo3d"),
    ("base.demo3d", "base.demo3d"),
    ("Base.DEMO3D", "Base.DEMO3D"),
    ("sub\\base", "sub\\base.demo3d"),
    ("sub/base", "sub/base.demo3d"),
    ("D:\\t\\base", "D:\\t\\base.demo3d"),
    ("\\\\srv\\share\\base.demo3d", "\\\\srv\\share\\base.demo3d"),
])
def test_validate_template_accepts_relative_and_adds_extension(template, expected):
    assert document.validate_template(template) == expected


def test_open_copy_sends_relative_template_with_extension(docs, audit, state, ensures):
    docs.ai_modified = False
    run(docs, audit, state, "open_copy", name="work", template="base")
    assert _open_copy_call(docs)["params"]["arguments"]["template"] == "base.demo3d"


def test_open_copy_bridge_resolves_relative_template_inside_e3ddemos():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    assert "ResolveTemplatePath" in src and "must stay inside e3ddemos" in src
    assert "template {tmpl} does not exist" in src


def test_open_copy_is_audited_by_name(docs, audit, state, ensures):
    docs.ai_modified = False
    run(docs, audit, state, "open_copy", name="work")
    line = json.loads(audit.path.read_text().splitlines()[-1])
    assert (line["tool"], line["target"], line["outcome"]) == ("e3d_document", "work", "ok")


def test_bridge_source_has_matching_tools_and_guards():
    src = BRIDGE_SRC.read_text(encoding="utf-8")
    for tool in ("E3dbSaveCopy", "E3dbOpenDocument", "E3dbOpenCopy", "E3dbNewDocument"):
        assert f"McpResult<string> {tool}(" in src
    assert "ResolveDemoPath(name)" in src and '"mcp-base"' in src and '"e3ddemos"' in src
    assert "e3d-ci-base.demo3d" in src and "ResolveDemoPath(name)" in src
    for feature in ("e3db_save_copy", "e3db_open_document", "e3db_open_copy", "e3db_new_document"):
        assert feature in bridge_mod.REQUIRED_FEATURES


# ---- persisted saved-since record (F20) ----

def _restart(tmp_path):
    """A new service process over the same state dir: fresh AuditLog counter and DocumentState."""
    return AuditLog(tmp_path), document.DocumentState(tmp_path)


def test_save_copy_writes_state_file_with_path_and_utc_ts(docs, tmp_path):
    from datetime import timedelta
    from service.audit import parse_ts
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    rec = json.loads((tmp_path / "document-state.json").read_text(encoding="utf-8"))
    assert set(rec) == {"document_path", "saved_ts"} and rec["document_path"] == "x"
    assert parse_ts(rec["saved_ts"]).utcoffset() == timedelta(0)


def test_failed_save_writes_no_state_file(docs, tmp_path):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    refusal(docs, audit, state, "save_copy", name="existing")
    assert not (tmp_path / "document-state.json").exists()


def test_saved_record_survives_restart(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    audit, state = _restart(tmp_path)
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_mutation_after_save_blocks_after_restart(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    audit.record("e3d_set", "Line3.Speed", "ok")
    audit, state = _restart(tmp_path)
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_uncounted_lines_after_save_do_not_block_after_restart(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    audit.record("e3d_set", "Line3.Speed", "refused", code="unknown_property")
    audit.record("e3d_status", "document", "read")
    audit, state = _restart(tmp_path)
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_other_document_path_is_not_clean_after_restart(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    audit, state = _restart(tmp_path)
    docs.status_reply = {"document": {"name": "other", "path": "other.demo3d", "ai_modified": True}}
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_unreadable_state_file_is_not_clean(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    for junk in ("{not json", "[]", json.dumps({"document_path": "x"}),
                 json.dumps({"document_path": "x", "saved_ts": "2026-01-01T00:00:00"})):
        (tmp_path / "document-state.json").write_text(junk, encoding="utf-8")
        audit, state = _restart(tmp_path)
        assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes", junk


def test_state_file_that_is_a_directory_is_not_clean(docs, tmp_path, ensures):
    (tmp_path / "document-state.json").mkdir()
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_unreadable_audit_log_is_not_clean(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    run(docs, audit, state, "save_copy", name="keep")
    for junk in (None, "garbage\n", '{"tool": "e3d_set", "outcome": "ok", "ts": "bad"}\n'):
        if junk is None:
            audit.path.unlink()
        else:
            audit.path.write_text(junk, encoding="utf-8")
        audit2, state2 = _restart(tmp_path)
        assert refusal(docs, audit2, state2, "open_copy", name="work").code == "unsaved_ai_changes", junk


def test_missing_state_file_is_no_record(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_save_copy_still_ok_when_status_path_unreadable(docs, tmp_path):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    real = docs.call

    def call(tool, a):
        if tool == "e3db_status":
            return docs._ok({"nodoc": 1})
        return real(tool, a)

    docs.call = call
    assert run(docs, audit, state, "save_copy", name="keep")["status"] == "ok"
    assert not (tmp_path / "document-state.json").exists()


def test_build_app_loads_state_from_config_state_dir(tmp_path):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    state.mark_saved(0, "x", "2026-01-01T00:00:00.000+00:00")
    assert document.DocumentState(tmp_path).file_path == "x"
    src = (Path(__file__).resolve().parents[1] / "mcp_app.py").read_text(encoding="utf-8")
    assert "DocumentState(config.state_dir)" in src


# ---- bridge install on open/open_copy is not unsaved AI work ----

def test_open_ensure_on_clean_doc_stays_clean(docs, audit, state, ensures):
    docs.ai_modified = False
    run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert state.saved_at == audit.mutations and state.clean(audit, "x") is True


def test_open_ensure_not_marked_when_status_unreadable(docs, audit, state, ensures, monkeypatch):
    docs.ai_modified = False
    # the pre-open check passes; the status read before ensure then has no ai_modified: fail closed
    monkeypatch.setattr(document, "_wait_for_upstream", lambda up: setattr(docs, "status_reply", {"document": {}}))
    run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert state.saved_at is None


def test_open_ensure_failure_not_marked(docs, audit, state, monkeypatch):
    docs.ai_modified = False
    monkeypatch.setattr(bridge_mod, "ensure_bridge", lambda up: (_ for _ in ()).throw(
        E3DError("bridge_missing", "no bridge", hint="h", docs_anchor="bridge_missing")))
    run(docs, audit, state, "open", path="C:\\m.demo3d")
    assert state.saved_at is None


def test_mark_clean_persists_reason(tmp_path):
    st = document.DocumentState(tmp_path)
    st.mark_clean(3, "C:\\d.demo3d", "2026-01-01T00:00:00.000+00:00", reason="bridge_install")
    data = json.loads((tmp_path / document.STATE_FILENAME).read_text())
    assert data == {"document_path": "C:\\d.demo3d", "saved_ts": "2026-01-01T00:00:00.000+00:00",
                    "reason": "bridge_install"}
    assert st.saved_at == 3
    again = document.DocumentState(tmp_path)
    assert again.file_reason == "bridge_install" and again.file_path == "C:\\d.demo3d" and not again.file_unreadable
    st.mark_saved(4, "C:\\d.demo3d", "2026-01-02T00:00:00.000+00:00")  # a plain save carries no reason
    assert "reason" not in json.loads((tmp_path / document.STATE_FILENAME).read_text())


# ---- open_copy gate: no service write since the document was opened (bridge 0.11.0) ----

START = "2026-11-24T10:00:00.1234567+00:00"  # the bridge's "o" format carries 7 fractional digits


def _session(tmp_path) -> Dict[str, Any]:
    return json.loads((tmp_path / document.SESSION_FILENAME).read_text(encoding="utf-8"))


def _gated(docs, tmp_path):
    """A service over ``tmp_path`` with a started app and a fresh AI-modified document that only the file made so."""
    docs.process_started = START
    audit = AuditLog(tmp_path)
    audit.record("e3d_status", "document", "read")  # a readable audit log with no writes
    return audit, document.DocumentState(tmp_path)


def test_counts_as_document_write_excludes_bridge_only():
    from service.audit import counts_as_document_write, counts_as_mutation
    assert counts_as_document_write("e3d_set", "ok") and counts_as_document_write("e3d_scene", "error")
    assert not counts_as_document_write("e3d_bridge", "ok") and not counts_as_document_write("e3d_bridge", "error")
    assert not counts_as_document_write("e3d_set", "refused") and not counts_as_document_write("e3d_status", "read")
    assert not counts_as_document_write("e3d_document", "ok")
    assert counts_as_mutation("e3d_bridge", "ok")


def test_writes_after_counts_document_writes_only(tmp_path):
    from datetime import datetime, timezone
    audit = AuditLog(tmp_path)
    audit.record("e3d_bridge", "ensure", "ok")
    audit.record("e3d_document", "x", "ok")
    audit.record("e3d_set", "A.B", "refused")
    audit.record("e3d_status", "document", "read")
    assert audit.writes_after(datetime(2000, 1, 1, tzinfo=timezone.utc)) == 0
    assert audit.mutations_after(datetime(2000, 1, 1, tzinfo=timezone.utc)) == 1
    audit.record("e3d_set", "A.B", "ok")
    assert audit.writes_after(datetime(2000, 1, 1, tzinfo=timezone.utc)) == 1
    assert audit.writes_after(datetime(2999, 1, 1, tzinfo=timezone.utc)) == 0


def test_writes_after_fails_closed_on_unreadable_log(tmp_path):
    from datetime import datetime, timezone
    old = datetime(2000, 1, 1, tzinfo=timezone.utc)
    audit = AuditLog(tmp_path)
    with pytest.raises(OSError):
        audit.writes_after(old)  # missing file
    for junk in ("garbage\n", "[]\n", '{"tool": "e3d_set", "outcome": "ok", "ts": "bad"}\n'):
        audit.path.write_text(junk, encoding="utf-8")
        with pytest.raises(ValueError):
            audit.writes_after(old)


def test_read_document_status_returns_parsed_process_start(docs):
    from datetime import timedelta
    docs.process_started = START
    unsaved, path, started = document.read_document_status(docs.upstream())
    assert unsaved is True and path == "x" and started.utcoffset() == timedelta(0) and started.year == 2026
    for bad in ("absent", None, "yesterday", 5, "2026-11-24T10:00:00"):
        docs.process_started = bad
        assert document.read_document_status(docs.upstream())[2] is None, bad


def test_open_copy_allowed_when_no_service_write_since_process_start(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_bridge", "ensure", "ok")  # the bridge install is not a document write
    audit.record("e3d_status", "document", "read")
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"


def test_open_copy_refused_when_a_write_follows_process_start(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_set", "Line3.Speed", "ok")
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_gate_message_is_unchanged(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_set", "Line3.Speed", "ok")
    err = refusal(docs, audit, state, "open", path="C:\\m.demo3d")
    assert str(err.message) == "The open document has unsaved AI changes; open would discard them. Nothing was changed."


def test_missing_process_start_fails_closed(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    audit.record("e3d_status", "document", "read")  # a readable audit log with no writes
    for bad in ("absent", None, "garbage"):
        docs.process_started = bad
        assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes", bad
    assert docs.written() == []


def test_audit_read_error_fails_closed(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.path.unlink()  # no audit.jsonl at all
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"
    audit.path.write_text("garbage\n", encoding="utf-8")
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_open_writes_session_record_and_raises_since(docs, tmp_path, ensures):
    from service.audit import parse_ts
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_set", "Line3.Speed", "ok")  # a write before the open: this document had unsaved AI work
    import time
    time.sleep(0.01)  # PRD 0033: a same-millisecond write counts as at/after the open, so keep it strictly earlier
    state.mark_saved(audit.mutations, "x", "2026-11-24T11:00:00.000+00:00")
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"
    rec = _session(tmp_path)
    assert set(rec) == {"process_started_utc", "opened_ts"}
    assert parse_ts(rec["process_started_utc"]) == parse_ts(START) and parse_ts(rec["opened_ts"]).utcoffset().total_seconds() == 0
    assert not (tmp_path / (document.SESSION_FILENAME + ".tmp")).exists()
    # the earlier write precedes opened_ts, so a restarted service lets the new document through again
    audit, state = _restart(tmp_path)
    state.file_path = None  # no save record: only the session record can allow
    assert run(docs, audit, state, "open_copy", name="work2")["status"] == "ok"


def test_write_after_open_blocks_even_with_session_record(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    run(docs, audit, state, "open_copy", name="work")
    import time
    time.sleep(0.01)  # audit timestamps have millisecond resolution
    audit.record("e3d_set", "Line3.Speed", "ok")
    audit, state = _restart(tmp_path)
    assert refusal(docs, audit, state, "open_copy", name="work2").code == "unsaved_ai_changes"


def test_session_record_for_another_process_does_not_raise_since(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_set", "Line3.Speed", "ok")
    (tmp_path / document.SESSION_FILENAME).write_text(
        json.dumps({"process_started_utc": "2026-11-23T10:00:00+00:00", "opened_ts": "2999-01-01T00:00:00+00:00"}),
        encoding="utf-8")
    state = document.DocumentState(tmp_path)  # different process start: since stays the process start
    assert refusal(docs, audit, state, "open_copy", name="work").code == "unsaved_ai_changes"


def test_no_session_record_when_process_start_unreadable(docs, tmp_path, ensures):
    audit, state = AuditLog(tmp_path), document.DocumentState(tmp_path)
    docs.ai_modified = False
    docs.process_started = None
    run(docs, audit, state, "open_copy", name="work")
    assert not (tmp_path / document.SESSION_FILENAME).exists()


def test_refused_open_writes_no_session_record(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_set", "Line3.Speed", "ok")
    refusal(docs, audit, state, "open_copy", name="work")
    assert not (tmp_path / document.SESSION_FILENAME).exists()


def test_unreadable_session_file_is_ignored(docs, tmp_path, ensures):
    (tmp_path / document.SESSION_FILENAME).mkdir()
    state = document.DocumentState(tmp_path)
    assert state.session_opened_ts is None
    for junk in ("{not json", "[]", json.dumps({"process_started_utc": START}),
                 json.dumps({"process_started_utc": START, "opened_ts": "2026-01-01T00:00:00"})):
        (tmp_path / document.SESSION_FILENAME).rmdir() if (tmp_path / document.SESSION_FILENAME).is_dir() else None
        (tmp_path / document.SESSION_FILENAME).write_text(junk, encoding="utf-8")
        state = document.DocumentState(tmp_path)
        assert state.session_opened_ts is None and state.session_process_started is None, junk
    docs.process_started = START
    audit = AuditLog(tmp_path)
    audit.record("e3d_status", "document", "read")
    assert run(docs, audit, state, "open_copy", name="work")["status"] == "ok"  # falls back to the process start


def test_bridge_install_after_open_copy_is_marked_clean(docs, tmp_path, ensures):
    audit, state = _gated(docs, tmp_path)
    run(docs, audit, state, "open_copy", name="work")
    assert state.saved_at == audit.mutations and json.loads((tmp_path / document.STATE_FILENAME).read_text())["reason"] == "bridge_install"


def test_clean_before_install_uses_the_write_rule(docs, tmp_path):
    audit, state = _gated(docs, tmp_path)
    audit.record("e3d_status", "document", "read")
    assert document.clean_before_install(docs.upstream(), audit, state) == (True, "x")
    audit.record("e3d_set", "Line3.Speed", "ok")
    assert document.clean_before_install(docs.upstream(), audit, state) == (False, "x")
