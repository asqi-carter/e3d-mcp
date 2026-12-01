"""PRD 0019 task B: plant-wide set (``service/pid_apply.py``) against a fake ``e3db_set_many``."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from service import pid_apply
from service.errors import E3DError
from service.upstream import UpstreamResult


class FakeSetMany:
    """Duck-typed upstream: answers ``e3db_set_many`` like the bridge (resolve all first, then write and read back)."""

    def __init__(self, visuals: Optional[Dict[str, Dict[str, str]]] = None) -> None:
        self.visuals: Dict[str, Dict[str, str]] = visuals if visuals is not None else {
            "V1": {"Level": "0", "Fill": "1"}, "V2": {"Speed": "0", "Run": "False"}}
        self.read_only: set = set()
        self.sticky: set = set()  # (visual, property): the write is accepted but reads back unchanged
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    def call(self, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> UpstreamResult:
        self.calls.append((tool, args))
        if tool != "e3db_set_many":
            return UpstreamResult(ok=False, error_message=f"unknown tool {tool}")
        for w in args["writes"]:
            vis = self.visuals.get(w["visual"])
            if vis is None:
                return UpstreamResult(ok=False, error_message=f"unknown_argument: Visual '{w['visual']}' not found. Nothing was written.")
            for p in w["properties"]:
                if p not in vis:
                    return UpstreamResult(ok=False, error_message=(
                        f"unknown_property: no property '{p}' on {w['visual']} (Box). Available: [{', '.join(vis)}]. Nothing was written."))
                if (w["visual"], p) in self.read_only:
                    return UpstreamResult(ok=False, error_message=f"readonly_property: '{w['visual']}.{p}' is read-only. Nothing was written.")
        out = []
        for w in args["writes"]:
            vis = self.visuals[w["visual"]]
            results = []
            for p, text in w["properties"].items():
                before = vis[p]
                if args.get("dryRun"):
                    results.append({"property": p, "before": before, "after": None, "written": False, "verified": False, "error": None})
                    continue
                if (w["visual"], p) not in self.sticky:
                    vis[p] = text
                ok = vis[p] == text
                results.append({"property": p, "before": before, "after": vis[p], "written": True, "verified": ok,
                                "error": None if ok else f"wrote {text} but read back {vis[p]}"})
            out.append({"visual": w["visual"], "results": results})
        return UpstreamResult(ok=True, value=json.dumps(out))


def test_apply_one_set_many_for_every_visual():
    up = FakeSetMany()
    out = pid_apply.apply(up, {"V1": {"Level": 41.5, "Fill": True}, "V2": {"Speed": 3, "Run": "true"}})
    assert [c[0] for c in up.calls] == ["e3db_set_many"]
    args = up.calls[0][1]
    assert args["dryRun"] is False
    assert {w["visual"]: w["properties"] for w in args["writes"]} == {
        "V1": {"Level": "41.5", "Fill": "true"}, "V2": {"Speed": "3", "Run": "true"}}
    assert out["status"] == "ok" and out["written"] == 4 and out["verified"] == 4
    assert [(r["visual"], r["property"]) for r in out["results"]] == [
        ("V1", "Level"), ("V1", "Fill"), ("V2", "Speed"), ("V2", "Run")]
    first = out["results"][0]
    assert first["before"] == "0" and first["after"] == "41.5" and first["written"] and first["verified"] and first["error"] is None


def test_apply_accepts_list_form():
    up = FakeSetMany()
    out = pid_apply.apply(up, [{"visual": "V1", "properties": {"Level": 1}}, {"visual": "V2", "properties": {"Speed": 2}}])
    assert len(up.calls) == 1 and out["status"] == "ok" and out["written"] == 2


def test_apply_bridge_refusal_is_invalid_value_nothing_written():
    up = FakeSetMany()
    with pytest.raises(E3DError) as ei:
        pid_apply.apply(up, {"V1": {"Level": 1}, "V2": {"Nope": 2}})
    assert ei.value.code == "invalid_value" and "Nope" in ei.value.message
    assert up.visuals["V1"]["Level"] == "0"  # nothing written
    assert len(up.calls) == 1
    for writes, text in (({"Missing": {"Level": 1}}, "Missing"),):
        with pytest.raises(E3DError) as ei2:
            pid_apply.apply(up, writes)
        assert ei2.value.code == "invalid_value" and text in ei2.value.message
    up.read_only.add(("V1", "Level"))
    with pytest.raises(E3DError) as ei3:
        pid_apply.apply(up, {"V1": {"Level": 1}})
    assert ei3.value.code == "invalid_value"


def test_apply_unverified_lists_failures_first():
    up = FakeSetMany()
    up.sticky.add(("V2", "Speed"))
    out = pid_apply.apply(up, {"V1": {"Level": 1}, "V2": {"Speed": 5, "Run": "true"}})
    assert out["status"] == "unverified" and out["written"] == 3 and out["verified"] == 2
    assert (out["results"][0]["visual"], out["results"][0]["property"]) == ("V2", "Speed")
    assert out["results"][0]["verified"] is False and "read back" in out["results"][0]["error"]
    assert [r["verified"] for r in out["results"]] == [False, True, True]


def test_apply_dry_run_passes_through():
    up = FakeSetMany()
    out = pid_apply.apply(up, {"V1": {"Level": 9}}, dry_run=True)
    assert up.calls[0][1]["dryRun"] is True
    assert up.visuals["V1"]["Level"] == "0"
    assert out["dry_run"] is True and out["written"] == 0 and out["status"] == "ok"
    assert out["results"][0]["written"] is False and out["results"][0]["error"] is None


def test_apply_refuses_oversized_batch_before_any_call():
    up = FakeSetMany()
    assert pid_apply.MAX_WRITES == 1000
    big = {f"V{i}": {"Level": 1} for i in range(1001)}
    with pytest.raises(E3DError) as ei:
        pid_apply.apply(up, big)
    assert ei.value.code == "invalid_value" and "1000" in ei.value.message
    assert up.calls == []
    exact = {f"V{i}": {"Level": 1} for i in range(1000)}
    up.visuals = {f"V{i}": {"Level": "0"} for i in range(1000)}
    assert pid_apply.apply(up, exact)["written"] == 1000


@pytest.mark.parametrize("writes", [{}, [], {"V1": {}}, {"V1": {"Level": None}}, {"V1": {"Level": [1]}},
                                    {"V1": {"Level": float("nan")}}, "x", {"": {"Level": 1}}, [{"visual": "V1"}]])
def test_apply_bad_shapes_refused_before_any_call(writes):
    up = FakeSetMany()
    with pytest.raises(E3DError) as ei:
        pid_apply.apply(up, writes)
    assert ei.value.code == "invalid_value" and up.calls == []


def test_apply_duplicate_pair_in_list_form_refused():
    up = FakeSetMany()
    with pytest.raises(E3DError) as ei:
        pid_apply.apply(up, [{"visual": "V1", "properties": {"Level": 1}}, {"visual": "V1", "properties": {"Level": 2}}])
    assert ei.value.code == "invalid_value" and up.calls == []


def test_apply_other_bridge_failures_keep_their_code():
    class Down(FakeSetMany):
        def call(self, tool, args, timeout_s=None):
            self.calls.append((tool, args))
            return UpstreamResult(ok=False, error_message="app_not_responding: UI thread busy")
    with pytest.raises(E3DError) as ei:
        pid_apply.apply(Down(), {"V1": {"Level": 1}})
    assert ei.value.code == "app_not_responding"


# ---- writes_from_params ----

LAYOUT = SimpleNamespace(nodes={
    "T1": {"visual": "Tank1", "family": "vessel"},
    "P1": {"visual": "Pump1", "family": "pump"},
    "X9": {"visual": "Odd1", "family": "placeholder"},
})
PMAP = {"vessel": {"volume_m3": "Volume", "level_init_m": "Level"}, "pump": {"head_m": "Head"}}
PARAMS = {"nodes": {
    "T1": {"volume_m3": 12.5, "level_init_m": 1.0, "area_m2": 4.0},
    "P1": {"head_m": 30, "efficiency": 0.7},
    "X9": {"volume_m3": 1},
    "ZZ": {"volume_m3": 1},
}}


def test_writes_from_params_uses_explicit_map_only():
    out = pid_apply.writes_from_params(PARAMS, LAYOUT, PMAP)
    assert out["writes"] == {"Tank1": {"Volume": 12.5, "Level": 1.0}, "Pump1": {"Head": 30}}
    unmapped = {(u["node_id"], u["field"]) for u in out["unmapped_fields"]}
    assert unmapped == {("T1", "area_m2"), ("P1", "efficiency"), ("X9", "volume_m3")}
    assert out["unknown_nodes"] == ["ZZ"]
    # No guessing: an empty map maps nothing, and a field never becomes a property by name.
    none = pid_apply.writes_from_params(PARAMS, LAYOUT, {})
    assert none["writes"] == {} and len(none["unmapped_fields"]) == 6


def test_writes_from_params_accepts_json_text_dict_layout_and_group_prefix():
    lay = {"nodes": {"T1": {"visual": "Tank1", "family": "vessel"}}}
    out = pid_apply.writes_from_params(json.dumps({"nodes": {"T1": {"volume_m3": 2}}}), lay, PMAP, group="PID_x")
    assert out["writes"] == {"PID_x__Tank1": {"Volume": 2}}


def test_writes_from_params_rejects_bad_inputs_and_non_scalar_values():
    with pytest.raises(E3DError) as ei:
        pid_apply.writes_from_params({"nope": 1}, LAYOUT, PMAP)
    assert ei.value.code == "invalid_value"
    with pytest.raises(E3DError):
        pid_apply.writes_from_params(PARAMS, LAYOUT, {"vessel": "Volume"})
    out = pid_apply.writes_from_params({"nodes": {"T1": {"volume_m3": [1, 2]}}}, LAYOUT, PMAP)
    assert out["writes"] == {} and out["unmapped_fields"][0]["reason"] == "not_scalar"
