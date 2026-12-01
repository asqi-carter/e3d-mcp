"""trend.record against a small in-memory fake upstream (health, reset, get_props, get_many, set_many, force_tag, run_for, read_tags)."""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import trend  # noqa: E402
from service.config import Config  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import UpstreamResult  # noqa: E402

GRID = 1 / 32


class FakeUpstream:
    """The bridge tools trend.record uses, with model time that only moves through run_for. Every call is recorded."""

    def __init__(self, get_many: bool = True) -> None:
        self.t = 7.0  # found somewhere past zero, so a reset is visible
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.has_get_many = get_many
        self.props: Dict[str, Dict[str, Dict[str, Any]]] = {
            "Tank": {"Level": {"value": "1", "type": "Double", "ro": True}, "Running": {"value": "False", "type": "Boolean", "ro": True},
                     "Setpoint": {"value": "2", "type": "Double", "ro": False}, "Label": {"value": "ok", "type": "String", "ro": False}},
            "Valve": {"Opening": {"value": "50", "type": "Double", "ro": False}},
        }
        self.tags: Dict[str, Dict[str, Optional[str]]] = {"Tag2": {"Pump.Run": "0", "Spare": "3"}, "Tag3": {"Alarm": "0"}}
        self.forced: Dict[Tuple[str, str], str] = {}
        self.bad_readback: set = set()
        self.short_by = 0.0
        self.wall = 0.0           # fake wall clock
        self.wall_per_run = 0.0
        self.origin = self.t

    # --- helpers
    def count(self, tool: str) -> int:
        return sum(1 for c in self.calls if c[0] == tool)

    def args(self, tool: str) -> List[Dict[str, Any]]:
        return [a for t, a in self.calls if t == tool]

    def now(self) -> float:
        return self.wall

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, timeout_s: float = 30.0) -> UpstreamResult:
        args = json.loads(json.dumps(args or {}))
        self.calls.append((tool, args))
        try:
            value = getattr(self, "t_" + tool)(args)
        except LookupError as exc:
            return UpstreamResult(ok=False, error_message=str(exc.args[0]), is_error=True)
        text = json.dumps(value)
        return UpstreamResult(ok=True, value=text, raw_text=text)

    def _visual(self, name: str, tail: str) -> Dict[str, Dict[str, Any]]:
        if name not in self.props:
            raise LookupError(f"unknown_argument: Visual '{name}' not found. Use find_visual or enumerate_document to get the exact name.{tail}")
        return self.props[name]

    def _advance_model(self) -> None:
        run = self.t - self.origin
        self.props["Tank"]["Level"]["value"] = repr(1.0 + 0.125 * run)
        self.props["Tank"]["Running"]["value"] = "True" if run >= 0.5 else "False"
        for (server, tag), v in self.forced.items():
            self.tags[server][tag] = v
        if ("Tag2", "Pump.Run") not in self.forced:
            self.tags["Tag2"]["Pump.Run"] = "1" if run >= 0.5 else "0"

    # --- tools
    def t_enumerate_document(self, a):
        return [{"Name": n, "Id": n} for n in self.props]

    def t_e3db_health(self, a):
        feats = ["e3db_health", "e3db_get_props", "e3db_set_many"] + (["e3db_get_many"] if self.has_get_many else [])
        return {"bridge_version": "0.13.0", "features": feats}

    def t_e3db_reset_safe(self, a):
        self.t = 0.0
        self.origin = 0.0
        self._advance_model()
        return {"time": 0.0}

    def t_e3db_get_props(self, a):
        v = self._visual(a["visual"], "")
        out = {}
        for p in a["properties"]:
            if p not in v:
                raise LookupError(f"unknown_property: Property '{p}' not found on '{a['visual']}'. Available: [{', '.join(v)}]. Nothing was read.")
            out[p] = {"value": v[p]["value"], "type": v[p]["type"], "read_only": v[p]["ro"]}
        return out

    def t_e3db_get_many(self, a):
        out = []
        for r in a["reads"]:
            v = self.props.get(r["visual"])
            if v is None:
                out.append({"visual": r["visual"], "values": {}, "error": f"unknown_argument: Visual '{r['visual']}' not found."})
            else:
                out.append({"visual": r["visual"], "values": {p: v[p]["value"] for p in r["properties"] if p in v}, "error": None})
        return out

    def t_e3db_set_many(self, a):
        merged: Dict[str, Dict[str, str]] = {}
        for w in a["writes"]:
            self._visual(w["visual"], " Nothing was written.")
            merged.setdefault(w["visual"], {}).update(w["properties"])
        for vn, props in merged.items():
            for p in props:
                if p not in self.props[vn]:
                    raise LookupError(f"unknown_property: Property '{p}' not found on '{vn}'. Available: [{', '.join(self.props[vn])}]. Nothing was written.")
        out = []
        for vn, props in merged.items():
            results = []
            for p, text in props.items():
                before = self.props[vn][p]["value"]
                ok = (vn, p) not in self.bad_readback
                self.props[vn][p]["value"] = text if ok else "X"
                results.append({"property": p, "before": before, "after": self.props[vn][p]["value"], "written": True, "verified": ok,
                                "error": None if ok else f"wrote {text} but read back X"})
            out.append({"visual": vn, "results": results})
        return out

    def t_e3db_force_tag(self, a):
        if a["serverName"] not in self.tags or a["tag"] not in self.tags[a["serverName"]]:
            raise LookupError(f"tag_not_found: tag '{a['tag']}' not loaded on '{a['serverName']}'. Nothing was written.")
        self.forced[(a["serverName"], a["tag"])] = a["value"]
        return {"server": a["serverName"], "tag": a["tag"], "written": True, "requested": a["value"], "type": "Int32"}

    def t_e3db_run_for(self, a):
        self.wall += self.wall_per_run
        t0, secs = self.t, a["seconds"]
        on_grid = abs(secs / GRID - round(secs / GRID)) < 1e-9
        self.t = t0 + secs - self.short_by if on_grid else t0
        self._advance_model()
        status = "reached" if self.short_by == 0 and on_grid else "stalled"
        return {"status": status, "run_to_time": True, "t0": t0, "t1": self.t, "target": t0 + secs, "wall_ms": 1, "mode": a["mode"]}

    def t_e3db_read_tags(self, a):
        tags = self.tags.get(a["serverName"])
        if tags is None:
            raise LookupError(f"unknown_argument: server '{a['serverName']}' not found.")
        return {"server": a["serverName"], "state": "Connected", "time": self.t, "tags": {n: tags.get(n) for n in a["tags"]}}


