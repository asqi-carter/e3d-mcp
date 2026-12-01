"""e3d_replay against a stateful fake of the bridge (get_props, set_many, run_for, view_shot, reset) and model time."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import guard, replay  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import UpstreamResult  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_DIR = FIXTURES / "replay"
GRID = 1 / 32


class FakeModel:
    """Models the bridge tools e3d_replay uses, with model time that only moves through run_for. Records every call."""

    def __init__(self) -> None:
        self.t = 5.0  # the model is found somewhere past zero
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.props: Dict[str, Dict[str, Dict[str, Any]]] = {
            "Source1": {"ReleaseRate": {"value": "9", "type": "Double", "ro": False}},
            "Belt1": {"Speed": {"value": "1", "type": "Double", "ro": False}, "IsMotorOn": {"value": "true", "type": "Boolean", "ro": True}},
            "StateLabel": {"Text": {"value": "?", "type": "String", "ro": False}},
            "Lamp1": {"Color": {"value": "Blue", "type": "Color", "ro": False}},
        }
        self.history: List[Tuple[float, str, str, str]] = []  # (model time, visual, property, value) per write
        self.camera = ("(0,5,10)", "(0,0,0)")
        self.bad_readback: set = set()       # (visual, property) whose read-back differs
        self.short_by = 0.0                  # run_for stops this far short of its target
        self.fail_run_call: Optional[int] = None  # 1-based run_for call that fails with a bridge error
        self.run_calls = 0
        self.wall = 0.0                      # fake wall clock, advanced by every run_for
        self.wall_per_run = 0.0
        self.mb = 1000.0
        self.view_restore = None  # reply field of e3db_view_shot; None omits it

    def count(self, tool: str) -> int:
        return sum(1 for c in self.calls if c[0] == tool)

    def args(self, tool: str) -> List[Dict[str, Any]]:
        return [a for t, a in self.calls if t == tool]

    def value(self, visual: str, prop: str) -> str:
        return self.props[visual][prop]["value"]

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, timeout_s: float = 30.0) -> UpstreamResult:
        args = json.loads(json.dumps(args or {}))
        self.calls.append((tool, args))
        try:
            value = getattr(self, "t_" + tool)(args)
        except LookupError as exc:
            return UpstreamResult(ok=False, error_message=str(exc.args[0]), is_error=True)
        if isinstance(value, UpstreamResult):
            return value
        text = json.dumps(value)
        return UpstreamResult(ok=True, value=text, raw_text=text)

    def _visual(self, name: str, tail: str):
        if name not in self.props:
            raise LookupError(f"unknown_argument: Visual '{name}' not found. Use find_visual or enumerate_document to get the exact name.{tail}")
        return self.props[name]

    def t_enumerate_document(self, a):
        return [{"Name": n, "Id": n} for n in self.props]

    def t_e3db_get_props(self, a):
        v = self._visual(a["visual"], "")
        out = {}
        for p in a["properties"]:
            if p not in v:
                raise LookupError(f"unknown_property: Property '{p}' not found on '{a['visual']}'. Available: [{', '.join(v)}]. Nothing was read.")
            out[p] = {"value": v[p]["value"], "type": v[p]["type"], "read_only": v[p]["ro"]}
        return out

    def t_e3db_set_many(self, a):
        # resolve everything first, write nothing on any refusal
        merged: Dict[str, Dict[str, str]] = {}
        for w in a["writes"]:
            self._visual(w["visual"], " Nothing was written.")
            merged.setdefault(w["visual"], {}).update(w["properties"])
        for vn, props in merged.items():
            for p in props:
                v = self.props[vn]
                if p not in v:
                    raise LookupError(f"unknown_property: Property '{p}' not found on '{vn}'. Available: [{', '.join(v)}]. Nothing was written.")
                if v[p]["ro"]:
                    raise LookupError(f"readonly_property: '{vn}.{p}' is read-only. Nothing was written.")
        out = []
        for vn, props in merged.items():
            results = []
            for p, text in props.items():
                before = self.props[vn][p]["value"]
                self.props[vn][p]["value"] = "X" if (vn, p) in self.bad_readback else text
                self.history.append((self.t, vn, p, text))
                ok = (vn, p) not in self.bad_readback
                results.append({"property": p, "before": before, "after": self.props[vn][p]["value"], "written": True,
                                "verified": ok, "error": None if ok else f"wrote {text} but read back X"})
            out.append({"visual": vn, "results": results})
        return out

    def t_e3db_run_for(self, a):
        self.run_calls += 1
        if self.fail_run_call == self.run_calls:
            raise LookupError("app_not_responding: run_for timed out after 5s wall")
        self.wall += self.wall_per_run
        t0, secs = self.t, a["seconds"]
        on_grid = abs(secs / GRID - round(secs / GRID)) < 1e-9
        self.t = t0 + secs - self.short_by if on_grid else t0
        status = "reached" if self.short_by == 0 and on_grid else "stalled"
        return {"status": status, "run_to_time": True, "t0": t0, "t1": self.t, "target": t0 + secs, "wall_ms": 1, "mode": a["mode"]}

    def t_e3db_reset_safe(self, a):
        self.t = 0.0
        return {"time": 0.0}

    def t_e3db_view_shot(self, a):
        self.mb += 10
        reply = {"path": "C:\\Docs\\" + a["savePath"], "width": a["width"], "height": a["height"], "bytes": 1234, "private_mb": self.mb}
        if self.view_restore is not None:
            reply["view_restore"] = self.view_restore
        return reply

    restore_ok = True

    def t_e3db_view_restore(self, a):
        return {"view_restore": {"ok": self.restore_ok, "size": a["preSize"], "pre_size": a["preSize"], "toggles": 1, "attempts": 1,
                                 "error": None if self.restore_ok else "Settings.Resolution 1x1 differs from pre_size"}}

    def t_e3db_view(self, a):
        self.camera = (a.get("position", a.get("focus", "")), a.get("target", ""))
        return {"camera": {"position": self.camera[0], "target": self.camera[1]}}


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    (data / "replay").mkdir(parents=True)
    shutil.copy(FIXTURE_DIR / "window.csv", data / "replay" / "window.csv")
    shutil.copy(FIXTURE_DIR / "mapping.json", data / "replay" / "mapping.json")
    (data / "views").mkdir()
    shutil.copy(FIXTURES / "views" / "inspection.json", data / "views" / "inspection.json")
    cfg = Config(state_dir=tmp_path / "state", data_dir=data)
    return FakeModel(), AuditLog(cfg.state_dir), cfg


def go(env, action="run", **kw):
    model, audit, cfg = env
    kw.setdefault("csv", "window.csv")
    if "mapping" not in kw:
        kw.setdefault("mapping_file", "mapping")
    return replay.run_replay(model, audit, cfg, action, **kw)


def log_lines(result) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in Path(result["log"]).read_text(encoding="utf-8").splitlines()]


def write_csv(env, rows: List[str], header: str = "timestamp,parts_in,parts_out,line_state") -> None:
    (env[2].data_dir / "replay" / "window.csv").write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")


# ---- fixtures ----

def test_fixture_window_has_thirty_rows_one_stop_and_the_columns_the_task_names():
    lines = (FIXTURE_DIR / "window.csv").read_text().splitlines()
    header = lines[0].split(",")
    assert len(lines) == 31 and len(header) == 7
    rows = [dict(zip(header, ln.split(","))) for ln in lines[1:]]
    stopped = [i for i, r in enumerate(rows) if r["line_state"] == "3"]
    assert stopped and 0 < stopped[0] and stopped[-1] < 29 and stopped == list(range(stopped[0], stopped[-1] + 1))
    assert {rows[i]["parts_in"] for i in stopped} == {rows[stopped[0]]["parts_in"]}  # counters stand still in the stop
    mapping = json.loads((FIXTURE_DIR / "mapping.json").read_text())
    assert [s["kind"] for s in mapping["signals"]] == ["delta", "rising", "lookup", "lookup"]
    assert replay._mapping_problems(mapping)[1] == []


# ---- check ----

def test_check_reads_header_counts_rows_resolves_targets_and_writes_nothing(env):
    model = env[0]
    out = go(env, "check")
    assert out["status"] == "ok" and out["rows"] == 30 and out["problems"] == []
    assert out["columns"][0] == "timestamp"
    assert out["unused_columns"] == ["fault_code", "status_text", "operator_note"]
    assert [p["column"] for p in out["plan"]] == ["parts_in", "parts_out", "line_state", "line_state"]
    t = out["plan"][1]["targets"][0]
    assert t == {"visual": "Belt1", "property": "Speed", "exists": True, "read_only": False, "type": "Double", "value": "1"}
    assert model.count("e3db_get_props") == 4  # one per visual
    assert set(model.args("e3db_get_props")[0]) == {"visual", "properties"}
    assert {c[0] for c in model.calls} == {"e3db_get_props"} and model.t == 5.0


def test_check_reports_missing_columns_unknown_visuals_unknown_properties_and_read_only(env):
    m = {"time_column": "when", "signals": [
        {"column": "nope", "kind": "value", "targets": [{"visual": "Source1", "property": "ReleaseRate"}]},
        {"column": "parts_in", "kind": "value", "targets": [{"visual": "Ghost", "property": "Speed"}, {"visual": "Belt1", "property": "IsMotorOn"}]},
        {"column": "parts_out", "kind": "value", "targets": [{"visual": "Lamp1", "property": "Brightness"}]}]}
    out = go(env, "check", mapping=m)
    assert out["status"] == "invalid"
    text = " ".join(out["problems"])
    assert "time_column 'when'" in text and "'nope'" in text and "Ghost" in text and "read-only" in text and "Brightness" in text
    targets = {(t["visual"], t["property"]): t for p in out["plan"] for t in p["targets"]}
    assert targets[("Ghost", "Speed")]["exists"] is False
    assert targets[("Belt1", "IsMotorOn")]["read_only"] is True
    assert targets[("Lamp1", "Brightness")]["exists"] is False
    assert env[0].count("e3db_set_many") == 0


def test_check_lists_what_the_mapping_cannot_turn_into_values(env):
    write_csv(env, ["t0,1,1,1", "t1,2,2,9", "t2,x,3,2"])
    out = go(env, "check")
    assert out["rows"] == 3
    assert {(u["row"], u["column"], u["reason"]) for u in out["unmatched"]} == {
        (1, "line_state", "no entry in the lookup table"), (2, "parts_in", "not a number")}


def test_check_with_a_bad_mapping_lists_problems_and_calls_nothing(env):
    out = go(env, "check", mapping={"signals": [{"column": "a", "kind": "delta", "targets": []}], "step_s": 0, "x": 1})
    assert out["status"] == "invalid" and len(out["problems"]) >= 4
    assert env[0].calls == []


# ---- run: the whole window ----

def test_run_replays_all_thirty_rows_with_changed_writes_only_and_exact_time(env):
    model = env[0]
    out = go(env, reset=True)
    assert out["status"] == "ok" and out["rows_done"] == 30 and out["next_row"] == 30 and out["stopped"] == "end"
    assert out["model_t"] == [0.0, 30.0] and model.t == 30.0
    assert out["unverified"] == [] and out["unmatched"] == []
    assert out["unused_columns"] == ["fault_code", "status_text", "operator_note"]
    assert out["frames"] == {"count": 0, "first": None, "last": None} and "memory" not in out
    # row 0 writes all four targets; the label and lamp change only at the state changes (rows 2, 14, 20)
    label = [(t, v) for t, vn, p, v in model.history if vn == "StateLabel"]
    assert label == [(0.0, "Starting"), (2.0, "Running"), (14.0, "Stopped"), (20.0, "Running")]
    lamp = [v for t, vn, p, v in model.history if vn == "Lamp1"]
    assert lamp == ["Yellow", "Green", "Red", "Green"]
    assert out["writes"] == len(model.history)
    assert model.count("e3db_set_many") < 30          # rows with nothing changed make no call
    assert model.count("e3db_run_for") == 30 and all(a["seconds"] == 1 for a in model.args("e3db_run_for"))
    assert model.count("e3db_view_shot") == 0
    # at most one set_many per row, grouped per visual
    first = model.args("e3db_set_many")[0]
    assert first["dryRun"] is False and sorted(w["visual"] for w in first["writes"]) == ["Belt1", "Lamp1", "Source1", "StateLabel"]
    assert model.value("StateLabel", "Text") == "Running" and model.value("Lamp1", "Color") == "Green"


def test_delta_and_rising_values(env):
    model = env[0]
    go(env, reset=True)
    rate = {t: v for t, vn, p, v in model.history if vn == "Source1"}
    assert rate[0.0] == "0"          # first row: the required first
    assert rate[1.0] == "180"        # (5 - 2) * 60
    assert 2.0 not in rate           # (8 - 5) * 60 = 180 again: an unchanged value is not written twice
    assert rate[14.0] == "0"         # the stop: counter did not move
    assert rate[20.0] == "120"       # (40 - 38) * 60
    speed = {t: v for t, vn, p, v in model.history if vn == "Belt1"}
    assert speed[0.0] == "0"         # row 0 has nothing to compare with
    assert speed[1.0] == "0.5"       # parts_out grew
    assert speed[14.0] == "0" and speed[20.0] == "0.5"


def test_the_log_has_one_line_per_row_in_replay_runs_and_is_never_inline(env):
    out = go(env, reset=True, max_rows=4)
    path = Path(out["log"])
    assert path.parent.resolve() == (env[2].data_dir / "replay" / "runs").resolve() and path.suffix == ".jsonl"
    lines = log_lines(out)
    assert [ln["row"] for ln in lines] == [0, 1, 2, 3]
    assert set(lines[0]) >= {"row", "time", "t0", "t1", "writes", "unverified", "frames"}
    assert lines[0]["time"] == "2026-03-02 08:00:00" and (lines[0]["t0"], lines[0]["t1"]) == (0.0, 1.0)
    assert [ln["writes"] for ln in lines[:3]] == [4, 2, 2]   # row 0 all four; row 1 rate and speed; row 2 the label and lamp
    assert "log" in out and not any(isinstance(v, list) and v and isinstance(v[0], dict) and "t0" in v[0] for v in out.values())


# ---- start state ----

def test_reset_and_warmup_order_and_the_start_state_words(env):
    model = env[0]
    out = go(env, reset=True, warmup_s=3, max_rows=2)
    names = [c[0] for c in model.calls]
    assert names[0] == "e3db_reset_safe"
    assert names[1] == "e3db_set_many" and model.args("e3db_run_for")[0]["seconds"] == 3
    assert [a["seconds"] for a in model.args("e3db_run_for")] == [3, 1, 1]
    assert out["model_t"] == [0.0, 5.0]
    assert "reset to model time 0" in out["start_state"] and "warmed up for 3 model-s" in out["start_state"] and "synthetic" in out["start_state"]
    assert model.history[0][0] == 0.0                # first row applied before the warm-up


def test_taken_as_found_does_not_reset_and_says_so(env):
    model = env[0]
    out = go(env, max_rows=2)
    assert model.count("e3db_reset_safe") == 0
    assert out["start_state"].startswith("taken as found") and "no reset" in out["start_state"]
    assert out["model_t"] == [5.0, 7.0]


def test_reset_without_warmup_and_warmup_without_reset_are_described(env):
    assert "reset to model time 0, not warmed up" in go(env, reset=True, max_rows=1)["start_state"]
    s = go(env, warmup_s=2, max_rows=1)["start_state"]
    assert s.startswith("taken as found") and "warmed up for 2 model-s" in s


# ---- stops and resuming ----

def test_stops_at_max_rows_and_resumes_from_next_row(env):
    model = env[0]
    first = go(env, reset=True, max_rows=7)
    assert first["rows_done"] == 7 and first["next_row"] == 7 and first["stopped"] == "max_rows" and first["status"] == "ok"
    second = go(env, start_row=first["next_row"], max_rows=100)
    assert second["rows_done"] == 23 and second["next_row"] == 30 and second["stopped"] == "end"
    # the delta at the join uses the previous row of the file, not "first"
    # the join writes everything again (the state is not known), with the delta of row 7 against row 6: (22 - 19) * 60
    assert [v for t, vn, p, v in model.history if vn == "Source1" and t == 7.0] == ["180"]


def test_default_max_rows_is_the_module_default(env):
    write_csv(env, [f"t{i},{i},{i},2" for i in range(replay.DEFAULT_MAX_ROWS + 5)])
    out = go(env, reset=True)
    assert out["rows_done"] == replay.DEFAULT_MAX_ROWS and out["next_row"] == replay.DEFAULT_MAX_ROWS and out["stopped"] == "max_rows"


def test_stops_cleanly_at_the_wall_timeout(env, monkeypatch):
    model = env[0]
    model.wall_per_run = 0.6
    monkeypatch.setattr(replay, "time", SimpleNamespace(monotonic=lambda: model.wall, **{"sleep": lambda s: None}))
    out = go(env, reset=True, timeout_s=2)
    assert out["stopped"] == "timeout" and out["status"] == "ok"
    assert 0 < out["rows_done"] < 30 and out["next_row"] == out["rows_done"]
    assert len(log_lines(out)) == out["rows_done"]


def test_a_bridge_error_stops_the_run_with_next_row_and_a_typed_error(env):
    model = env[0]
    model.fail_run_call = 5
    out = go(env, reset=True)
    assert out["status"] == "error" and out["stopped"] == "error"
    assert out["rows_done"] == 4 and out["next_row"] == 4
    assert out["error"]["code"] == "app_not_responding"
    lines = log_lines(out)
    assert len(lines) == 5 and lines[-1]["row"] == 4 and lines[-1]["error"]["code"] == "app_not_responding"


def test_a_refused_first_write_stops_with_nothing_written_and_nothing_run(env):
    m = json.loads((FIXTURE_DIR / "mapping.json").read_text())
    m["signals"][3]["targets"][0]["visual"] = "Ghost"
    out = go(env, mapping=m, reset=True)
    assert out["status"] == "error" and out["rows_done"] == 0 and out["next_row"] == 0
    assert out["error"]["code"] == "unknown_argument"
    assert env[0].history == [] and env[0].count("e3db_run_for") == 0


# ---- verification ----

def test_a_write_that_does_not_read_back_is_listed_and_written_again_next_row(env):
    model = env[0]
    model.bad_readback = {("Belt1", "Speed")}
    out = go(env, reset=True, max_rows=3)
    assert out["status"] == "unverified"
    assert [u["row"] for u in out["unverified"]] == [0, 1, 2]
    assert out["unverified"][0]["problems"][0]["target"] == "Belt1.Speed" and out["unverified"][0]["problems"][0]["what"] == "write"
    assert len([h for h in model.history if h[2] == "Speed"]) == 3  # never counted as applied, so written every row
    assert log_lines(out)[0]["unverified"][0]["target"] == "Belt1.Speed"


def test_a_substep_that_ends_off_target_is_listed_as_a_time_problem(env):
    model = env[0]
    model.short_by = 0.2
    out = go(env, reset=True, max_rows=2)
    assert out["status"] == "unverified" and [u["row"] for u in out["unverified"]] == [0, 1]
    assert out["unverified"][0]["problems"][0]["what"] == "time"


def test_time_within_the_run_tolerance_verifies(env):
    env[0].short_by = 0.04
    assert go(env, reset=True, max_rows=2)["unverified"] == []


# ---- unmatched ----

def test_unmatched_lookup_is_reported_and_writes_nothing_for_that_signal(env):
    write_csv(env, ["t0,1,1,1", "t1,2,2,9", "t2,3,3,2"])
    model = env[0]
    out = go(env, reset=True)
    assert out["status"] == "ok" and out["rows_done"] == 3
    assert {(u["row"], u["column"], u["value"]) for u in out["unmatched"]} == {(1, "line_state", "9")}
    assert out["unmatched"][0]["reason"] == "no entry in the lookup table"
    assert [v for t, vn, p, v in model.history if vn == "StateLabel"] == ["Starting", "Running"]  # nothing for row 1


def test_lookup_default_and_value_kind_numeric_and_text(env):
    write_csv(env, ["t0,10,a,5", "t1,20,b,7"], header="timestamp,n,s,code")
    m = {"time_column": "timestamp", "signals": [
        {"column": "n", "kind": "value", "scale": 0.5, "offset": 1, "targets": [{"visual": "Source1", "property": "ReleaseRate"}]},
        {"column": "s", "kind": "value", "targets": [{"visual": "StateLabel", "property": "Text"}]},
        {"column": "code", "kind": "lookup", "table": {"5": "Green"}, "default": "Red", "targets": [{"visual": "Lamp1", "property": "Color"}]}]}
    out = go(env, mapping=m, reset=True)
    assert out["unmatched"] == [] and out["status"] == "ok"
    h = [(vn, v) for t, vn, p, v in env[0].history]
    assert ("Source1", "6") in h and ("Source1", "11") in h
    assert ("StateLabel", "a") in h and ("StateLabel", "b") in h
    assert ("Lamp1", "Green") in h and ("Lamp1", "Red") in h


def test_rising_defaults_to_true_and_false(env):
    write_csv(env, ["t0,1", "t1,2", "t2,2"], header="timestamp,c")
    m = {"time_column": "timestamp", "signals": [{"column": "c", "kind": "rising", "targets": [{"visual": "Lamp1", "property": "Color"}]}]}
    go(env, mapping=m, reset=True)
    assert [v for t, vn, p, v in env[0].history] == ["false", "true", "false"]


# ---- frames ----

def test_replay_warns_once_when_a_frame_view_restore_failed(env):
    env[0].view_restore = {"ok": False, "size": "1x1", "nudged": True, "error": "boom"}
    out = go(env, reset=True, max_rows=2, frames_per_row=2, series="w2", width=640, height=360)
    assert len(out["warnings"]) == 1 and "view not restored after 4 frame(s)" in out["warnings"][0]


def test_replay_has_no_warning_when_view_restore_is_ok_or_absent(env):
    out = go(env, reset=True, max_rows=1, frames_per_row=1, series="w3", width=640, height=360)
    assert "warnings" not in out
    env[0].view_restore = {"ok": True, "size": "1x1", "nudged": False, "error": None}
    out = go(env, reset=True, max_rows=1, frames_per_row=1, series="w4", width=640, height=360)
    assert "warnings" not in out


def test_frames_per_row_splits_the_step_and_takes_one_shot_per_substep(env):
    model = env[0]
    out = go(env, reset=True, max_rows=3, frames_per_row=4, series="w1", width=640, height=360)
    assert [a["seconds"] for a in model.args("e3db_run_for")] == [0.25] * 12
    shots = model.args("e3db_view_shot")
    assert len(shots) == 12 and shots[0] == {"width": 640, "height": 360, "savePath": "e3d-mcp\\shots\\w1\\0000-01.png", "restore": "size"}
    assert shots[5]["savePath"] == "e3d-mcp\\shots\\w1\\0001-02.png" and shots[-1]["savePath"] == "e3d-mcp\\shots\\w1\\0002-04.png"
    assert out["frames"]["count"] == 12 and out["frames"]["first"].endswith("0000-01.png") and out["frames"]["last"].endswith("0002-04.png")
    assert out["memory"] == {"first": 1010.0, "last": 1120.0, "peak": 1120.0}
    assert out["model_t"] == [0.0, 3.0]
    assert len(log_lines(out)[1]["frames"]) == 4
    # the substeps follow the write of their row: shots of row 0 come after the set_many call
    names = [c[0] for c in model.calls]
    assert names.index("e3db_set_many") < names.index("e3db_view_shot")


PRE = {"ok": True, "size": "1440x1440", "pre_size": "1440x1440", "shot_size": "2048x2048", "auto": True,
       "window_client": "1600x900", "toggles": 0, "attempts": 1, "error": None}


def test_replay_reply_has_view_restore(env):
    model = env[0]
    model.view_restore = PRE
    out = go(env, reset=True, max_rows=2, frames_per_row=2, series="r1", width=640, height=360)
    shots = model.args("e3db_view_shot")
    assert all(a["restore"] == "size" for a in shots)
    assert "preSize" not in shots[0] and all(a["preSize"] == "1440x1440" for a in shots[1:])
    assert model.count("e3db_view_restore") == 1 and model.calls[-1] == ("e3db_view_restore", {"preSize": "1440x1440"})
    assert out["view_restore"]["ok"] is True and "warnings" not in out


def test_replay_restores_after_an_error_and_warns_when_not_ok(env):
    model = env[0]
    model.view_restore = PRE
    model.restore_ok = False
    model.fail_run_call = 4
    out = go(env, reset=True, max_rows=3, frames_per_row=2, series="r2", width=640, height=360)
    assert out["stopped"] == "error" and model.count("e3db_view_restore") == 1
    assert out["view_restore"]["ok"] is False
    assert len([w for w in out["warnings"] if "after the batch" in w]) == 1


def test_replay_without_frames_makes_no_view_restore(env):
    out = go(env, reset=True, max_rows=1)
    assert env[0].count("e3db_view_restore") == 0 and "view_restore" not in out


@pytest.mark.parametrize("frames", [3, 5, 6, 7])
def test_a_substep_off_the_one_thirty_second_grid_is_refused_before_any_call(env, frames):
    with pytest.raises(E3DError) as ei:
        go(env, reset=True, frames_per_row=frames, series="w")
    assert ei.value.code == "invalid_value" and "1/32" in ei.value.message and "stall" in ei.value.hint
    assert env[0].calls == []


@pytest.mark.parametrize("frames", [1, 2, 4, 8, 16, 32])
def test_substeps_on_the_grid_are_accepted(env, frames):
    out = go(env, reset=True, max_rows=1, frames_per_row=frames, series="g")
    assert out["frames"]["count"] == frames and out["unverified"] == []


def test_a_step_that_is_not_a_multiple_of_the_tick_is_refused(env):
    m = json.loads((FIXTURE_DIR / "mapping.json").read_text())
    m["step_s"] = 0.1
    with pytest.raises(E3DError) as ei:
        go(env, mapping=m)
    assert ei.value.code == "invalid_value" and env[0].calls == []
    m["step_s"] = 0.5
    assert go(env, mapping=m, max_rows=2, reset=True)["model_t"] == [0.0, 1.0]


def test_frames_need_a_series_and_a_series_needs_frames(env):
    for kw in ({"frames_per_row": 2}, {"series": "s"}, {"frames_per_row": 2, "series": "../x"}):
        with pytest.raises(E3DError) as ei:
            go(env, **kw)
        assert ei.value.code == "invalid_value"
    assert env[0].calls == []


def test_view_moves_the_camera_first_and_an_unknown_view_is_refused(env):
    model = env[0]
    views = json.loads((env[2].data_dir / "views" / "inspection.json").read_text())["views"]
    name = views[0]["name"]
    go(env, reset=True, max_rows=1, view=f"inspection/{name}")
    assert model.calls[0][0] == "e3db_view"
    model.calls.clear()
    for bad in ("inspection/nope", "nope/overview", "inspection", "../views/inspection/x"):
        with pytest.raises(E3DError) as ei:
            go(env, view=bad)
        assert ei.value.code == "invalid_value"
    assert model.calls == []


# ---- refusals ----

@pytest.mark.parametrize("kw", [
    {"action": "dance"}, {"reset": "yes"}, {"start_row": -1}, {"start_row": 30}, {"max_rows": 0}, {"max_rows": True},
    {"warmup_s": -1}, {"warmup_s": 601}, {"timeout_s": 0}, {"frames_per_row": 33, "series": "s"}, {"width": 5},
    {"csv": "../window.csv"}, {"csv": "/etc/passwd"}, {"csv": "missing.csv"}, {"csv": ""},
    {"mapping": {"time_column": "timestamp", "signals": []}, "mapping_file": "mapping"},
])
def test_invalid_arguments_are_refused_with_invalid_value_before_any_call(env, kw):
    kw = {"action": "run", **kw}
    with pytest.raises(E3DError) as ei:
        go(env, **kw)
    assert ei.value.code == "invalid_value"
    assert env[0].calls == []


def test_mapping_problems_refuse_a_run_and_list_every_problem(env):
    bad = {"time_column": "timestamp", "step_s": -1, "signals": [
        {"column": "parts_in", "kind": "delta", "targets": [{"visual": "Source1", "property": "ReleaseRate"}]},
        {"column": "x", "kind": "magic", "targets": []},
        {"column": "parts_out", "kind": "lookup", "targets": [{"visual": "Source1", "property": "ReleaseRate"}]}]}
    with pytest.raises(E3DError) as ei:
        go(env, mapping=bad)
    msg = ei.value.message
    assert "step_s" in msg and "first" in msg and "magic" in msg and "table" in msg and "already the target" in msg
    assert env[0].calls == []


def test_a_missing_signal_column_refuses_a_run(env):
    write_csv(env, ["t0,1,1"], header="timestamp,parts_in,parts_out")
    with pytest.raises(E3DError) as ei:
        go(env)
    assert ei.value.code == "invalid_value" and "line_state" in ei.value.message
    assert env[0].calls == []


def test_unknown_argument_is_refused_by_the_guard():
    with pytest.raises(E3DError) as ei:
        guard.check_mutation("e3d_replay", {"action": "run", "csvv": "x"})
    assert ei.value.code == "unknown_argument" and "csv" in ei.value.did_you_mean


def test_inline_mapping_works_like_a_file(env):
    m = json.loads((FIXTURE_DIR / "mapping.json").read_text())
    a = go(env, mapping=m, reset=True, max_rows=3)
    b = go(env, reset=True, max_rows=3)
    assert a["writes"] == b["writes"] and a["rows_done"] == b["rows_done"] == 3


# ---- audit ----

def test_one_audit_line_per_call_with_names_only(env):
    audit_path = env[1].path
    go(env, "check")
    go(env, reset=True, max_rows=1)
    with pytest.raises(E3DError):
        go(env, start_row=99)
    lines = [json.loads(x) for x in audit_path.read_text().splitlines()]
    assert [(x["tool"], x["target"], x["outcome"]) for x in lines] == [
        ("e3d_replay", "check:window.csv", "ok"), ("e3d_replay", "run:window.csv", "ok"), ("e3d_replay", "run:window.csv", "refused")]
    assert lines[2]["code"] == "invalid_value"


# ---- the bridge DTO ----

def test_set_many_reply_without_results_is_bridge_outdated(env):
    model = env[0]
    model.t_e3db_set_many = lambda a: {"nope": 1}  # type: ignore[method-assign]
    out = go(env, reset=True)
    assert out["status"] == "error" and out["error"]["code"] == "bridge_outdated" and out["rows_done"] == 0
