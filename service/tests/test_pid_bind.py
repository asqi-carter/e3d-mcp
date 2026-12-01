"""PRD 0019 task B: signal properties, batch bind and loop check (``service/pid_bind.py``) against a fake rig."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from service import pid_bind, tags
from service.config import Config
from service.errors import E3DError
from service.upstream import UpstreamResult

ADDR = "logixecho://127.0.0.1/Ctl/Chassis"


def _ok(value: Any) -> UpstreamResult:
    return UpstreamResult(ok=True, value=value)


def _fail(message: str) -> UpstreamResult:
    return UpstreamResult(ok=False, error_message=message)


class Rig:
    """Duck-typed upstream: tag server, bindings, visuals with custom properties, the PLC link and a model clock.

    ``plc`` maps tag -> value text; a binding with WriteToPLC copies the property to the tag on ``e3db_run_for``,
    ReadFromPLC copies the tag to the property. ``counts`` counts calls per tool.
    """

    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.servers: Dict[str, Dict[str, Any]] = {"Echo1": {"state": "Connected", "address": ADDR}}
        self.tag_types: Dict[str, str] = {"LT101": "REAL", "P101_RUN": "BOOL", "P101_CMD": "BOOL", "FIC101_OUT": "REAL"}
        self.plc: Dict[str, str] = {"LT101": "0", "P101_RUN": "false", "P101_CMD": "false", "FIC101_OUT": "0"}
        self.bindings: List[Dict[str, str]] = []
        self.loaded: List[str] = []
        self.access: Dict[Tuple[str, str], str] = {}
        # (visual, property) -> {"value": text, "custom": bool}
        self.props: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for v in ("Tank1", "Pump1", "Valve1"):
            self.props[(v, "Name")] = {"value": v, "custom": False}
        self.create_refuse: set = set()      # (visual, property) that create_custom_properties will not create
        self.fail_once: Dict[str, str] = {}  # tool -> error message, consumed on first call
        self.broken_links: set = set()       # tags whose link does not move on run_for
        self.run_ok = True

    def count(self, tool: str) -> int:
        return sum(1 for t, _ in self.calls if t == tool)

    def args_of(self, tool: str) -> List[Dict[str, Any]]:
        return [a for t, a in self.calls if t == tool]

    def order(self) -> List[str]:
        return [t for t, _ in self.calls]

    # -- the upstream surface --
    def call(self, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> UpstreamResult:
        self.calls.append((tool, json.loads(json.dumps(args))))
        if tool in self.fail_once:
            return _fail(self.fail_once.pop(tool))
        fn: Optional[Callable[[Dict[str, Any]], UpstreamResult]] = getattr(self, "_" + tool, None)
        if fn is None:
            return _fail(f"unknown tool {tool}")
        return fn(args)

    def _e3db_status(self, a):
        return _ok({"time": 0.0, "servers": [{"name": n, "state": s["state"]} for n, s in self.servers.items()]})

    def _connect_server(self, a):
        self.servers[a["serverName"]]["state"] = "Connected"
        return _ok("connected")

    def _disconnect_server(self, a):
        self.servers[a["serverName"]]["state"] = "Disconnected"
        return _ok("disconnected")

    def _add_server(self, a):
        self.servers[a["serverName"]] = {"state": "Disconnected", "address": ""}
        return _ok("added")

    def _e3db_configure_server(self, a):
        s = self.servers[a["serverName"]]
        s["address"] = a["address"]
        return _ok({"server": a["serverName"], "address": a["address"], "protocol": a["address"].split("://")[0],
                    "state": s["state"], "echo_operating_mode": a.get("echoOperatingMode")})

    def _list_tags(self, a):
        return _ok([{"Name": n, "DataType": t} for n, t in self.tag_types.items()])

    def _list_bindings(self, a):
        return _ok([b for b in self.bindings if not a.get("serverName") or b["ServerName"] == a["serverName"]])

    def _e3db_load_tags(self, a):
        self.loaded += list(a["tags"])
        return _ok({"state": self.servers[a["serverName"]]["state"],
                    "tags": [{"tag": t, "loaded": True, "error": None} for t in a["tags"]]})

    def _bind_properties(self, a):
        for b in a["bindings"]:
            if self.servers[b["ServerName"]]["state"] != "Disconnected":
                return _fail("The server must be disconnected before binding.")
        for b in a["bindings"]:
            self.bindings.append(dict(b))
            self.access.setdefault((b["VisualName"], b["PropertyName"]), "WriteToPLC")
        return _ok("Bound")

    def _e3db_binding_access(self, a):
        self.access[(a["visual"], a["property"])] = a["access"]
        return _ok({"server": a["serverName"], "tag": a["tagName"], "visual": a["visual"], "property": a["property"],
                    "access": a["access"], "custom": True})

    def _lookup(self, visual: str, names: List[str]):
        if not any(v == visual for v, _ in self.props):
            return None, f"unknown_argument: Visual '{visual}' not found."
        for n in names:
            if (visual, n) not in self.props:
                avail = ", ".join(p for v, p in self.props if v == visual)
                return None, f"unknown_property: no property '{n}' on {visual} (Box). Available: [{avail}]. Nothing was read."
        return True, None

    def _e3db_get_props(self, a):
        ok, err = self._lookup(a["visual"], a["properties"])
        if err:
            return _fail(err)
        out = {}
        for n in a["properties"]:
            e = self.props[(a["visual"], n)]
            out[n] = {"value": e["value"], "type": "Double", "read_only": False, **({"custom": True} if e["custom"] else {})}
        return _ok(out)

    def _e3db_get_many(self, a):
        out = []
        for r in a["reads"]:
            ok, err = self._lookup(r["visual"], r["properties"])
            if err:
                out.append({"visual": r["visual"], "values": {}, "error": err})
            else:
                out.append({"visual": r["visual"], "values": {n: self.props[(r["visual"], n)]["value"] for n in r["properties"]},
                            "error": None})
        return _ok(out)

    def _e3db_set_many(self, a):
        for w in a["writes"]:
            ok, err = self._lookup(w["visual"], list(w["properties"]))
            if err:
                return _fail(err + " Nothing was written.")
        out = []
        for w in a["writes"]:
            res = []
            for p, text in w["properties"].items():
                before = self.props[(w["visual"], p)]["value"]
                self.props[(w["visual"], p)]["value"] = text
                res.append({"property": p, "before": before, "after": text, "written": True, "verified": True, "error": None})
            out.append({"visual": w["visual"], "results": res})
        return _ok(out)

    def _create_custom_properties(self, a):
        errors = []
        for c in a["propertyCreations"]:
            key = (c["VisualName"], c["PropertyName"])
            if not any(v == key[0] for v, _ in self.props):
                errors.append(f"visual {key[0]} not found")
            elif key in self.create_refuse:
                errors.append(f"cannot create {key[1]}")
            elif key in self.props:
                errors.append(f"duplicate {key[1]}")
            else:
                self.props[key] = {"value": c["Value"], "custom": True, "type": c["PropertyType"]}
        if errors:
            return _fail("; ".join(errors))
        return _ok("created")

    def _e3db_run_for(self, a):
        for b in self.bindings:
            key = (b["VisualName"], b["PropertyName"])
            if b["TagName"] in self.broken_links or key not in self.props:
                continue
            if self.access.get(key) == "ReadFromPLC":
                self.props[key]["value"] = self.plc[b["TagName"]]
            else:
                self.plc[b["TagName"]] = self.props[key]["value"]
        t1 = 1.0 + a["seconds"] if self.run_ok else 0.0
        return _ok({"status": "reached", "t0": 1.0, "t1": t1, "target": 1.0 + a["seconds"], "wall_ms": 5, "mode": "Fast"})

    def _e3db_read_tags(self, a):
        return _ok({"state": self.servers[a["serverName"]]["state"], "time": 1.0,
                    "tags": {t: self.plc.get(t) for t in a["tags"]}})


def entry(signal: str, visual: str, prop: str, plc_tag: str, dtype: str, direction: str, **kw: Any) -> Dict[str, Any]:
    return {"node_id": kw.pop("node_id", visual), "pid_tag": kw.pop("pid_tag", plc_tag), "signal": signal, "plc_tag": plc_tag,
            "data_type": dtype, "direction": direction,
            "access": "write_to_plc" if direction == "to_plc" else "read_from_plc",
            "visual": visual, "property": prop, "property_exists": False, "eng_lo": None, "eng_hi": None, "units": None, **kw}


def plan_of() -> List[Dict[str, Any]]:
    return [
        entry("pv", "Tank1", "PV", "LT101", "REAL", "to_plc", eng_lo="0", eng_hi="100"),
        entry("run_fb", "Pump1", "RunFb", "P101_RUN", "BOOL", "to_plc"),
        entry("cmd", "Pump1", "Cmd", "P101_CMD", "BOOL", "from_plc"),
        entry("out", "Valve1", "Out", "FIC101_OUT", "REAL", "from_plc"),
    ]


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(state_dir=tmp_path / "state", data_dir=tmp_path / "data")


@pytest.fixture
def rig() -> Rig:
    return Rig()


@pytest.fixture
def made(rig: Rig) -> Rig:
    """A rig whose plan properties already exist (custom) on their visuals."""
    for e in plan_of():
        rig.props[(e["visual"], e["property"])] = {"value": "0" if e["data_type"] == "REAL" else "false", "custom": True}
    return rig


# ---- ensure_signal_properties ----

def test_ensure_signal_properties_creates_missing_in_one_call(rig):
    plan = plan_of()
    out = pid_bind.ensure_signal_properties(rig, plan)
    assert rig.count("create_custom_properties") == 1
    creations = rig.args_of("create_custom_properties")[0]["propertyCreations"]
    by = {(c["VisualName"], c["PropertyName"]): c for c in creations}
    assert set(by) == {("Tank1", "PV"), ("Pump1", "RunFb"), ("Pump1", "Cmd"), ("Valve1", "Out")}
    assert by[("Tank1", "PV")]["PropertyType"] == "double" and by[("Tank1", "PV")]["Value"] == "0"
    assert by[("Pump1", "Cmd")]["PropertyType"] == "bool" and by[("Pump1", "Cmd")]["Value"] == "false"
    assert {"VisualName", "PropertyName", "Value", "PropertyType", "Description"} <= set(creations[0])
    assert out["status"] == "ok" and len(out["created"]) == 4 and out["failed"] == [] and out["existing"] == []
    assert rig.props[("Tank1", "PV")]["custom"] is True
    # one e3db_get_props per visual to find what exists, then a read-back per visual
    assert rig.count("e3db_get_props") >= 3


def test_ensure_signal_properties_leaves_existing_alone(made):
    out = pid_bind.ensure_signal_properties(made, plan_of())
    assert made.count("create_custom_properties") == 0
    assert out["status"] == "ok" and out["created"] == [] and len(out["existing"]) == 4


def test_ensure_signal_properties_read_back_decides_created(rig):
    rig.create_refuse.add(("Valve1", "Out"))  # upstream applies the good items and errors on the bad one
    out = pid_bind.ensure_signal_properties(rig, plan_of())
    created = {(c["visual"], c["property"]) for c in out["created"]}
    assert created == {("Tank1", "PV"), ("Pump1", "RunFb"), ("Pump1", "Cmd")}
    assert [(f["visual"], f["property"]) for f in out["failed"]] == [("Valve1", "Out")]
    assert out["status"] == "unverified" and "cannot create" in out["create_error"]
    # a reply that says ok but creates nothing is not 'created' either
    rig2 = Rig()
    rig2._create_custom_properties = lambda a: _ok("created")  # type: ignore[method-assign]
    out2 = pid_bind.ensure_signal_properties(rig2, plan_of())
    assert out2["created"] == [] and len(out2["failed"]) == 4 and out2["status"] == "unverified"


def test_ensure_signal_properties_unknown_visual_is_failed_not_raised(rig):
    plan = plan_of() + [entry("pv", "Ghost", "PV", "LT101", "REAL", "to_plc")]
    out = pid_bind.ensure_signal_properties(rig, plan)
    assert any(f["visual"] == "Ghost" for f in out["failed"])
    assert len(out["created"]) == 4


# ---- bind_all ----

def bind(rig: Rig, cfg: Config, plan: Optional[List[Dict[str, Any]]] = None, **kw: Any) -> Dict[str, Any]:
    return pid_bind.bind_all(rig, cfg, kw.pop("server", "Echo1"), plan if plan is not None else plan_of(), **kw)


def test_bind_all_one_disconnect_one_load_one_bind_one_connect(rig, cfg):
    out = bind(rig, cfg)
    assert rig.count("disconnect_server") == 1 and rig.count("connect_server") == 1
    assert rig.count("e3db_load_tags") == 1 and rig.count("bind_properties") == 1
    assert rig.count("list_tags") == 1
    assert sorted(rig.args_of("e3db_load_tags")[0]["tags"]) == ["FIC101_OUT", "LT101", "P101_CMD", "P101_RUN"]
    assert len(rig.args_of("bind_properties")[0]["bindings"]) == 4
    order = rig.order()
    assert order.index("disconnect_server") < order.index("e3db_load_tags") < order.index("bind_properties") \
        < order.index("list_bindings", order.index("bind_properties")) < order.index("connect_server")
    assert out["status"] == "ok" and out["bound"] == 4 and out["cycles"] == 1 and out["verified"] is True
    assert out["previous_state"] == "Connected" and out["observed_state"] == "Connected"
    assert out["requested"] == "bind_all" and out["server"] == "Echo1" and out["skipped"] == []
    assert len(out["created_properties"]) == 4


def test_bind_all_sets_planned_access_per_pair(rig, cfg):
    out = bind(rig, cfg)
    assert rig.count("e3db_binding_access") == 4
    assert rig.access[("Tank1", "PV")] == "WriteToPLC" and rig.access[("Pump1", "RunFb")] == "WriteToPLC"
    assert rig.access[("Pump1", "Cmd")] == "ReadFromPLC" and rig.access[("Valve1", "Out")] == "ReadFromPLC"
    assert {(a["visual"], a["property"], a["access"]) for a in out["access"]} == {
        ("Tank1", "PV", "WriteToPLC"), ("Pump1", "RunFb", "WriteToPLC"),
        ("Pump1", "Cmd", "ReadFromPLC"), ("Valve1", "Out", "ReadFromPLC")}


def test_bind_all_reads_back_with_list_bindings(rig, cfg):
    # the bind call is accepted but one binding never shows up in the read-back: it is not counted bound
    real = rig._bind_properties

    def lossy(a):
        res = real({"bindings": a["bindings"]})
        rig.bindings = [b for b in rig.bindings if b["PropertyName"] != "Out"]
        return res
    rig._bind_properties = lossy  # type: ignore[method-assign]
    out = bind(rig, cfg)
    assert rig.count("list_bindings") == 2  # one pre-check, one read-back
    assert out["bound"] == 3 and out["status"] == "unverified" and out["verified"] is False
    assert [n["property"] for n in out["not_bound"]] == ["Out"]


def test_bind_all_missing_tag_skipped_rest_bound(rig, cfg):
    del rig.tag_types["P101_RUN"]
    out = bind(rig, cfg)
    assert [(s["plc_tag"], s["code"]) for s in out["skipped"]] == [("P101_RUN", "tag_not_found")]
    assert {"pid_tag", "signal", "plc_tag", "code", "message"} <= set(out["skipped"][0])
    assert out["bound"] == 3 and out["status"] == "ok"
    assert "P101_RUN" not in rig.args_of("e3db_load_tags")[0]["tags"]
    assert len(rig.args_of("bind_properties")[0]["bindings"]) == 3


def test_bind_all_already_bound_and_duplicate(made, cfg):
    rig = made
    rig.servers["Echo1"]["state"] = "Disconnected"
    rig.bindings = [
        {"VisualName": "Tank1", "PropertyName": "PV", "ServerName": "Echo1", "TagName": "LT101"},       # same tag
        {"VisualName": "Pump1", "PropertyName": "Cmd", "ServerName": "Echo1", "TagName": "OTHER_TAG"},   # another tag
    ]
    out = bind(rig, cfg)
    codes = {s["plc_tag"]: s["code"] for s in out["skipped"]}
    assert codes == {"LT101": "already_bound", "P101_CMD": "duplicate_binding"}
    assert out["already_bound"] == 1 and out["bound"] == 3  # 2 new + the one that was already there
    assert len(rig.args_of("bind_properties")[0]["bindings"]) == 2
    assert out["status"] == "ok"
    # Disconnected before and connect defaults to True: no disconnect needed, one connect
    assert rig.count("disconnect_server") == 0 and rig.count("connect_server") == 1


def test_bind_all_adds_server_with_emulator_address(rig, cfg):
    out = bind(rig, cfg, server="Echo9", address=ADDR)
    assert rig.count("add_server") == 1 and "Echo9" in rig.servers
    assert rig.args_of("e3db_configure_server")[0]["address"] == ADDR
    assert out["added"] is True and out["server"] == "Echo9"
    assert rig.count("bind_properties") == 1 and out["bound"] == 4 and out["status"] == "ok"
    assert rig.servers["Echo9"]["state"] == "Connected"


def test_bind_all_unknown_server_without_address_is_unknown_argument(rig, cfg):
    with pytest.raises(E3DError) as ei:
        bind(rig, cfg, server="Nope")
    assert ei.value.code == "unknown_argument"
    assert rig.count("add_server") == 0 and rig.count("bind_properties") == 0


def test_bind_all_refuses_off_box_address_before_creating(rig, cfg):
    with pytest.raises(E3DError) as ei:
        bind(rig, cfg, server="Echo9", address="logixecho://192.0.2.3/Ctl/Chassis")
    assert ei.value.code == "target_not_emulator"
    assert rig.count("add_server") == 0 and "Echo9" not in rig.servers
    assert rig.calls == []


def test_bind_all_reconnects_after_failure_inside_cycle(rig, cfg):
    rig.fail_once["bind_properties"] = "app_not_responding: bind blew up"
    out = bind(rig, cfg)
    assert rig.servers["Echo1"]["state"] == "Connected"
    assert rig.count("disconnect_server") == 1 and rig.count("connect_server") == 1
    assert out["status"] == "unverified" and out["verified"] is False
    assert out["error"]["code"] == "app_not_responding" and out["observed_state"] == "Connected"
    assert out["bound"] == 0 and len(out["not_bound"]) == 4
    assert rig.count("e3db_binding_access") == 0


def test_bind_all_leaves_disconnected_server_disconnected_when_asked(rig, cfg):
    rig.servers["Echo1"]["state"] = "Disconnected"
    out = bind(rig, cfg, connect=False)
    assert rig.count("connect_server") == 0 and rig.count("disconnect_server") == 0
    assert rig.servers["Echo1"]["state"] == "Disconnected"
    assert out["status"] == "ok" and out["observed_state"] == "Disconnected" and out["bound"] == 4
    # a server that was connected is reconnected even with connect=False
    rig2 = Rig()
    out2 = bind(rig2, cfg, connect=False)
    assert rig2.servers["Echo1"]["state"] == "Connected" and out2["status"] == "ok"


def test_bind_all_property_not_created_is_skipped_with_code(rig, cfg):
    rig.create_refuse.add(("Valve1", "Out"))
    out = bind(rig, cfg)
    assert [(s["property"] if "property" in s else s["plc_tag"], s["code"]) for s in out["skipped"]] == [("FIC101_OUT", "unknown_property")]
    assert out["bound"] == 3 and out["status"] == "ok"


def test_bind_all_plan_entry_without_visual_is_skipped(rig, cfg):
    plan = plan_of() + [entry("pv", None, "PV", "LT101", "REAL", "to_plc", pid_tag="X")]  # type: ignore[arg-type]
    plan[-1]["plc_tag"] = "P101_RUN"
    out = bind(rig, cfg, plan)
    assert any(s["code"] == "invalid_value" for s in out["skipped"])
    assert out["bound"] == 4


# ---- loopcheck ----

@pytest.fixture
def bound(rig, cfg):
    bind(rig, cfg)
    rig.calls.clear()
    return rig


def test_loopcheck_to_plc_writes_and_restores(bound):
    rig = bound
    rig.props[("Tank1", "PV")]["value"] = "7.5"
    rig.props[("Pump1", "RunFb")]["value"] = "False"
    out = pid_bind.loopcheck(rig, "Echo1", [e for e in plan_of() if e["direction"] == "to_plc"], step_s=0.5)
    sets = rig.args_of("e3db_set_many")
    assert len(sets) == 2  # the test values, then the restore
    first = {w["visual"]: w["properties"] for w in sets[0]["writes"]}
    assert first == {"Tank1": {"PV": "50.0"}, "Pump1": {"RunFb": "true"}}  # midpoint of eng range; opposite of current
    second = {w["visual"]: w["properties"] for w in sets[1]["writes"]}
    assert second == {"Tank1": {"PV": "7.5"}, "Pump1": {"RunFb": "False"}}
    assert rig.props[("Tank1", "PV")]["value"] == "7.5" and rig.props[("Pump1", "RunFb")]["value"] == "False"
    assert rig.count("e3db_run_for") == 1 and rig.args_of("e3db_run_for")[0]["seconds"] == 0.5
    assert rig.count("e3db_read_tags") == 1
    order = rig.order()
    assert order.index("e3db_run_for") < order.index("e3db_read_tags") < len(order) - 1 - order[::-1].index("e3db_set_many")
    assert out["status"] == "ok" and out["passed"] == 2 and out["failed"] == 0 and out["restored"] is True
    pv = next(p for p in out["pairs"] if p["signal"] == "pv")
    assert pv["wrote"] == "50.0" and pv["plc_value"] == "50.0" and pv["direction"] == "to_plc" and pv["match"] is True
    assert {"pid_tag", "signal", "plc_tag", "visual", "property", "direction", "wrote", "model_value", "plc_value", "match"} <= set(pv)


def test_loopcheck_to_plc_broken_link_fails(bound):
    bound.broken_links.add("LT101")
    out = pid_bind.loopcheck(bound, "Echo1", [e for e in plan_of() if e["signal"] == "pv"])
    assert out["status"] == "failed" and out["failed"] == 1 and out["pairs"][0]["match"] is False


def test_loopcheck_from_plc_is_passive(bound):
    rig = bound
    rig.plc["P101_CMD"] = "true"
    rig.plc["FIC101_OUT"] = "42.5"
    out = pid_bind.loopcheck(rig, "Echo1", [e for e in plan_of() if e["direction"] == "from_plc"])
    assert rig.count("e3db_set_many") == 0 and rig.count("e3db_force_tag") == 0
    assert rig.count("e3db_run_for") == 1 and rig.count("e3db_read_tags") == 1
    assert out["status"] == "ok" and out["passed"] == 2
    outp = next(p for p in out["pairs"] if p["signal"] == "out")
    assert outp["wrote"] is None and outp["plc_value"] == "42.5" and outp["model_value"] == "42.5" and outp["match"] is True
    # a property that does not follow the tag fails
    rig.broken_links.add("FIC101_OUT")
    rig.plc["FIC101_OUT"] = "10"
    rig.props[("Valve1", "Out")]["value"] = "99"
    out2 = pid_bind.loopcheck(rig, "Echo1", [e for e in plan_of() if e["signal"] == "out"])
    assert out2["status"] == "failed" and out2["failed"] == 1


def test_loopcheck_requires_connected_server(bound, rig):
    rig.servers["Echo1"]["state"] = "Disconnected"
    rig.calls.clear()
    with pytest.raises(E3DError) as ei:
        pid_bind.loopcheck(rig, "Echo1", plan_of())
    assert ei.value.code == "invalid_value" and "Connected" in ei.value.message
    assert rig.order() == ["e3db_status"]  # nothing was written or run
    with pytest.raises(E3DError) as ei2:
        pid_bind.loopcheck(rig, "Nope", plan_of())
    assert ei2.value.code == "unknown_argument"


def test_loopcheck_real_tolerance_and_bool_exact(bound):
    rig = bound
    pv_only = [e for e in plan_of() if e["signal"] == "pv"]
    # within 1e-3 relative: passes; outside: fails
    for plc, expect in (("50.04", True), ("49.96", True), ("50.1", False), ("49.9", False)):
        real = rig._e3db_run_for

        def run(a, plc=plc, real=real):
            res = real(a)
            rig.plc["LT101"] = plc
            return res
        rig._e3db_run_for = run  # type: ignore[method-assign]
        out = pid_bind.loopcheck(rig, "Echo1", pv_only)
        assert out["pairs"][0]["match"] is expect, plc
        rig._e3db_run_for = real  # type: ignore[method-assign]
    # BOOL is an exact match: "True" equals true, but a stale value never does
    fb = [e for e in plan_of() if e["signal"] == "run_fb"]
    assert pid_bind.loopcheck(rig, "Echo1", fb)["pairs"][0]["match"] is True
    rig.broken_links.add("P101_RUN")
    rig.plc["P101_RUN"] = "false"
    assert pid_bind.loopcheck(rig, "Echo1", fb)["pairs"][0]["match"] is False


def test_compare_helpers():
    assert pid_bind._same("REAL", "100", "100.05") is True
    assert pid_bind._same("REAL", "100", "100.2") is False
    assert pid_bind._same("REAL", "0", "0") is True
    assert pid_bind._same("REAL", "1", None) is False
    assert pid_bind._same("BOOL", "True", "true") is True and pid_bind._same("BOOL", "1", "true") is True
    assert pid_bind._same("BOOL", "true", "false") is False and pid_bind._same("BOOL", "true", "maybe") is False


@pytest.mark.parametrize("step", [0.1, 0, -1, 0.3, 100, True, "1"])
def test_loopcheck_step_must_be_binary_fraction(bound, step):
    bound.calls.clear()
    with pytest.raises(E3DError) as ei:
        pid_bind.loopcheck(bound, "Echo1", plan_of(), step_s=step)  # type: ignore[arg-type]
    assert ei.value.code == "invalid_value" and bound.calls == []


def test_loopcheck_restores_even_when_the_step_fails(bound):
    rig = bound
    rig.fail_once["e3db_run_for"] = "app_not_responding: run_for timed out"
    pv = [e for e in plan_of() if e["signal"] == "pv"]
    rig.props[("Tank1", "PV")]["value"] = "3"
    with pytest.raises(E3DError) as ei:
        pid_bind.loopcheck(rig, "Echo1", pv)
    assert ei.value.code == "app_not_responding"
    assert rig.props[("Tank1", "PV")]["value"] == "3"
    assert rig.count("e3db_set_many") == 2


def test_loopcheck_unreadable_property_is_a_failed_pair(bound):
    bound.props.pop(("Tank1", "PV"))
    out = pid_bind.loopcheck(bound, "Echo1", plan_of())
    bad = next(p for p in out["pairs"] if p["signal"] == "pv")
    assert bad["match"] is False and bad["error"]
    assert out["failed"] >= 1 and out["status"] == "failed"


# ---- bridge source text (the C# itself is checked by the compile in make test) ----

def test_get_many_source_reports_errors_per_visual():
    text = (Path(__file__).resolve().parents[2] / "bridge" / "E3dBridge.cs").read_text(encoding="utf-8")
    start = text.index("public McpResult<string> E3dbGetMany(")
    body = text[start:text.index("[McpServerTool", start)]
    assert "foreach (var r in reads)" in body and "catch (Exception e)" in body
    assert "error = msg" in body and "values = new Dictionary<string, string>()" in body
    # the catch sits inside the loop: one bad visual never fails the whole call
    assert body.index("foreach (var r in reads)") < body.index("try {") < body.index("catch (Exception e)") < body.index("return Ok(output)")
    assert "ResolveProp(v, pds, n" in body and "Fmt(p.Get(v))" in body
