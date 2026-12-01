"""Lift-actuator guard (PRD 0016 task 4): e3d_set IsActivated while paused and e3d_run reset warnings."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_upstream import FakeUpstream, bridge_fail, bridge_ok  # noqa: E402
from service import core  # noqa: E402
from service.audit import AuditLog  # noqa: E402
from service.upstream import Upstream  # noqa: E402

BLADE = "Line3.StopBlade"
WARNING = (
    f"{BLADE}.IsActivated was written while the model is not running. A lift only moves while model time "
    "advances (about 0.2 s), so a reset before it moves can leave the blade looking raised while loads pass under it. "
    "Run the model briefly before any reset, or write the blade only while running or after a reset."
)


def make(running: bool = False, has_blade_state: bool = True, reset_reply: Dict[str, Any] = None):
    """Build ``(upstream, fake)`` where the bridge fake models set/get props, status and reset."""
    def set_props(args: Dict[str, Any]) -> Dict[str, Any]:
        return bridge_ok([{"property": k, "written": True, "before": "False", "after": v, "verified": True}
                          for k, v in args["properties"].items()])

    def get_props(args: Dict[str, Any]) -> Dict[str, Any]:
        if "BladeState" in args["properties"] and not has_blade_state:
            return bridge_fail("unknown_property", "Property 'BladeState' not found on Line3.StopBlade.")
        return bridge_ok({p: {"value": "Up", "type": "BladeState", "read_only": True} for p in args["properties"]})

    handlers = {
        "e3db_set_props": set_props,
        "e3db_get_props": get_props,
        "e3db_status": lambda a: bridge_ok({"time": 3.0, "running": running}),
        "e3db_reset_safe": lambda a: bridge_ok(reset_reply if reset_reply is not None else {"time": 0.0}),
    }
    fake = FakeUpstream(handlers=handlers)
    return Upstream("http://fake/mcp", client=fake.client()), fake


@pytest.fixture
def audit(tmp_path) -> AuditLog:
    return AuditLog(tmp_path)


def test_set_isactivated_while_paused_warns(audit):
    up, fake = make(running=False)
    out = core.set_props(up, audit, BLADE, {"IsActivated": True})
    assert out["warnings"] == [WARNING]
    assert out["blade_state"] == "Up"
    assert out["status"] == "ok" and out["results"][0]["verified"] is True
    assert fake.tool_calls().count("e3db_get_props") == 1
    assert fake.tool_args("e3db_get_props")[0]["properties"] == ["BladeState"]


def test_set_isactivated_while_running_no_warning(audit):
    up, fake = make(running=True)
    out = core.set_props(up, audit, BLADE, {"IsActivated": True})
    assert "warnings" not in out and "blade_state" not in out
    assert out["status"] == "ok"


def test_set_other_property_no_actuator_read(audit):
    up, fake = make(running=False)
    out = core.set_props(up, audit, BLADE, {"Speed": 2})
    assert "warnings" not in out and "blade_state" not in out
    assert "e3db_get_props" not in fake.tool_calls() and "e3db_status" not in fake.tool_calls()


def test_set_isactivated_on_visual_without_bladestate_no_warning(audit):
    up, fake = make(running=False, has_blade_state=False)
    out = core.set_props(up, audit, BLADE, {"IsActivated": True})
    assert "warnings" not in out and "blade_state" not in out
    assert out["status"] == "ok"


def test_set_isactivated_dry_run_no_warning(audit):
    up, fake = make(running=False)
    out = core.set_props(up, audit, BLADE, {"IsActivated": True}, dry_run=True)
    assert "warnings" not in out
    assert "e3db_get_props" not in fake.tool_calls()


def test_reset_reports_inconsistent_actuators_as_warnings(audit):
    rows: List[Dict[str, Any]] = [{
        "visual": BLADE,
        "before": {"is_activated": "True", "blade_state": "Up", "target_blade_state": "Down"},
        "after": {"is_activated": "True", "blade_state": "Up", "target_blade_state": "Up"},
        "inconsistent_before": True, "inconsistent_after": True,
    }]
    up, _ = make(reset_reply={"time": 0.0, "actuators": rows})
    out = core.run_sim(up, audit, "reset")
    assert out["actuators"] == rows
    assert len(out["warnings"]) == 1
    w = out["warnings"][0]
    assert BLADE in w and "write IsActivated only while running or after a reset" in w
    assert "IsActivated True" in w and "BladeState Up" in w
    assert out["verified"] is True and out["status"] == "ok"


def test_reset_inconsistent_before_only_still_warns_and_empty_list_does_not(audit):
    rows = [{"visual": BLADE, "before": {}, "after": {}, "inconsistent_before": True, "inconsistent_after": False}]
    up, _ = make(reset_reply={"time": 0.0, "actuators": rows})
    out = core.run_sim(up, audit, "reset")
    assert out["actuators"] == rows
    assert len(out["warnings"]) == 1  # inconsistent before the reset is still reported
    up2, _ = make(reset_reply={"time": 0.0, "actuators": []})
    out2 = core.run_sim(up2, audit, "reset")
    assert "actuators" not in out2 and "warnings" not in out2  # nothing inconsistent: nothing added


def test_reset_without_actuators_key_unchanged(audit):
    up, _ = make(reset_reply={"time": 0.0})
    out = core.run_sim(up, audit, "reset")
    assert "actuators" not in out and "warnings" not in out
