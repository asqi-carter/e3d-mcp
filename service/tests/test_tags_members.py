"""E14: UDT member tags (``Base.Member``) are recognised by the tag listing checks via ``tags.listed``.

Uses its own small fake upstream (the shared tag fakes are deliberately untouched). The listing holds an untyped
base (``Motor1``, a UDT instance the server lists without a type), typed bases (a TIMER, a COUNTER, a UDT) and plain tags.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from service import pid_bind, tags
from service.config import Config
from service.errors import E3DError
from service.upstream import UpstreamResult

# name -> type (None: the listing gives no type)
LISTING: Dict[str, Optional[str]] = {
    "Motor1": None, "Plain": "BOOL", "Jam_Timer": "TIMER", "Part_Counter": "COUNTER", "Recipe": "RecipeUDT",
}
# members the bridge can load; any other name is answered loaded=False
BRIDGE_KNOWS = {"Motor1.Run", "Motor1.Speed", "Plain"}


def _ok(value: Any) -> UpstreamResult:
    return UpstreamResult(ok=True, value=value)


def _fail(message: str) -> UpstreamResult:
    return UpstreamResult(ok=False, error_message=message)


class MemberRig:
    """Duck-typed upstream with just enough surface for load, bind and bind_all on one server ``Echo1``."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.state = "Disconnected"
        self.bindings: List[Dict[str, str]] = []

    def args_of(self, tool: str) -> List[Dict[str, Any]]:
        return [a for t, a in self.calls if t == tool]

    def call(self, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> UpstreamResult:
        self.calls.append((tool, json.loads(json.dumps(args))))
        fn: Optional[Callable[[Dict[str, Any]], UpstreamResult]] = getattr(self, "_" + tool, None)
        return fn(args) if fn is not None else _fail(f"unknown tool {tool}")

    def _e3db_status(self, a):
        return _ok({"time": 0.0, "servers": [{"name": "Echo1", "state": self.state}]})

    def _connect_server(self, a):
        self.state = "Connected"
        return _ok("connected")

    def _disconnect_server(self, a):
        self.state = "Disconnected"
        return _ok("disconnected")

    def _list_tags(self, a):
        return _ok([{"Name": n, **({"DataType": t} if t else {})} for n, t in LISTING.items()])

    def _list_bindings(self, a):
        return _ok(list(self.bindings))

    def _e3db_load_tags(self, a):
        return _ok({"state": self.state,
                    "tags": [{"tag": t, "loaded": t in BRIDGE_KNOWS, "error": None} for t in a["tags"]]})

    def _bind_properties(self, a):
        for b in a["bindings"]:
            self.bindings.append(dict(b))
        return _ok("Bound")

    def _e3db_binding_access(self, a):
        return _ok({"server": a["serverName"], "tag": a["tagName"], "visual": a["visual"], "property": a["property"],
                    "access": a["access"], "custom": True})

    def _e3db_get_props(self, a):
        return _ok({p: {"value": "0", "type": "Double", "read_only": False, "custom": True} for p in a["properties"]})


@pytest.fixture
def rig() -> MemberRig:
    return MemberRig()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(state_dir=tmp_path / "state", data_dir=tmp_path / "data")


def _listing() -> List[Dict[str, Optional[str]]]:
    return [{"name": n, "type": t} for n, t in LISTING.items()]


def _entry(prop: str, plc_tag: str) -> Dict[str, Any]:
    return {"node_id": "Pump1", "pid_tag": plc_tag, "signal": prop.lower(), "plc_tag": plc_tag, "data_type": "BOOL",
            "direction": "from_plc", "access": "read_from_plc", "visual": "Pump1", "property": prop,
            "property_exists": False, "eng_lo": None, "eng_hi": None, "units": None}


# ---- tags.listed ----

def test_listed_exact_name():
    assert tags.listed("Plain", _listing()) is True
    assert tags.listed("Motor1", _listing()) is True
    assert tags.listed("Jam_Timer", _listing()) is True  # listed; the type refusal is a separate check


def test_listed_member_of_untyped_base():
    assert tags.listed("Motor1.Run", _listing()) is True
    assert tags.listed("Motor1.Sub.Deep", _listing()) is True
    assert tags.listed("Motor1[2].Run", _listing()) is True
    assert tags.listed("Motor1[2]", _listing()) is False  # no '.', so not a member path


def test_member_of_typed_base_not_listed():
    for tag in ("Jam_Timer.ACC", "Part_Counter.PRE", "Recipe.Setpoint", "Plain.Bit"):
        assert tags.listed(tag, _listing()) is False


def test_member_of_unlisted_base_not_listed():
    assert tags.listed("Ghost.Run", _listing()) is False
    assert tags.listed("Ghost", _listing()) is False
    assert tags.listed("Motor10.Run", _listing()) is False
    assert tags.listed(".Run", _listing()) is False


# ---- tags.load ----

def test_load_member_of_untyped_base_goes_to_bridge(rig):
    out = tags.load(rig, "Echo1", ["Motor1.Run"])
    assert rig.args_of("e3db_load_tags") == [{"serverName": "Echo1", "tags": ["Motor1.Run"]}]
    assert out["verified"] is True


def test_load_member_not_loaded_by_bridge_is_unverified(rig):
    out = tags.load(rig, "Echo1", ["Motor1.Nope"])
    assert out["verified"] is False
    assert out["tags"][0]["verified"] is False


def test_load_member_of_udt_typed_base_still_refused(rig):
    for tag, base in (("Recipe.Setpoint", "Recipe"), ("Jam_Timer.ACC", "Jam_Timer"), ("Part_Counter.PRE", "Part_Counter")):
        with pytest.raises(E3DError) as ei:
            tags.load(rig, "Echo1", [tag])
        assert ei.value.code == "tag_type_unsupported"
        assert base in ei.value.message
    assert rig.args_of("e3db_load_tags") == []


def test_load_member_of_unlisted_base_is_tag_not_found(rig):
    with pytest.raises(E3DError) as ei:
        tags.load(rig, "Echo1", ["Ghost.Run"])
    assert ei.value.code == "tag_not_found"
    assert rig.args_of("e3db_load_tags") == []


# ---- tags.bind ----

def test_bind_member_of_untyped_base_binds(rig):
    out = tags.bind(rig, "Echo1", "Motor1.Run", "Pump1", "Run")
    assert rig.args_of("bind_properties") == [{"bindings": [
        {"VisualName": "Pump1", "PropertyName": "Run", "ServerName": "Echo1", "TagName": "Motor1.Run"}]}]
    assert out["bound"] is True


def test_bind_member_of_unlisted_base_is_tag_not_found(rig):
    with pytest.raises(E3DError) as ei:
        tags.bind(rig, "Echo1", "Ghost.Run", "Pump1", "Run")
    assert ei.value.code == "tag_not_found"
    assert rig.args_of("bind_properties") == []


# ---- pid_bind.bind_all ----

def test_bind_all_binds_member_paths(rig, cfg):
    plan = [_entry("Run", "Motor1.Run"), _entry("Speed", "Motor1.Speed")]
    out = pid_bind.bind_all(rig, cfg, "Echo1", plan)
    assert out["skipped"] == []
    assert out["bound"] == 2
    assert [b["TagName"] for b in rig.bindings] == ["Motor1.Run", "Motor1.Speed"]
    assert rig.args_of("e3db_load_tags")[0]["tags"] == ["Motor1.Run", "Motor1.Speed"]


def test_bind_all_member_not_loaded_is_skipped(rig, cfg):
    plan = [_entry("Run", "Motor1.Run"), _entry("Lost", "Motor1.Lost")]
    out = pid_bind.bind_all(rig, cfg, "Echo1", plan)
    assert [(s["plc_tag"], s["code"]) for s in out["skipped"]] == [("Motor1.Lost", "tag_not_found")]
    assert [b["TagName"] for b in rig.bindings] == ["Motor1.Run"]
    assert out["bound"] == 1


def test_bind_all_member_of_typed_or_unlisted_base_is_skipped(rig, cfg):
    plan = [_entry("Run", "Ghost.Run"), _entry("Speed", "Recipe.Setpoint")]
    out = pid_bind.bind_all(rig, cfg, "Echo1", plan)
    assert [(s["plc_tag"], s["code"]) for s in out["skipped"]] == [
        ("Ghost.Run", "tag_not_found"), ("Recipe.Setpoint", "tag_not_found")]
    assert rig.args_of("e3db_load_tags") == []
