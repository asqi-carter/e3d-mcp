"""e3d_pid ``record`` with Tanks and Pipes and ``reset: true`` runs the start sequence after the reset (PRD 0021, E19).

``pid_tp_push.start`` and ``trend.record`` are replaced by recorders (monkeypatch on the names ``service.pid`` calls), so
nothing here needs a model. The graph and sidecar are the neutralisation unit of ``fixtures/tp``.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest

from service import mcp_app, pid, pid_tp_push, process_solve, trend
from service.config import Config
from service.errors import E3DError

FIXTURES = Path(__file__).parent / "fixtures" / "tp"
GRAPH = "neutralise_unit.graph.json"
PARAMS = "neutralise_unit.params.json"
TP = "tanks_and_pipes"
GROUP = "PID_neutralise_unit"

START_OK = {"status": "ok", "action": "start", "group": GROUP,
            "steps": [{"step": "reset", "tool": "e3db_reset_safe", "writes": [], "skipped": [], "verified": True}]}
START_BAD = {"status": "unverified", "action": "start", "group": GROUP,
             "steps": [{"step": "reset", "tool": "e3db_reset_safe", "writes": [], "skipped": [], "verified": True}],
             "stopped_at": "activate"}
RECORD_OK = {"status": "ok", "name": "run1", "path": "trends/run1.csv", "rows": 21, "columns": ["t_s"], "duration_s": 10.0,
             "sample_s": 0.5, "events": 0, "read_errors": [], "wall_ms": 5, "complete": True, "property_reads": 21}


def make_spec(**over: Any) -> Dict[str, Any]:
    spec = {"name": "run1", "duration_s": 10, "sample_s": 0.5, "reset": True,
            "properties": [{"visual": f"{GROUP}__TK-202", "property": "Level", "column": "tk202_level"}]}
    spec.update(over)
    return spec


class Recorders:
    """Replacements for ``pid_tp_push.start`` and ``trend.record`` that log each call in one shared order."""

    def __init__(self, start_result: Dict[str, Any]) -> None:
        self.order: List[str] = []
        self.starts: List[Dict[str, Any]] = []
        self.records: List[Dict[str, Any]] = []
        self.start_result = start_result

    def start(self, up: Any, prep: Any, group: Any, params: Any = None, solution: Any = None) -> Dict[str, Any]:
        self.order.append("start")
        self.starts.append({"prep": prep, "group": group, "params": params, "solution": solution})
        return dict(self.start_result)

    def record(self, up: Any, config: Any, spec: Any, **kw: Any) -> Dict[str, Any]:
        self.order.append("record")
        self.records.append(dict(spec))
        return dict(RECORD_OK)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    (data / "pid").mkdir(parents=True)
    for name in (GRAPH, PARAMS):
        shutil.copy(FIXTURES / name, data / "pid" / name)
    return Config(state_dir=tmp_path / "state", data_dir=data)


def install(monkeypatch: pytest.MonkeyPatch, start_result: Dict[str, Any] = START_OK) -> Recorders:
    rec = Recorders(start_result)
    monkeypatch.setattr(pid_tp_push, "start", rec.start)
    monkeypatch.setattr(trend, "record", rec.record)
    return rec


def call(cfg: Config, **args: Any) -> Dict[str, Any]:
    """One ``e3d_pid`` call through the real app; ``up`` is never used because both model calls are replaced."""
    out = asyncio.run(mcp_app.build_app(cfg, object()).call_tool("e3d_pid", args))
    content = out[0] if isinstance(out, tuple) else out
    return json.loads(content[0].text)


def refused(cfg: Config, **args: Any) -> Dict[str, Any]:
    """The error envelope of a refused call (the app turns an ``E3DError`` into a result with ``code``)."""
    try:
        return call(cfg, **args)
    except Exception as exc:  # the tool layer may raise the refusal instead
        return {"code": getattr(exc, "code", None) or str(exc), "message": str(exc)}


def test_record_tp_reset_runs_start_then_records_without_reset(cfg, monkeypatch):
    rec = install(monkeypatch)
    spec = make_spec()
    out = call(cfg, action="record", graph_file=GRAPH, params_file=PARAMS, parts_source=TP, spec=spec)
    assert rec.order == ["start", "record"]
    assert rec.starts[0]["group"] is None and rec.starts[0]["params"] is not None
    assert isinstance(rec.starts[0]["solution"], process_solve.Solution)
    assert rec.records[0]["reset"] is False
    assert {k: v for k, v in rec.records[0].items() if k != "reset"} == {k: v for k, v in spec.items() if k != "reset"}
    assert out["status"] == "ok" and out["action"] == "record" and out["name"] == "run1" and out["rows"] == 21
    assert out["start"] == START_OK
    assert spec["reset"] is True  # the caller's spec is not changed


def test_record_tp_start_not_ok_records_nothing(cfg, monkeypatch):
    rec = install(monkeypatch, START_BAD)
    out = call(cfg, action="record", graph_file=GRAPH, params_file=PARAMS, parts_source=TP, spec=make_spec())
    assert rec.order == ["start"] and rec.records == []
    assert out == {"status": "unverified", "action": "record", "recorded": False, "start": START_BAD}


def test_record_tp_reset_needs_graph_and_params(cfg, monkeypatch):
    rec = install(monkeypatch)
    for extra in ({"params_file": PARAMS}, {"graph_file": GRAPH}, {}):
        out = refused(cfg, action="record", parts_source=TP, spec=make_spec(), **extra)
        assert out["code"] == "invalid_value", out
        assert "start sequence" in out["message"]
    assert rec.order == []


def test_record_tp_bad_spec_refused_before_start(cfg, monkeypatch):
    rec = install(monkeypatch)
    out = refused(cfg, action="record", graph_file=GRAPH, params_file=PARAMS, parts_source=TP,
                  spec=make_spec(sample_s=0.1))
    assert out["code"] == "invalid_value" and "sample_s" in out["message"]
    assert rec.order == []
    # a bad spec is reported before the missing graph, too
    out = refused(cfg, action="record", parts_source=TP, spec=make_spec(duration_s=-1))
    assert out["code"] == "invalid_value" and "duration_s" in out["message"]
    assert rec.order == []


@pytest.mark.parametrize("reset", [False, None])
def test_record_tp_reset_false_unchanged(cfg, monkeypatch, reset):
    rec = install(monkeypatch)
    spec = make_spec()
    if reset is None:
        del spec["reset"]
    else:
        spec["reset"] = reset
    out = call(cfg, action="record", parts_source=TP, spec=spec)  # no graph or sidecar needed
    assert rec.order == ["record"] and rec.records == [spec]
    assert out["status"] == "ok" and out["action"] == "record" and "start" not in out


def test_record_primitive_unchanged(cfg, monkeypatch):
    rec = install(monkeypatch)
    spec = make_spec()
    out = call(cfg, action="record", spec=spec)
    assert rec.order == ["record"] and rec.records == [spec]  # reset stays true: the primitive source has no start
    assert out["status"] == "ok" and out["action"] == "record" and "start" not in out
    out = call(cfg, action="record", graph_file=GRAPH, params_file=PARAMS, parts_source="primitive", spec=spec)
    assert rec.order == ["record", "record"] and "start" not in out


def test_record_tp_reset_with_spec_json_text_and_timeout(cfg, monkeypatch):
    rec = install(monkeypatch)
    call(cfg, action="record", graph_file=GRAPH, params_file=PARAMS, parts_source=TP, spec=json.dumps(make_spec()),
         timeout_s=30)
    assert rec.order == ["start", "record"]
    assert rec.records[0]["reset"] is False and rec.records[0]["timeout_s"] == 30


def test_arguments_are_unchanged():
    assert "record" in pid.PID_ACTIONS and "spec" in pid.ARGUMENTS and len(pid.ARGUMENTS) == 27
    assert E3DError  # the refusal type the tests above rely on
