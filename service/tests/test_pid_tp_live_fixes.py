"""PRD 0021 (E1, E2, E17, E18): live-build fixes to the Tanks and Pipes push and start, against ``TPModel`` fakes.

E1 ``_add_catalog_parts`` takes the new parts from the ``add_catalog_item`` reply list; E2 a mixer is sized with
``MixerRadius`` / ``MixerHeight``; E17 ``start_sequence`` does not activate a source whose sidecar ``q_m3h`` is 0; E18 the
speed mirror carries a ``TargetFlow`` floor offset. Nothing here talks to a live model.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_parts, pid_tp, pid_tp_push  # noqa: E402
from service.errors import E3DError  # noqa: E402
from test_pid_tp import _chain, _node, _params, _pump, _sized  # noqa: E402
from test_pid_tp import _start_case as _base_start_case  # noqa: E402
from test_pid_tp_push import (NATIVE, NS, START_PARAMS, START_PREP, TANK_FIELDS, TPModel,  # noqa: E402
                              _prep)

ZERO_FLOW_REASON = "sidecar q_m3h is 0: a Tanks and Pipes Flow Source refuses Active while its Flow is 0"


# ------------------------------------------------------------------ E1: parts from the add_catalog_item reply


class ListReplyModel(TPModel):
    """``add_catalog_item`` answers with a list of ``{Id, Name}`` objects, in the reverse of the creation order."""

    def __init__(self) -> None:
        super().__init__()
        self.reply_extra: List[Any] = []   # entries appended to the reply (not objects with an Id)
        self.drop_from_reply = 0           # entries the reply lacks (a count mismatch)
        self.children_per_part = 0         # a part that arrives with children of its own
        self.created: List[str] = []

    def t_add_catalog_item(self, a):
        replies: List[Any] = []
        for item in a["items"]:
            native = NATIVE[item["CatalogItemName"]]
            ids = []
            for _ in range(item.get("Count", 1)):
                vid = self.add(item["CatalogItemName"], native, (0, 0, 0))
                self.visuals[vid]["native"] = NS + native
                ids.append(vid)
                for c in range(self.children_per_part):
                    self.add(f"{item['CatalogItemName']}-child{c}", "Visual", (0, 0, 0), vid)
            self.created.extend(ids)
            replies.extend({"Id": i, "Name": item["CatalogItemName"]} for i in reversed(ids))
        replies = replies[:len(replies) - self.drop_from_reply] + self.reply_extra
        return json.dumps(replies)


def _two_tank_plan() -> Dict[str, Any]:
    return {"group": "Plant", "parts": [{"item": pid_tp.TANK, "name": "Plant__TK-A"},
                                        {"item": pid_tp.TANK, "name": "Plant__TK-B"}]}


def test_add_catalog_takes_parts_from_result_list():
    m = ListReplyModel()
    ids = pid_tp_push._add_catalog_parts(m, _two_tank_plan())  # noqa: SLF001
    first, second = m.created
    assert ids == {"Plant__TK-A": second, "Plant__TK-B": first}  # reply order, not creation order
    assert m.visuals[second]["Name"] == "Plant__TK-A" and m.visuals[first]["Name"] == "Plant__TK-B"
    labels = [t for t, _ in m.calls]
    assert "enumerate_document" not in labels[labels.index("add_catalog_item"):]  # no diff after the add


def test_add_catalog_ignores_reply_entries_without_an_id():
    m = ListReplyModel()
    m.reply_extra = ["Success", {"Name": "no id"}, 7]
    ids = pid_tp_push._add_catalog_parts(m, _two_tank_plan())  # noqa: SLF001
    assert len(ids) == 2


def test_add_catalog_children_not_renamed():
    m = ListReplyModel()
    m.children_per_part = 2  # the diff would see 2 + 4 new visuals; the reply names the 2 parts
    ids = pid_tp_push._add_catalog_parts(m, _two_tank_plan())  # noqa: SLF001
    assert len(ids) == 2
    renamed = {i["Id"] for i in m.modify_infos() if "Name" in i}
    assert renamed == set(ids.values())
    assert [v["Name"] for v in m.visuals.values() if v["parent"] is not None] == [f"{pid_tp.TANK}-child{c}" for c in (0, 1)] * 2


def test_add_catalog_text_reply_falls_back_to_diff():
    m = TPModel()  # replies "Success"
    ids = pid_tp_push._add_catalog_parts(m, _two_tank_plan())  # noqa: SLF001
    assert set(ids) == {"Plant__TK-A", "Plant__TK-B"}
    assert {m.visuals[i]["Name"] for i in ids.values()} == {"Plant__TK-A", "Plant__TK-B"}
    assert "enumerate_document" in [t for t, _ in m.calls]


def test_add_catalog_result_count_mismatch_is_app_not_responding():
    m = ListReplyModel()
    m.drop_from_reply = 1
    with pytest.raises(E3DError) as ei:
        pid_tp_push._add_catalog_parts(m, _two_tank_plan())  # noqa: SLF001
    assert ei.value.code == "app_not_responding"
    assert f"Adding 2 x {pid_tp.TANK} created 1 visuals, expected 2." in ei.value.message
    assert not any(t == "modify_visual" for t, _ in m.calls)  # nothing renamed


# ------------------------------------------------------------------ E2: mixer sizes


def _mixer_nodes() -> List[Dict[str, Any]]:
    return [_node("TK-A", x=0.05), _node("MX-1", "Equipment", "mixer", x=0.4), _node("TK-B", x=0.9)]


def test_mixer_size_uses_mixer_radius_and_height():
    params = _params(nodes={"MX-1": {"diameter_m": 3.0, "height_m": 4.0, "level0_frac": 0.25}})
    _, _, res = _sized(_mixer_nodes(), params)
    assert res["problems"] == []
    (w,) = [w for w in res["writes"] if w["visual"].endswith("MX-1")]
    assert w["properties"] == {"MixerRadius": 1.5, "MixerHeight": 4.0, "InitialFill": 0.25}
    assert w["units"] == {"MixerRadius": "m", "MixerHeight": "m", "InitialFill": "fraction"}
    doc = pid_tp.TanksAndPipes.size_writes.__doc__
    assert "MixerRadius" in doc and "MixerHeight" in doc


def test_round_tank_size_names_unchanged():
    params = _params(nodes={"TK-A": {"diameter_m": 2.0, "height_m": 3.0}})
    _, _, res = _sized(_mixer_nodes(), params)
    (w,) = [w for w in res["writes"] if w["visual"].endswith("TK-A")]
    assert w["properties"] == {"TankRadius": 1.0, "TankHeight": 3.0}
    assert w["units"] == {"TankRadius": "m", "TankHeight": "m"}


def test_push_sizes_mixer_without_tank_names():
    m = TPModel()
    prep = _prep(_chain(_node("MX-1", "Equipment", "mixer")))
    params = _params(nodes={"TK-A": dict(TANK_FIELDS), "TK-B": dict(TANK_FIELDS),
                            "MX-1": {"diameter_m": 3.0, "height_m": 4.0}})
    result = pid_tp_push.push(m, prep, "Plant", True, params, None)
    assert result["status"] == "ok", result["errors"]
    mixer_id = m.by_name("Plant__MX-1")[0]
    sent = [i for i in m.modify_infos() if i["Id"] == mixer_id and "Properties" in i]
    assert sent and sent[0]["Properties"] == {"MixerRadius": 1.5, "MixerHeight": 4.0}
    assert not {"TankRadius", "TankHeight"} & set(m.visuals[mixer_id]["props"])
    tank_id = m.by_name("Plant__TK-A")[0]
    assert {"TankRadius", "TankHeight"} <= set(m.visuals[tank_id]["props"])


# ------------------------------------------------------------------ E17: a zero-flow source is not activated


class ZeroFlowRefusingModel(TPModel):
    """A Flow Source whose Flow is 0 refuses ``Active = true``, as the live model does."""

    def t_e3db_set_many(self, a):
        for w in a["writes"]:
            found = self.by_name(w["visual"])
            if found and "FlowSource" in found[1]["native"] and w["properties"].get("Active") == "true" \
                    and not found[1]["props"].get("Flow"):
                return self.fail(f"{w['visual']}: Active refused while Flow is 0.", "invalid_value")
        return super().t_e3db_set_many(a)


ZERO_PARAMS = _params(nodes=dict(START_PARAMS.nodes), boundaries={"SRC-1": {"q_m3h": 0.0}})
SOLUTION = SimpleNamespace(pumps={"P-1": {"q_m3h": 30.0, "head_m": 15.0}})


def _start_case(q_m3h: Any) -> Any:
    """``start_sequence`` inputs for one source ``SRC`` whose sidecar ``q_m3h`` is ``q_m3h`` (absent when None)."""
    lay, params, sol, tp_list = _base_start_case()
    boundaries = {} if q_m3h is None else {"SRC": {"q_m3h": q_m3h}}
    return lay, _params(nodes=params.nodes, boundaries=boundaries), sol, tp_list


def _activate(steps: List[Dict[str, Any]]) -> Dict[str, Any]:
    return next(s for s in steps if s["step"] == "activate")


def test_start_sequence_skips_zero_flow_source():
    lay, params, sol, tp_list = _start_case(0)
    act = _activate(pid_tp.start_sequence(lay, params, sol, tp_list))
    assert act["writes"] == []
    assert act["skipped"] == [{"visual": "G__SRC", "reason": ZERO_FLOW_REASON}]
    act = _activate(pid_parts.get("tanks_and_pipes").start_sequence(lay, params, sol, tp_list))
    assert act["writes"] == [] and act["skipped"][0]["reason"] == ZERO_FLOW_REASON


@pytest.mark.parametrize("q_m3h", [30.0, 0.5, None])
def test_start_sequence_activates_positive_and_unsized_sources(q_m3h):
    lay, params, sol, tp_list = _start_case(q_m3h)
    act = _activate(pid_tp.start_sequence(lay, params, sol, tp_list))
    assert act["writes"] == [{"visual": "G__SRC", "properties": {"Active": True}}]
    assert act["skipped"] == []


def test_start_completes_past_zero_flow_source():
    m = ZeroFlowRefusingModel()
    result = pid_tp_push.push(m, START_PREP, "Plant", True, ZERO_PARAMS, SOLUTION)
    assert result["status"] == "ok", result["errors"]
    out = pid_tp_push.start(m, START_PREP, "Plant", ZERO_PARAMS, SOLUTION)
    assert out["status"] == "ok", out
    assert [s["step"] for s in out["steps"]] == ["reset", "energise", "open", "activate", "start"]
    assert all(s["verified"] for s in out["steps"])
    act = next(s for s in out["steps"] if s["step"] == "activate")
    assert act["writes"] == [] and act["skipped"][0]["reason"] == ZERO_FLOW_REASON
    assert "Active" not in m.by_name("Plant__SRC-1")[1]["props"]
    assert m.by_name("Plant__P-1")[1]["props"]["Start"] is True


# ------------------------------------------------------------------ E18: TargetFlow floor on the speed mirror


def test_speed_mirror_has_target_flow_floor():
    assert pid_tp.TARGET_FLOW_FLOOR_M3S == 1e-7
    pump = _pump("P-101", driver="VFD", rated_flow="12 m3/h")
    sc = pid_tp.signal_scale(pump, "speed", {"units": "%", "eng_lo": 0.0, "eng_hi": 100.0})
    assert sc["offset"] == pid_tp.TARGET_FLOW_FLOOR_M3S
    assert sc["scale"] == pytest.approx(0.01 * 12.0 / 3600.0)
    assert sc["mirror"] == "Speed" and sc["native_property"] == "TargetFlow"
    assert pid_parts.get("tanks_and_pipes").signal_scale(
        pump, "speed", {"units": "%"})["offset"] == pid_tp.TARGET_FLOW_FLOOR_M3S


def test_other_scales_keep_zero_offset():
    pump = _pump("P-101", driver="VFD", rated_flow="12 m3/h")
    # a speed row that is not a percent
    assert pid_tp.signal_scale(pump, "speed", {"units": "fraction", "eng_lo": 0, "eng_hi": 1})["offset"] == 0.0
    tank = _node("T")
    meter = _node("FT-1", "Instrument", "transmitter", variable="flow", location="field", inline=True)
    assert pid_tp.signal_scale(tank, "pv", {"units": "%"})["offset"] == 0.0
    assert pid_tp.signal_scale(tank, "pv", {"units": "m"})["offset"] == 0.0
    assert pid_tp.signal_scale(meter, "pv", {"units": "m3/h"})["offset"] == 0.0