@pytest.fixture
def fake():
    return FakeUpstream()


@pytest.fixture
def cfg(tmp_path):
    return Config(data_dir=tmp_path / "data")


def spec(**kw: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"name": "run1", "duration_s": 1.0, "sample_s": 0.25,
                            "properties": [{"visual": "Tank", "property": "Level"}, {"visual": "Valve", "property": "Opening"}],
                            "tags": [{"server": "Tag2", "tag": "Pump.Run"}], "events": []}
    base.update(kw)
    return base


def read_csv(cfg: Config, name: str = "run1") -> Tuple[List[str], List[Dict[str, str]]]:
    with open(cfg.data_dir / "trends" / f"{name}.csv", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        return list(reader.fieldnames or []), rows


def test_record_validates_everything_before_running(fake, cfg):
    bad = spec(name="../x", sample_s=0.1, duration_s=0.25, reset=True,
               properties=[{"visual": "Tank", "property": "Level"}, {"visual": "Tank", "property": "Level"}],
               events=[{"t_s": 5, "kind": "set", "visual": "Valve", "property": "Opening", "value": 10},
                       {"t_s": 0.1, "kind": "set", "visual": "Valve", "property": "Opening"},
                       {"t_s": 0.1, "kind": "bogus"}])
    with pytest.raises(E3DError) as exc:
        trend.record(fake, cfg, bad)
    assert exc.value.code == "invalid_value"
    problems = exc.value.state["problems"]
    text = " ".join(problems)
    for needle in ("sample_s", "duration_s", "duplicate", "inside the run", "name", "value", "kind"):
        assert needle in text, (needle, problems)
    assert len(problems) >= 6
    assert fake.calls == []
    assert not (cfg.data_dir / "trends").exists()


@pytest.mark.parametrize("sample_s", [0.1, 0.3, 3, 128, 1 / 64, 0, -1, True, "1", float("nan")])
def test_sample_step_must_be_binary_fraction(fake, cfg, sample_s):
    with pytest.raises(E3DError) as exc:
        trend.record(fake, cfg, spec(sample_s=sample_s, duration_s=4))
    assert exc.value.code == "invalid_value" and "sample_s" in exc.value.message
    assert fake.calls == []


@pytest.mark.parametrize("sample_s", [1 / 32, 0.125, 0.5, 1, 2, 64])
def test_sample_step_accepts_binary_fractions_and_multiples(fake, cfg, sample_s):
    res = trend.record(fake, cfg, spec(sample_s=sample_s, duration_s=sample_s * 2))
    assert res["rows"] == 3 and res["complete"] is True
    assert [a["seconds"] for a in fake.args("e3db_run_for")] == [sample_s, sample_s]


def test_record_refuses_existing_file_without_overwrite(fake, cfg):
    path = cfg.data_dir / "trends" / "run1.csv"
    path.parent.mkdir(parents=True)
    path.write_text("old\n", encoding="utf-8")
    with pytest.raises(E3DError) as exc:
        trend.record(fake, cfg, spec())
    assert exc.value.code == "invalid_value" and "overwrite" in exc.value.message
    assert fake.calls == [] and path.read_text(encoding="utf-8") == "old\n"
    res = trend.record(fake, cfg, spec(overwrite=True))
    assert res["status"] == "ok" and path.read_text(encoding="utf-8").startswith("t_s,")


def test_record_resolves_properties_before_running(fake, cfg):
    for bad in ({"visual": "Tank", "property": "Nope"}, {"visual": "Ghost", "property": "Level"}):
        fake.calls.clear()
        with pytest.raises(E3DError) as exc:
            trend.record(fake, cfg, spec(reset=True, properties=[{"visual": "Valve", "property": "Opening"}, bad],
                                         events=[{"t_s": 0, "kind": "set", "visual": "Valve", "property": "Opening", "value": 1}]))
        assert exc.value.code == "invalid_value" and bad["visual"] in exc.value.message
        tools = {c[0] for c in fake.calls}
        assert not tools & {"e3db_run_for", "e3db_set_many", "e3db_reset_safe", "e3db_force_tag", "e3db_read_tags"}
    assert fake.t == 7.0 and not (cfg.data_dir / "trends").exists()
    # each visual is resolved with one get_props call
    ok = FakeUpstream()
    trend.record(ok, cfg, spec())
    assert [a["visual"] for a in ok.args("e3db_get_props")[:2]] == ["Tank", "Valve"]


def test_record_resets_once_when_asked(fake, cfg):
    res = trend.record(fake, cfg, spec(reset=True))
    assert fake.count("e3db_reset_safe") == 1 and res["status"] == "ok"
    assert fake.calls[0][0] == "e3db_health"
    fake2 = FakeUpstream()
    trend.record(fake2, cfg, spec(name="noreset"))
    assert fake2.count("e3db_reset_safe") == 0


def test_record_applies_events_due_in_one_set_many(fake, cfg):
    events = [{"t_s": 0.5, "kind": "set", "visual": "Valve", "property": "Opening", "value": 80, "label": "open"},
              {"t_s": 0.5, "kind": "set", "visual": "Tank", "property": "Setpoint", "value": 3.5},
              {"t_s": 0.75, "kind": "set", "visual": "Valve", "property": "Opening", "value": 20, "label": "close"}]
    res = trend.record(fake, cfg, spec(events=events))
    writes = fake.args("e3db_set_many")
    assert len(writes) == 2
    assert writes[0] == {"writes": [{"visual": "Valve", "properties": {"Opening": "80"}},
                                    {"visual": "Tank", "properties": {"Setpoint": "3.5"}}], "dryRun": False}
    assert writes[1]["writes"] == [{"visual": "Valve", "properties": {"Opening": "20"}}]
    # the batch is applied before the step that advances from 0.5 s
    order = [c[0] for c in fake.calls]
    assert order.index("e3db_set_many") > order.index("e3db_run_for")
    assert [(e["t_s"], e["label"], e["written"], e["verified"], e["error"]) for e in res["events"]] == [
        (0.5, "open", True, True, None), (0.5, "set Tank.Setpoint=3.5", True, True, None), (0.75, "close", True, True, None)]
    assert res["status"] == "ok"
    _, rows = read_csv(cfg)
    assert [r["Valve.Opening"] for r in rows] == ["50", "50", "50", "80", "20"]


def test_record_force_event_uses_force_tag(fake, cfg):
    ev = {"t_s": 0.25, "kind": "force", "server": "Tag2", "tag": "Pump.Run", "value": 7, "label": "force pump"}
    res = trend.record(fake, cfg, spec(events=[ev]))
    assert fake.args("e3db_force_tag") == [{"serverName": "Tag2", "tag": "Pump.Run", "value": "7"}]
    assert fake.count("e3db_set_many") == 0
    assert res["events"][0]["written"] is True and res["events"][0]["error"] is None and res["status"] == "ok"
    _, rows = read_csv(cfg)
    assert [r["Tag2.Pump.Run"] for r in rows] == ["0", "0", "7", "7", "7"]
    # a force on a tag that is not loaded is a failed event, not a crash
    bad = trend.record(FakeUpstream(), cfg, spec(name="bad", events=[dict(ev, tag="Nope")]))
    assert bad["status"] == "unverified" and "tag_not_found" in bad["events"][0]["error"] and bad["complete"] is True


def test_record_uses_get_many_when_bridge_has_it(fake, cfg):
    res = trend.record(fake, cfg, spec())
    assert res["rows"] == 5
    assert fake.count("e3db_get_many") == 5
    assert fake.count("e3db_get_props") == 2  # only the resolve step: one per visual
    assert fake.args("e3db_get_many")[0] == {"reads": [{"visual": "Tank", "properties": ["Level"]},
                                                       {"visual": "Valve", "properties": ["Opening"]}]}


def test_record_falls_back_to_get_props_without_get_many(cfg):
    fake = FakeUpstream(get_many=False)
    res = trend.record(fake, cfg, spec())
    assert fake.count("e3db_get_many") == 0
    assert fake.count("e3db_get_props") == 2 + 5 * 2  # resolve (one per visual) + one per visual per sample
    _, rows = read_csv(cfg)
    assert [r["Tank.Level"] for r in rows] == ["1", "1.03125", "1.0625", "1.09375", "1.125"] and res["status"] == "ok"


def test_record_reads_tags_once_per_server_per_sample(fake, cfg):
    tags = [{"server": "Tag2", "tag": "Pump.Run"}, {"server": "Tag3", "tag": "Alarm"}, {"server": "Tag2", "tag": "Spare", "column": "spare"}]
    res = trend.record(fake, cfg, spec(tags=tags))
    reads = fake.args("e3db_read_tags")
    assert len(reads) == 2 * 5
    assert sorted({r["serverName"] for r in reads}) == ["Tag2", "Tag3"]
    assert [r["tags"] for r in reads if r["serverName"] == "Tag2"][0] == ["Pump.Run", "Spare"]
    assert res["columns"] == ["t_s", "Tank.Level", "Valve.Opening", "Tag2.Pump.Run", "Tag3.Alarm", "spare", "event"]


def test_record_csv_columns_and_event_labels(fake, cfg):
    props = [{"visual": "Tank", "property": "Level", "column": "level"}, {"visual": "Tank", "property": "Running"},
             {"visual": "Tank", "property": "Label"}]
    events = [{"t_s": 0.5, "kind": "set", "visual": "Valve", "property": "Opening", "value": 80, "label": "open"},
              {"t_s": 0.5, "kind": "force", "server": "Tag2", "tag": "Spare", "value": 9, "label": "spare"}]
    res = trend.record(fake, cfg, spec(properties=props, events=events))
    header, rows = read_csv(cfg)
    assert header == ["t_s", "level", "Tank.Running", "Tank.Label", "Tag2.Pump.Run", "event"] == res["columns"]
    assert [r["t_s"] for r in rows] == ["0", "0.25", "0.5", "0.75", "1"]
    assert [r["Tank.Running"] for r in rows] == ["0", "0", "1", "1", "1"]      # booleans as 1 and 0
    assert {r["Tank.Label"] for r in rows} == {"ok"}                            # other text as it is
    assert [r["level"] for r in rows][-1] == "1.125"                            # numbers as numbers
    # an event shows on the row of its time (the sample is taken first, then the event is applied)
    assert [r["event"] for r in rows] == ["", "", "open; spare", "", ""]
    assert res["path"].endswith("run1.csv") and res["rows"] == 5 and res["duration_s"] == 1.0 and res["sample_s"] == 0.25
    assert res["name"] == "run1" and res["complete"] is True and res["read_errors"] == [] and isinstance(res["wall_ms"], int)


def test_record_timeout_keeps_rows_and_reports_incomplete(cfg):
    fake = FakeUpstream()
    fake.wall_per_run = 1.0
    res = trend.record(fake, cfg, spec(duration_s=4, timeout_s=2.5), clock=fake.now)
    assert res["complete"] is False and res["status"] == "incomplete"
    assert res["rows"] == 4 and fake.count("e3db_run_for") == 3
    _, rows = read_csv(cfg)
    assert len(rows) == 4 and rows[-1]["t_s"] == "0.75"
    # run_for is told how much wall time is left
    assert all(a["timeoutSec"] >= 1 for a in fake.args("e3db_run_for"))


def test_record_status_unverified_on_failed_event(fake, cfg):
    fake.bad_readback = {("Valve", "Opening")}
    ev = {"t_s": 0.5, "kind": "set", "visual": "Valve", "property": "Opening", "value": 80, "label": "open"}
    res = trend.record(fake, cfg, spec(events=[ev]))
    assert res["status"] == "unverified" and res["complete"] is True and res["rows"] == 5
    assert res["events"][0]["written"] is True and res["events"][0]["verified"] is False and "read back" in res["events"][0]["error"]
    _, rows = read_csv(cfg)
    assert rows[2]["event"] == "open"
    # a set that the bridge refuses outright is failed too and the run carries on
    bad = trend.record(FakeUpstream(), cfg, spec(name="bad", events=[dict(ev, property="Nope")]))
    assert bad["status"] == "unverified" and bad["events"][0]["written"] is False and bad["rows"] == 5


def test_record_reports_unread_tags_and_stalled_runs(cfg):
    fake = FakeUpstream()
    res = trend.record(fake, cfg, spec(tags=[{"server": "Tag2", "tag": "Missing"}]))
    assert res["status"] == "unverified" and len(res["read_errors"]) == 5 and "Missing" in res["read_errors"][0]["error"]
    _, rows = read_csv(cfg)
    assert {r["Tag2.Missing"] for r in rows} == {""}
    stalled = FakeUpstream()
    stalled.short_by = 0.1
    out = trend.record(stalled, cfg, spec(name="stall"))
    assert out["status"] == "error" and out["complete"] is False and out["rows"] == 1 and out["error"]["code"] == "app_not_responding"
    assert (cfg.data_dir / "trends" / "stall.csv").exists()
