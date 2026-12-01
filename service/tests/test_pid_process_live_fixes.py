"""PRD 0021 (E15, E16): the PidProcess ``Config`` write fallback and the optional per-tank start concentration ``c0``."""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, Optional

import pytest

from service import pid_process
from service.errors import E3DError
from service.tests.test_pid_process import (SCRIPT, FakeApp, build, code_only, good_config, mini_config, inflow,
                                            tank_cfg)
from service.upstream import UpstreamResult

NULL_REFUSAL = ("invalid_value: cannot set 'Config' on process_host: current value is null; "
                "the write needs a value to convert from. Nothing was written.")


class NullConfigApp(FakeApp):
    """A fake whose ``e3db_set_many`` refuses the first ``Config`` write; ``modify_visual`` writes it."""

    def __init__(self, refusal: str = NULL_REFUSAL, modify_error: Optional[str] = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.refusal = refusal
        self.modify_error = modify_error

    def call(self, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> UpstreamResult:
        if tool == "e3db_set_many":
            self.calls.append((tool, args))
            return UpstreamResult(ok=False, error_message=self.refusal)
        if tool == "modify_visual":
            self.calls.append((tool, args))
            if self.modify_error:
                return UpstreamResult(ok=False, error_message=self.modify_error)
            for info in args["visualInfos"]:
                self.config_text = info["Properties"]["Config"]
            return UpstreamResult(ok=True, value="ok")
        return super().call(tool, args, timeout_s)


# ---------------------------------------------------------------- E15 install fallback


def test_install_null_config_falls_back_to_modify_visual():
    up = NullConfigApp()
    cfg = good_config()
    out = pid_process.install(up, "process_host", cfg)
    assert up.tools() == ["get_scripts", "create_c_sharp_project", "modify_source_within_project", "e3db_set_many",
                          "modify_visual", "e3db_get_many"]
    text = json.dumps(cfg, separators=(",", ":"))
    assert up.calls[3][1]["writes"][0]["properties"] == {"Config": text}
    assert up.calls[4][1] == {"visualInfos": [{"Name": "process_host", "Properties": {"Config": text}}]}
    assert up.calls[5][1] == {"reads": [{"visual": "process_host", "properties": ["Config"]}]}
    assert out["config_write"] == "modify_visual"
    assert out["status"] == "ok" and out["verified"] is True and out["config_bytes"] == len(text.encode("utf-8"))


def test_install_fallback_status_is_decided_by_the_read_back():
    class Sticky(NullConfigApp):
        def call(self, tool, args, timeout_s=None):
            if tool == "modify_visual":
                self.calls.append((tool, args))
                return UpstreamResult(ok=True, value="ok")  # accepted, but the property keeps its value
            return super().call(tool, args, timeout_s)
    out = pid_process.install(Sticky(), "process_host", good_config())
    assert out["config_write"] == "modify_visual" and out["status"] == "unverified" and out["verified"] is False


def test_install_other_refusal_is_raised():
    up = NullConfigApp(refusal="invalid_value: cannot set 'Config' on process_host: value is too long. Nothing was written.")
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "invalid_value" and "too long" in ei.value.message
    assert "modify_visual" not in up.tools() and "e3db_get_many" not in up.tools()
    up = NullConfigApp(refusal="unknown_property: no property 'Config' on process_host. Nothing was written.")
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "invalid_value" and "modify_visual" not in up.tools()


def test_install_fallback_failure_is_raised():
    up = NullConfigApp(modify_error="invalid_value: no visual named 'process_host'")
    with pytest.raises(E3DError) as ei:
        pid_process.install(up, "process_host", good_config())
    assert ei.value.code == "invalid_value" and "e3db_get_many" not in up.tools()


def test_install_set_many_path_reports_config_write():
    up = FakeApp()
    out = pid_process.install(up, "process_host", good_config())
    assert out["config_write"] == "set_many" and out["status"] == "ok"
    assert "modify_visual" not in up.tools()


# ---------------------------------------------------------------- E16 c0 option


def test_c0_option_sets_tank_start_state():
    cfg, problems = build({"c0": {"R-201": 2500.0, "TK-202": 7}})
    assert problems == [] and cfg is not None
    by_visual = {tk["visual"]: tk for tk in cfg["tanks"]}
    assert by_visual["Reactor"]["c0"] == 2500.0 and by_visual["LimeTank"]["c0"] == 7.0
    assert pid_process.check_config(cfg) == []
    json.dumps(cfg)
    one, problems = build({"c0": {"R-201": 0.0}})
    assert problems == [] and one["tanks"][1]["c0"] == 0.0 and "c0" not in one["tanks"][0]


def test_c0_absent_config_unchanged():
    base, problems = build()
    assert problems == []
    assert all("c0" not in tk for tk in base["tanks"])
    same, _ = build({"c0": {}})
    assert json.dumps(same) == json.dumps(base)
    assert "c0" in pid_process._OPTION_KEYS


def test_c0_unknown_tank_is_problem():
    cfg, problems = build({"c0": {"NOPE": 1.0}})
    assert cfg is None and any("options.c0" in p and "NOPE" in p for p in problems)
    cfg, problems = build({"c0": {"AE-201": 1.0}})  # an analyser is not a tank
    assert cfg is None and any("options.c0" in p for p in problems)
    cfg, problems = build({"c0": [1.0]})
    assert cfg is None and any("options.c0" in p for p in problems)


def test_c0_non_finite_is_problem():
    for bad in (float("nan"), float("inf"), "3", True, None):
        cfg, problems = build({"c0": {"R-201": bad}})
        assert cfg is None and any("options.c0[R-201]" in p for p in problems), bad


def test_check_config_requires_finite_c0():
    cfg = good_config()
    for bad in (float("nan"), float("-inf"), "1", True, None):
        broken = copy.deepcopy(cfg)
        broken["tanks"][0]["c0"] = bad
        assert any("c0" in p for p in pid_process.check_config(broken)), bad
    ok = copy.deepcopy(cfg)
    ok["tanks"][0]["c0"] = -3.5
    assert pid_process.check_config(ok) == []


# ---------------------------------------------------------------- E16 reference step


def _one_tank(c0: Optional[float], zones: int = 3, conc: float = 10.0) -> Dict[str, Any]:
    tk = tank_cfg("T", [inflow("F", conc)], zones=zones)
    if c0 is not None:
        tk["c0"] = c0
    return mini_config([tk])


READ = {"F": {"Flow": 0.0}, "T": {"CurrentVolume": 3.0}}


def test_reference_step_starts_at_c0():
    cfg = _one_tank(2.0)
    st = pid_process.reference_step(cfg, None, READ, 0.25)  # no flow: the zones stay at their start
    assert st["tanks"]["T"]["c"] == [2.0, 2.0, 2.0]
    # with flow the zones move from c0 toward the inflow, not from the inflow
    flowing = {"F": {"Flow": 1.0}, "T": {"CurrentVolume": 3.0}}
    st = pid_process.reference_step(cfg, None, flowing, 0.25)
    assert 2.0 < st["tanks"]["T"]["c"][0] < 10.0
    assert st["tanks"]["T"]["c"][0] > st["tanks"]["T"]["c"][1] > 2.0 or st["tanks"]["T"]["c"][2] == 2.0
    # a tank already in state is not restarted
    again = pid_process.reference_step(cfg, st, flowing, 0.25)
    assert again["tanks"]["T"]["c"][0] > st["tanks"]["T"]["c"][0]
    # a downstream tank sees an upstream tank's c0 as its out-concentration
    down = tank_cfg("D", [inflow("G", {"tank": "T"})])
    two = mini_config([{**tank_cfg("T", [inflow("F", 10.0)]), "c0": 4.0}, down])
    rd = {"F": {"Flow": 0.0}, "G": {"Flow": 1.0}, "T": {"CurrentVolume": 3.0}, "D": {"CurrentVolume": 3.0}}
    st = pid_process.reference_step(two, None, rd, 0.25)
    assert 0.0 < st["tanks"]["D"]["c"][0] <= 4.0 and st["tanks"]["T"]["c"] == [4.0]


def test_reference_step_without_c0_unchanged():
    cfg = _one_tank(None)
    st = pid_process.reference_step(cfg, None, READ, 0.25)
    assert st["tanks"]["T"]["c"] == [10.0, 10.0, 10.0]  # as before: the inflow concentration
    assert "c0" in pid_process.reference_step.__doc__


def test_script_reads_c0():
    text = SCRIPT.read_text(encoding="utf-8")
    code = code_only(text)
    assert '"c0"' in text
    assert "OptNum(t, \"c0\"" in text or "TryGetProperty(\"c0\"" in text
    assert "C0" in code and "HasC0" in code
