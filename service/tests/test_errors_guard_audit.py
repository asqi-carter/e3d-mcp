"""Typed errors, mutation guard and audit log."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.errors import ERROR_CODES, E3DError  # noqa: E402
from service.guard import NOTHING_WRITTEN, check_mutation, check_upstream_tool  # noqa: E402
from service.upstream import Upstream  # noqa: E402


def test_to_dict_envelope():
    e = E3DError("tag_not_found", "No tag.", "Check list.", "tag_not_found")
    assert e.to_dict() == {
        "code": "tag_not_found", "message": "No tag.", "hint": "Check list.",
        "docs_anchor": "tag_not_found",
    }
    full = E3DError("invalid_value", "m", "h", "a", did_you_mean=["x"], state={"k": 1}).to_dict()
    assert full["did_you_mean"] == ["x"] and full["state"] == {"k": 1}


def test_unknown_code_rejected():
    with pytest.raises(ValueError):
        E3DError("made_up", "m", "h", "a")


def test_unknown_argument_has_did_you_mean():
    with pytest.raises(E3DError) as ei:
        check_mutation("e3d_set", {"visual": "Line3", "propertys": {"Speed": 1}})
    err = ei.value
    assert err.code == "unknown_argument"
    assert err.did_you_mean and "properties" in err.did_you_mean
    assert err.message.endswith(NOTHING_WRITTEN)


def test_valid_mutation_args_pass():
    check_mutation("e3d_set", {"visual": "Line3", "properties": {"Speed": 1}, "dry_run": True})
    check_mutation("e3d_bridge", {})


def test_unregistered_tool_fails_closed():
    with pytest.raises(ValueError):
        check_mutation("e3d_nope", {})


def test_document_reset_forbidden_with_hint():
    with pytest.raises(E3DError) as ei:
        check_upstream_tool("document_reset")
    assert ei.value.code == "forbidden_upstream_tool"
    assert 'e3d_run(action="reset")' in ei.value.hint
    assert ei.value.message.endswith(NOTHING_WRITTEN)
    with pytest.raises(E3DError) as ei2:
        check_mutation("document_reset", {})
    assert ei2.value.code == "forbidden_upstream_tool"
    check_upstream_tool("find_visual")


def test_upstream_call_document_reset_refused_before_http():
    fake = FakeUpstream()
    up = Upstream("http://fake/mcp", client=fake.client())
    with pytest.raises(E3DError) as ei:
        up.call("document_reset", {})
    assert ei.value.code == "forbidden_upstream_tool"
    assert 'e3d_run(action="reset")' in ei.value.hint
    assert fake.requests == []


def test_audit_one_line_per_mutation(tmp_path):
    log = AuditLog(tmp_path / "state")
    assert log.record("e3d_set", "Line3.Speed", "ok", ms=12.34)
    assert log.record("e3d_set", "Line3.Nope", "refused", code="unknown_property", ms=1)
    lines = (tmp_path / "state" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    a, b = (json.loads(l) for l in lines)
    assert set(a) == {"ts", "tool", "target", "outcome", "ms"}
    assert a["target"] == "Line3.Speed" and a["outcome"] == "ok" and a["ms"] == 12.3
    assert set(b) == {"ts", "tool", "target", "outcome", "code", "ms"}
    assert b["code"] == "unknown_property"


def test_audit_records_no_values(tmp_path):
    import inspect

    params = set(inspect.signature(AuditLog.record).parameters)
    assert params == {"self", "tool", "target", "outcome", "code", "ms"}
    log = AuditLog(tmp_path)
    log.record("e3d_set", "Line3.Speed", "ok")
    entry = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8"))
    assert "value" not in json.dumps(entry).lower()


def test_audit_write_failure_counted_not_raised(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    log = AuditLog(blocker)  # state_dir is a file: mkdir/open must fail
    assert log.record("e3d_set", "Line3.Speed", "ok") is False
    assert log.record("e3d_set", "Line3.Speed", "ok") is False
    assert log.failures == 2


# ---- unknown e3db_* tool replies: bridge_missing vs bridge_outdated ----

ENSURE_HINT = 'run e3d_bridge(action="ensure")'


class _NoToolUpstream:
    """Upstream whose ``tools/list`` is ``tool_names`` and whose every call is an unknown-tool failure."""

    def __init__(self, tool_names, list_fails=False):
        self.tool_names = tool_names
        self.list_fails = list_fails
        self.calls = []

    def list_tools(self, timeout_s=None):
        if self.list_fails:
            raise E3DError("upstream_down", "tools/list failed", "retry", "upstream_down")
        return [{"name": n} for n in self.tool_names]

    def call(self, tool, args=None, timeout_s=None):
        from service.upstream import UpstreamResult

        self.calls.append(tool)
        msg = f"Unknown tool: {tool}"
        return UpstreamResult(ok=False, error_message=msg, raw_text=msg, is_error=True)


def _core_get(up):
    from service import core

    core.get_props(up, "Line3", ["Speed"])


def _build_call(up):
    from service import build

    build._call(up, "e3db_census", {}, "census")


def _observe_shot(up):
    from service import observe

    observe.run_observe(up, "screenshot")


def _tags_status(up):
    from service import tags

    tags._bridge(up, "e3db_status", {})


def _document_open_copy(up):
    from service import document

    document.run_document(up, AuditLog(Path(".")), document.DocumentState(), "open_copy", name="work")


UNKNOWN_TOOL_CALLERS = [_core_get, _build_call, _observe_shot, _tags_status, _document_open_copy]


@pytest.mark.parametrize("caller", UNKNOWN_TOOL_CALLERS, ids=lambda f: f.__name__)
def test_unknown_e3db_tool_without_health_is_bridge_missing(caller, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = _NoToolUpstream(["enumerate_document", "get_scripts"])
    with pytest.raises(E3DError) as ei:
        caller(up)
    assert ei.value.code == "bridge_missing"
    assert ei.value.docs_anchor == "bridge_missing"
    assert ENSURE_HINT in ei.value.hint


@pytest.mark.parametrize("caller", UNKNOWN_TOOL_CALLERS, ids=lambda f: f.__name__)
def test_unknown_e3db_tool_with_health_is_bridge_outdated(caller, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = _NoToolUpstream(["enumerate_document", "e3db_health"])
    with pytest.raises(E3DError) as ei:
        caller(up)
    assert ei.value.code == "bridge_outdated"
    assert ei.value.docs_anchor == "bridge_outdated"
    assert ENSURE_HINT in ei.value.hint


def test_unknown_tool_classification_falls_back_to_outdated_without_a_tool_list():
    from service import core

    msg = "Unknown tool: e3db_view_shot"
    assert core.bridge_error(msg).code == "bridge_outdated"  # no upstream to ask
    failing = _NoToolUpstream([], list_fails=True)
    err = core.bridge_error(msg, upstream=failing)
    assert err.code == "bridge_outdated" and ENSURE_HINT in err.hint


def test_unknown_non_bridge_tool_and_coded_errors_are_not_reclassified():
    from service import core

    up = _NoToolUpstream([])  # no e3db_health, yet these are not unknown e3db_* replies
    assert core.bridge_error("Unknown tool: enumerate_document", upstream=up).code == "bridge_outdated"
    assert core.bridge_error("invalid_value: bad. Nothing was written.", upstream=up).code == "invalid_value"
    assert core.bridge_error("timed out", upstream=up).code == "app_not_responding"
