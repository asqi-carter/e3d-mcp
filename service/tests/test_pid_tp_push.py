"""service.pid_tp_push (PRD 0020 task D): push, start and verify against a stateful Tanks and Pipes fake.

``TPModel`` extends the ``test_build`` fake model with the T&P catalog, ``e3db_tp`` (info, place, conns, connect, mount,
list), ``e3db_status``, ``e3db_reset_safe``, ``e3db_get_many`` and ``e3db_set_many``. It refuses what the bridge refuses
(connect with the model above time zero, an unknown connector) and it asserts that no T&P number ever reaches
``e3db_set_many``. Failure switches are plain attributes. Nothing here talks to a live model.
"""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from service import pid_layout, pid_parts, pid_tp, pid_tp_push  # noqa: E402
from service.errors import E3DError  # noqa: E402
from service.upstream import UpstreamResult  # noqa: E402
from test_build import FakeModel, vec  # noqa: E402
from test_pid_tp import _chain, _node, _params, _pump, _topo, _valve  # noqa: E402

NS = "Demo3D.Components.TanksAndPipes."
G = 9.80665
NATIVE = {
    pid_tp.TANK: "Tank", pid_tp.SQUARE_TANK: "Tank", pid_tp.MIXER: "Mixer", pid_tp.FLOW_SOURCE: "FlowSource",
    pid_tp.PRESSURE_SOURCE: "PressureSource", pid_tp.CENTRIFUGAL_VFD: "CentrifugalPump",
    pid_tp.CENTRIFUGAL_MAINTAINED: "CentrifugalPump", pid_tp.PD_VFD: "PositiveDisplacementPump",
    pid_tp.PD_MAINTAINED: "PositiveDisplacementPump", pid_tp.CONTROL_VALVE: "ControlValve",
    pid_tp.ONE_WAY_VALVE: "OneWayValve", pid_tp.VALVE: "Valve", pid_tp.DEFAULT_OPEN_VALVE: "DefaultOpenValve",
    pid_tp.FLOW_METER: "FlowMeter",
}
WRITE_LABELS = {"modify_visual", "e3db_set_many", "copy_visual", "delete_visual", "add_catalog_item",
                "e3db_reset_safe", "tp:place", "tp:connect", "tp:mount"}


def fmt(v: Tuple[float, float, float]) -> str:
    return "(%g,%g,%g)" % tuple(v)


class TPModel(FakeModel):
    """Stateful Tanks and Pipes fake on top of the build fake; see the module docstring."""

    def __init__(self, loaded: bool = True) -> None:
        super().__init__()
        self.tp_loaded = loaded
        self.time = 0.0
        self.resets = 0
        self.serial = 0
        self.links: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self.extra_on_connect = 0        # visuals a connect adds on top of the pipes and valves (a runaway)
        self.report_runaway = True       # False: the reply says runaway false and a small new_visuals (a lying reply)
        self.reverse_pipes = False       # every straight pipe runs End to Start along the flow
        self.bad_mount_rotation = False  # mount leaves the component at rotation (0,0,0)
        self.ignore_allow = False        # connect uses a connector outside the allow list
        self.corrupt_props: set = set()  # modify_visual stores these properties one off (the read-back differs)

    # -- helpers
    def labels(self) -> List[str]:
        return [f"tp:{a.get('action')}" if t == "e3db_tp" else t for t, a in self.calls]

    def tp_args(self, action: str) -> List[Dict[str, Any]]:
        return [a for t, a in self.calls if t == "e3db_tp" and a.get("action") == action]

    def modify_infos(self) -> List[Dict[str, Any]]:
        return [i for t, a in self.calls if t == "modify_visual" for i in a["visualInfos"]]

    def by_name(self, name: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
        ids = self.named(name) if isinstance(name, str) else []
        return (ids[0], self.visuals[ids[0]]) if ids else None

    def tp_part(self, name: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
        found = self.by_name(name)
        return found if found and "native" in found[1] else None

    @staticmethod
    def fail(message: str, code: str = "invalid_value") -> UpstreamResult:
        return UpstreamResult(ok=False, error_message=f"{code}: {message}", is_error=True)

    def points(self, v: Dict[str, Any]) -> Dict[str, Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
        if "abs" in v:
            return v["abs"]
        x, y, z = v["loc"]
        if self.round_part(v):
            r, h = float(v["props"].get("TankRadius", 1.0)), float(v["props"].get("TankHeight", 3.0))
            return {"Top": ((x, y + h, z), (0, 1, 0)), "Bottom": ((x, y, z), (0, -1, 0)),
                    "East": ((x + r, y + h / 2, z), (1, 0, 0)), "West": ((x - r, y + h / 2, z), (-1, 0, 0))}
        return {"In": ((x - 0.5, y + 0.3, z), (-1, 0, 0)), "Out": ((x + 0.5, y + 0.3, z), (1, 0, 0))}

    @staticmethod
    def round_part(v: Dict[str, Any]) -> bool:
        return any(w in v["native"] for w in ("Tank", "Mixer", "Source"))

    def bounds(self, v: Dict[str, Any]) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
        x, y, z = v["loc"]
        r, h = (float(v["props"].get("TankRadius", 1.0)), float(v["props"].get("TankHeight", 3.0))) \
            if self.round_part(v) else (0.5, 0.6)
        return (x - r, y, z - r), (x + r, y + h, z + r)

    def new_tp(self, name: str, native: str, parent: Optional[str] = None, **extra: Any) -> str:
        vid = self.add(name, native, (0, 0, 0), parent)
        self.visuals[vid]["native"] = NS + native
        self.visuals[vid].update(extra)
        return vid

    def link(self, a: Tuple[str, str], b: Tuple[str, str]) -> None:
        self.links[a], self.links[b] = b, a

    # -- tools
    def t_e3db_status(self, a):
        return {"time": self.time, "running": False, "visual_count": len(self.visuals)}

    def t_e3db_reset_safe(self, a):
        self.resets += 1
        self.time = 0.0
        return json.dumps({"time": 0.0, "actuators": []})

    def t_add_catalog_item(self, a):
        for item in a["items"]:
            if item["CatalogName"] == pid_tp.CATALOG_NAME:
                native = NATIVE[item["CatalogItemName"]]
                for _ in range(item.get("Count", 1)):
                    vid = self.add(item["CatalogItemName"], native, (0, 0, 0))  # the default name, reused every time
                    self.visuals[vid]["native"] = NS + native
            else:
                super().t_add_catalog_item({"items": [item]})
        return "Success"

    def t_modify_visual(self, a):
        for info in a["visualInfos"]:
            v = self.visuals[info["Id"]]
            if "Name" in info:
                v["Name"] = info["Name"]
            if "WorldLocation" in info:
                v["loc"] = vec(info["WorldLocation"])
            for prop, value in (info.get("Properties") or {}).items():
                assert isinstance(value, (int, float)) and not isinstance(value, bool), (prop, value)
                v["props"][prop] = value + 1 if prop in self.corrupt_props else value
        return "Success"

    @staticmethod
    def text(value: Any) -> str:
        return "True" if value is True else "False" if value is False else str(value)

    def t_e3db_get_many(self, a):
        out = []
        for r in a["reads"]:
            found = self.by_name(r["visual"])
            if found is None:
                out.append({"visual": r["visual"], "values": {}, "error": f"unknown_argument: Visual '{r['visual']}' not found."})
                continue
            v, values, error = found[1], {}, None
            for prop in r["properties"]:
                if prop == "WorldLocation":
                    values[prop] = fmt(v["loc"])
                elif prop == "WorldRotationDegrees":
                    values[prop] = fmt(v["rot"])
                elif prop in v["props"]:
                    values[prop] = self.text(v["props"][prop])
                else:
                    values, error = {}, f"unknown_property: '{prop}' is not a property of '{r['visual']}'."
                    break
            out.append({"visual": r["visual"], "values": values, "error": error})
        return json.dumps(out)

    def t_e3db_set_many(self, a):
        plan = []
        for w in a["writes"]:
            found = self.by_name(w["visual"])
            if found is None:
                return self.fail(f"Visual '{w['visual']}' not found. Nothing was written.", "unknown_argument")
            for prop, value in w["properties"].items():
                assert value in ("true", "false"), f"T&P numbers never go through e3db_set_many: {w['visual']}.{prop}={value}"
                plan.append((w["visual"], found[1], prop, value == "true"))
        results: Dict[str, List[Dict[str, Any]]] = {}
        for visual, v, prop, value in plan:
            before = self.text(v["props"].get(prop))
            if not a.get("dryRun"):
                v["props"][prop] = value
            results.setdefault(visual, []).append({"property": prop, "before": before, "after": self.text(v["props"].get(prop)),
                                                   "written": not a.get("dryRun"), "verified": not a.get("dryRun"), "error": None})
        return json.dumps([{"visual": k, "results": r} for k, r in results.items()])

    # -- e3db_tp
    def t_e3db_tp(self, a):
        action = a.get("action")
        if action == "info":
            return {"found": self.tp_loaded, "assembly_version": "1.0.0" if self.tp_loaded else None}
        if not self.tp_loaded:
            return self.fail("Tanks and Pipes is not loaded.")
        return getattr(self, "tp_" + str(action))(a)

    def tp_place(self, a):
        found = self.tp_part(a.get("visual"))
        if found is None:
            return self.fail(f"'{a.get('visual')}' is not a Tanks and Pipes part. Nothing was changed.")
        v = found[1]
        v["loc"] = tuple(vec(a["base"]))
        lo, hi = self.bounds(v)
        return {"visual": v["Name"], "location": fmt(v["loc"]), "bounds_min": fmt(lo), "bounds_max": fmt(hi)}

    def tp_conns(self, a):
        found = self.tp_part(a.get("visual"))
        if found is None:
            return self.fail(f"Visual '{a.get('visual')}' not found.", "unknown_argument")
        vid, v = found
        rows = []
        for name, (centre, normal) in self.points(v).items():
            other = self.links.get((vid, name))
            rows.append({"name": name, "world_center": fmt(centre), "world_normal": fmt(normal),
                         "connected_to": f"{self.visuals[other[0]]['Name']}.{other[1]}" if other else None, "enabled": True})
        return rows

    def tp_list(self, a):
        prefix = a.get("prefix") or ""
        roots = {i for i, v in self.visuals.items() if "native" in v and v["Name"].startswith(prefix)}
        rows = []
        for i, v in self.visuals.items():
            under, p = False, v["parent"]
            while p is not None and not under:
                under, p = p in roots, self.visuals[p]["parent"] if p in self.visuals else None
            if "native" in v and (i in roots or under):
                parent = self.visuals[v["parent"]]["Name"] if v["parent"] in self.visuals else None
                rows.append({"name": v["Name"], "native_type": v["native"], "parent": parent})
        return rows

    def pick(self, vid: str, v: Dict[str, Any], allow: Optional[List[str]], arg: str):
        points = self.points(v)
        if allow is not None:
            if not allow:
                return self.fail(f"{arg} is empty: no connector could be used. Nothing was done.")
            for name in allow:
                if name not in points:
                    return self.fail(f"{arg} names '{name}', which '{v['Name']}' does not have. Nothing was done.")
                if (vid, name) in self.links:
                    return self.fail(f"{arg} names '{name}' of '{v['Name']}', which is already connected. Nothing was done.")
        free = [n for n in points if (vid, n) not in self.links]
        if self.ignore_allow and allow:
            free = [n for n in free if n not in allow] or free
        elif allow:
            free = [n for n in allow]
        return free[0]

    def add_named(self, stem: str, native: str, parent: str, **extra: Any) -> str:
        self.serial += 1
        return self.new_tp(f"{stem}{self.serial}", native, parent, **extra)

    def tp_connect(self, a):
        if self.time > 0:
            return self.fail("connect only in the reset state: the app is running or the document time is above zero. "
                             "Reset first (e3db_reset_safe). Nothing was done.")
        f, t = self.tp_part(a.get("from")), self.tp_part(a.get("to"))
        for name, found in ((a.get("from"), f), (a.get("to"), t)):
            if found is None:
                return self.fail(f"'{name}' is not a Tanks and Pipes part. Nothing was done.")
        (fid, fv), (tid, tv) = f, t
        cf, ct = self.pick(fid, fv, a.get("allow_from"), "allow_from"), None
        if isinstance(cf, UpstreamResult):
            return cf
        ct = self.pick(tid, tv, a.get("allow_to"), "allow_to")
        if isinstance(ct, UpstreamResult):
            return ct
        (p0, n0), (p1, n1) = self.points(fv)[cf], self.points(tv)[ct]
        q1 = tuple(p0[i] + 0.5 * n0[i] for i in range(3))
        q2 = tuple(p1[i] + 0.5 * n1[i] for i in range(3))
        poly = [p0, q1, q2, p1]
        before = len(self.visuals)
        chain: List[Tuple[str, str, str]] = []  # (visual id, near connector, far connector) in flow order
        added: List[str] = []
        for i in range(3):
            s, e = poly[i], poly[i + 1]
            dx, dy, dz = e[0] - s[0], e[1] - s[1], e[2] - s[2]
            rot = (0.0, round(math.degrees(math.atan2(dx, dz)), 3), round(math.degrees(math.asin(dy / math.dist(s, e))), 3))
            ends = (e, s) if self.reverse_pipes else (s, e)
            pid = self.add_named("Pipe", "Pipe", fid, abs={"Start": (ends[0], (0, 0, 0)), "End": (ends[1], (0, 0, 0))})
            self.visuals[pid]["rot"] = rot
            chain.append((pid, "End" if self.reverse_pipes else "Start", "Start" if self.reverse_pipes else "End"))
            added.append(pid)
            if i < 2:
                bid = self.add_named("Bend", "PipeBend", fid, abs={"A": (e, (0, 0, 0)), "B": (e, (0, 0, 0))})
                chain.append((bid, "A", "B"))
                added.append(bid)
        prev: Tuple[str, str] = (fid, cf)
        for vid, near, far in chain:
            self.link(prev, (vid, near))
            prev = (vid, far)
        self.link(prev, (tid, ct))
        valves = [self.add_named("Valve", "Valve", fid, abs={}) for _ in range(2)]
        for _ in range(self.extra_on_connect):
            self.add_named("Pipe", "Pipe", fid, abs={})
        new = len(self.visuals) - before
        limit = a.get("max_new_visuals", 200)
        shown = new if self.report_runaway else len(added) + len(valves)
        return {"from": fv["Name"], "to": tv["Name"], "new_visuals": shown, "visual_count_before": before,
                "visual_count_after": len(self.visuals) if self.report_runaway else before + shown,
                "pipes": [self.visuals[i]["Name"] for i in added], "valves": [self.visuals[i]["Name"] for i in valves],
                "from_connector": cf, "to_connector": ct,
                "rule_ok": cf in (a.get("allow_from") or [cf]) and ct in (a.get("allow_to") or [ct]),
                "runaway": new > limit if self.report_runaway else False, "ms": 1}

    def tp_mount(self, a):
        comp, seg = self.tp_part(a.get("component")), self.by_name(a.get("pipe"))
        if comp is None or seg is None:
            return self.fail("component or pipe not found. Nothing was changed.", "unknown_argument")
        sv = seg[1]
        if "Start" not in sv.get("abs", {}) or "End" not in sv.get("abs", {}):
            return self.fail(f"'{sv['Name']}' has no Start connector (is it a pipe segment?). Nothing was changed.")
        f = a.get("fraction")
        if not isinstance(f, (int, float)) or not 0 <= f <= 1:
            return self.fail("fraction must be between 0 and 1. Nothing was changed.")
        s, e = sv["abs"]["Start"][0], sv["abs"]["End"][0]
        cv = comp[1]
        cv["parent"] = seg[0]
        cv["rot"] = (0.0, 0.0, 0.0) if self.bad_mount_rotation else sv["rot"]
        cv["loc"] = tuple(s[i] + (e[i] - s[i]) * f for i in range(3))
        return {"component": cv["Name"], "pipe": sv["Name"], "location": fmt(cv["loc"]), "rotation": fmt(cv["rot"]),
                "pipe_rotation": fmt(sv["rot"]), "parent": sv["Name"]}


# ------------------------------------------------------------------ graphs and helpers


def _prep(topo: Any) -> Dict[str, Any]:
    source = pid_parts.get("tanks_and_pipes")
    return {"source": source, "graph": topo.graph, "problems": [], "warnings": [], "topology": topo,
            "layout": pid_layout.layout(topo, source)}


def _tanks(positions: Dict[str, Tuple[float, float]], flows: List[Tuple[str, str]]) -> Any:
    nodes = []
    for nid, (x, y) in positions.items():
        n = _node(nid, x=x)
        n["provenance"][0]["bbox"] = [x, y, x + 0.02, y + 0.02]
        nodes.append(n)
    return _topo(nodes, flows)


def chain_prep() -> Dict[str, Any]:
    """TK-A -> P-1 (centrifugal pump) -> V-1 (default open valve) -> TK-B: one connection, two mounts."""
    return _prep(_chain(_pump(), _valve("V-1")))


def two_connections() -> Dict[str, Any]:
    return _prep(_tanks({"TK-A": (0.05, 0.4), "TK-B": (0.4, 0.4), "TK-C": (0.8, 0.4)}, [("TK-A", "TK-B"), ("TK-B", "TK-C")]))


def merging() -> Dict[str, Any]:
    return _prep(_tanks({"TK-A": (0.05, 0.4), "TK-B": (0.05, 0.45), "TK-C": (0.8, 0.4)}, [("TK-A", "TK-C"), ("TK-B", "TK-C")]))


def start_prep() -> Dict[str, Any]:
    """SRC-1 (flow source) -> P-1 -> CV-1 (control valve) -> V-2 (actuated valve) -> TK-B."""
    src = _node("SRC-1", "Boundary", "source", x=0.05)
    mids = [_pump(), _valve("CV-1", "control_valve"), _valve("V-2", actuator="solenoid")]
    nodes = [src] + [dict(m, provenance=[{"sheet": "S1", "bbox": [0.2 + 0.1 * i, 0.4, 0.22 + 0.1 * i, 0.42]}])
                     for i, m in enumerate(mids)] + [_node("TK-B", x=0.9)]
    ids = [n["id"] for n in nodes]
    return _prep(_topo(nodes, list(zip(ids, ids[1:]))))


TANK_FIELDS = {"diameter_m": 2.0, "height_m": 3.0, "level0_frac": 0.5}
PARAMS = _params(nodes={"TK-A": dict(TANK_FIELDS), "TK-B": dict(TANK_FIELDS)})
SOLUTION = SimpleNamespace(pumps={"P-1": {"q_m3h": 36.0, "head_m": 20.0}})
START_PARAMS = _params(nodes={"TK-B": dict(TANK_FIELDS), "CV-1": {"opening0_frac": 0.6, "stroke_s": 5.0}},
                       boundaries={"SRC-1": {"q_m3h": 30.0}})


def push(model: TPModel, prep: Optional[Dict[str, Any]] = None, params: Any = PARAMS, solution: Any = None,
         **kw: Any) -> Dict[str, Any]:
    return pid_tp_push.push(model, prep or chain_prep(), "Plant", True, params, solution, **kw)


def after_first(labels: List[str], label: str) -> List[str]:
    return labels[labels.index(label) + 1:]


# ------------------------------------------------------------------ push: order and guards


def test_push_refuses_when_tp_not_loaded_before_any_write():
    m = TPModel(loaded=False)
    with pytest.raises(E3DError) as ei:
        push(m)
    assert ei.value.code == "invalid_value"
    assert "not loaded" in ei.value.message
    assert m.calls == [("e3db_tp", {"action": "info"})]


def test_push_refuses_a_graph_with_sizing_problems_before_any_call():
    m = TPModel()
    bad = _params(nodes={"TK-A": {"diameter_m": -1.0, "height_m": 3.0}})
    with pytest.raises(E3DError) as ei:
        push(m, params=bad)
    assert ei.value.code == "invalid_value"
    assert m.calls == []


def test_push_resets_before_first_connect():
    m = TPModel()
    m.time = 5.0  # the model sits above time zero: a connect would be refused unless push resets first
    result = push(m)
    labels = m.labels()
    first_connect = labels.index("tp:connect")
    assert labels[:first_connect].count("e3db_reset_safe") == 1
    assert labels.index("e3db_reset_safe") < first_connect
    assert result["status"] == "ok", result["errors"]


def test_push_names_parts_by_id_not_default_name():
    m = TPModel()
    stray = m.add(pid_tp.TANK, "Tank", (9, 9, 9))  # a visual that already has the catalog default name
    result = push(m)
    assert m.visuals[stray]["Name"] == pid_tp.TANK  # never renamed
    renames = [i for i in m.modify_infos() if "Name" in i and i["Name"].startswith("Plant__")]
    assert {i["Name"] for i in renames} == {"Plant__TK-A", "Plant__TK-B", "Plant__P-1", "Plant__V-1"}
    assert all(i.get("Id") for i in renames)
    by_id = {n["visual"]: n["id"] for n in result["nodes"]}
    for name, vid in by_id.items():
        assert m.visuals[vid]["Name"] == name
    assert len(m.named("Plant__TK-A")) == len(m.named("Plant__TK-B")) == 1
    assert by_id["Plant__TK-A"] != by_id["Plant__TK-B"] and stray not in by_id.values()
    assert len(m.named(pid_tp.TANK)) == 1


def test_push_sizes_in_one_modify_visual_si():
    m = TPModel()
    result = push(m)
    sized = [(t, a) for t, a in m.calls if t == "modify_visual" and any("Properties" in i for i in a["visualInfos"])]
    assert len(sized) == 1
    infos = sized[0][1]["visualInfos"]
    assert {m.visuals[i["Id"]]["Name"] for i in infos} == {"Plant__TK-A", "Plant__TK-B"}
    for i in infos:
        assert i["Properties"] == {"TankRadius": 1.0, "TankHeight": 3.0, "InitialFill": 0.5}
    assert m.labels().index("modify_visual") < m.labels().index("tp:place")
    assert result["status"] == "ok", result["errors"]


def test_push_never_writes_tp_numbers_through_set_many():
    m = TPModel()  # its e3db_set_many asserts on any non-boolean text
    result = push(m, solution=SOLUTION)
    assert "e3db_set_many" not in m.labels()
    assert result["status"] == "ok", result["errors"]


def test_one_pair_per_connect_call():
    m = TPModel()
    result = push(m, two_connections())
    connects = m.tp_args("connect")
    assert len(connects) == 2
    assert [(c["from"], c["to"]) for c in connects] == [("Plant__TK-A", "Plant__TK-B"), ("Plant__TK-B", "Plant__TK-C")]
    assert all(isinstance(c["from"], str) and isinstance(c["to"], str) for c in connects)
    assert result["status"] == "ok", result["errors"]


def test_connect_passes_allowed_connectors():
    m = TPModel()
    result = push(m, merging())
    first, second = m.tp_args("connect")
    assert first["allow_from"][0] == "Bottom" and "Top" not in first["allow_from"]
    assert first["allow_to"][0] == "Top"
    # the second connection reads fresh connectors: TK-C's Top is taken by the first pipe
    assert "Top" not in second["allow_to"] and second["allow_to"]
    labels = m.labels()
    connects = [i for i, label in enumerate(labels) if label == "tp:connect"]
    assert labels[connects[0] + 1:connects[1]].count("tp:conns") >= 2
    assert first["max_new_visuals"] == pid_tp_push.DEFAULT_MAX_NEW_VISUALS
    assert result["status"] == "ok", result["errors"]


def test_guard_stops_on_runaway_reply():
    m = TPModel()
    m.extra_on_connect = 900
    result = push(m, two_connections())
    assert result["status"] == "runaway"
    assert result["runaway"]["reply_runaway"] is True
    assert len(m.tp_args("connect")) == 1
    assert len(result["not_attempted"]) == 1
    labels = m.labels()
    assert not any(label in WRITE_LABELS for label in labels[labels.index("tp:connect") + 1:])


def test_guard_stops_on_visual_count_growth():
    m = TPModel()
    m.extra_on_connect = 100
    m.report_runaway = False  # the reply claims runaway false and a small new_visuals: only e3db_status shows the growth
    result = push(m, two_connections(), max_new_visuals=50)
    assert result["status"] == "runaway"
    assert result["runaway"]["reply_runaway"] is False
    assert result["runaway"]["visual_count_after"] - result["runaway"]["visual_count_before"] > 50
    assert len(m.tp_args("connect")) == 1
    labels = m.labels()
    assert not any(label in WRITE_LABELS for label in labels[labels.index("tp:connect") + 1:])


def test_rule_violation_listed():
    m = TPModel()
    m.ignore_allow = True
    result = push(m)
    assert len(result["rule_violations"]) == 1
    violation = result["rule_violations"][0]
    assert violation["from"] == "Plant__TK-A" and violation["from_connector"] not in violation["allow_from"]
    assert result["status"] == "unverified"


# ------------------------------------------------------------------ push: mounts, duty, read-back


def _mounted_rotations(m: TPModel) -> Dict[str, Tuple[Any, Any]]:
    out = {}
    for name in ("Plant__P-1", "Plant__V-1"):
        v = m.by_name(name)[1]
        out[name] = (v["rot"], m.visuals[v["parent"]]["rot"] if v["parent"] else None)
    return out


def test_mount_copies_rotation_and_flags_unaligned():
    m = TPModel()
    result = push(m)
    assert result["mount_unaligned"] == []
    assert [x["aligned"] for x in result["mounts"]] == [True, True]
    for rot, pipe_rot in _mounted_rotations(m).values():
        assert rot == pipe_rot and pipe_rot != (0.0, 0.0, 0.0)
    assert result["status"] == "ok", result["errors"]

    bad = TPModel()
    bad.bad_mount_rotation = True
    result = push(bad)
    assert sorted(result["mount_unaligned"]) == ["Plant__P-1", "Plant__V-1"]
    assert result["status"] == "unverified"


def test_mount_fraction_follows_the_flow_on_reversed_pipes():
    spots = []
    for reverse in (False, True):
        m = TPModel()
        m.reverse_pipes = reverse
        push(m)
        spots.append([m.by_name(n)[1]["loc"] for n in ("Plant__P-1", "Plant__V-1")])
    for a, b in zip(*spots):
        assert all(abs(a[i] - b[i]) < 1e-6 for i in range(3))


def test_push_duty_writes_si():
    m = TPModel()
    result = push(m, solution=SOLUTION)
    pump = m.by_name("Plant__P-1")
    duty = [i for i in m.modify_infos() if "TargetFlow" in (i.get("Properties") or {})]
    assert len(duty) == 1 and duty[0]["Id"] == pump[0]
    assert duty[0]["Properties"]["TargetFlow"] == pytest.approx(36.0 / 3600.0)
    assert duty[0]["Properties"]["TargetPressure"] == pytest.approx(1000.0 * G * 20.0)
    assert pump[1]["props"]["TargetFlow"] == pytest.approx(0.01)
    labels = m.labels()
    assert labels.index("tp:mount") < max(i for i, x in enumerate(labels) if x == "modify_visual")
    assert result["status"] == "ok", result["errors"]


def test_push_ends_reset_with_nothing_started():
    m = TPModel()
    result = push(m, solution=SOLUTION)
    labels = m.labels()
    last_write = max(i for i, label in enumerate(labels) if label in WRITE_LABELS)
    assert labels[last_write] == "e3db_reset_safe"
    assert last_write > max(i for i, label in enumerate(labels) if label == "modify_visual")
    assert m.resets == 2
    assert m.time == 0.0
    assert not any(v["props"].get(p) is True for v in m.visuals.values() for p in ("Start", "Energised", "Active"))
    assert result["status"] == "ok"


def _fallback_prep() -> Dict[str, Any]:
    nodes = [_node("TK-A", x=0.05), _pump(), _node("TK-B", x=0.9), _node("E-1", "Equipment", "heat_exchanger", x=0.5)]
    nodes[1] = dict(nodes[1], provenance=[{"sheet": "S1", "bbox": [0.3, 0.4, 0.32, 0.42]}])
    return _prep(_topo(nodes, [("TK-A", "P-1"), ("P-1", "TK-B")]))


def test_push_fallback_parts_without_pipes():
    m = TPModel()
    result = push(m, _fallback_prep())
    names = [it["CopyModifier"]["Name"] for t, a in m.calls if t == "copy_visual" for it in a["copyVisuals"]]
    assert "Plant__E-1" in names and "Plant__process_host" in names
    assert not any(re.search(r"pipe_\d+_\d+$", n) for n in names)
    assert not any(n.startswith(("Plant__TK-A", "Plant__TK-B", "Plant__P-1")) for n in names)
    assert [f["node_id"] for f in result["fallback"]] == ["E-1"]
    assert all("Plant__E-1" not in (a["from"], a["to"]) for a in m.tp_args("connect"))
    assert result["status"] == "ok", result["errors"]
    assert next(n for n in result["nodes"] if n["node_id"] == "E-1")["catalog"] == pid_tp.FALLBACK


def test_push_read_back_decides_status():
    ok = push(TPModel())
    assert ok["status"] == "ok" and ok["readback"]["verified"] and ok["readback"]["checked"] > 0
    assert all(n["verified"] for n in ok["nodes"])

    m = TPModel()
    m.corrupt_props = {"TankHeight"}  # modify_visual accepts the write but the model keeps another value
    result = push(m)
    assert result["status"] == "unverified"
    assert result["readback"]["verified"] is False
    assert {f["property"] for f in result["readback"]["failures"]} == {"TankHeight"}
    assert not any(n["verified"] for n in result["nodes"] if n["catalog"] != pid_tp.FALLBACK)


# ------------------------------------------------------------------ start


def _pushed_start_model() -> TPModel:
    m = TPModel()
    solution = SimpleNamespace(pumps={"P-1": {"q_m3h": 30.0, "head_m": 15.0}})
    result = pid_tp_push.push(m, START_PREP, "Plant", True, START_PARAMS, solution)
    assert result["status"] == "ok", result["errors"]
    return m


START_PREP = start_prep()


def _start(m: TPModel) -> Dict[str, Any]:
    solution = SimpleNamespace(pumps={"P-1": {"q_m3h": 30.0, "head_m": 15.0}})
    return pid_tp_push.start(m, START_PREP, "Plant", START_PARAMS, solution)


def test_start_order_reset_energise_open_activate_start():
    m = _pushed_start_model()
    mark = len(m.calls)
    out = _start(m)
    assert out["status"] == "ok", out
    assert [s["step"] for s in out["steps"]] == ["reset", "energise", "open", "activate", "start"]
    assert all(s["verified"] for s in out["steps"])
    writes = [label for label in m.labels()[mark:] if label in ("e3db_reset_safe", "e3db_set_many", "modify_visual")
              or label.startswith("tp:") and label != "tp:list"]
    assert writes == ["e3db_reset_safe", "e3db_set_many", "modify_visual", "e3db_set_many", "e3db_set_many"]
    assert "tp:connect" not in m.labels()[mark:]
    assert m.by_name("Plant__P-1")[1]["props"]["Start"] is True
    assert m.by_name("Plant__SRC-1")[1]["props"]["Active"] is True
    assert m.by_name("Plant__V-2")[1]["props"]["Energised"] is True
    assert m.by_name("Plant__CV-1")[1]["props"]["VariableInput"] == pytest.approx(0.6)


def test_start_booleans_through_set_many_numbers_through_modify_visual():
    m = _pushed_start_model()
    mark = len(m.calls)
    out = _start(m)
    assert out["status"] == "ok", out
    sent = [w for t, a in m.calls[mark:] if t == "e3db_set_many" for w in a["writes"]]
    assert sent and all(v in ("true", "false") for w in sent for v in w["properties"].values())
    assert not any("VariableInput" in w["properties"] for w in sent)
    opened = [i for t, a in m.calls[mark:] if t == "modify_visual" for i in a["visualInfos"]]
    assert len(opened) == 1 and opened[0]["Properties"] == {"VariableInput": 0.6}
    assert opened[0]["Id"] == m.by_name("Plant__CV-1")[0]


def test_start_stops_at_a_step_that_does_not_verify():
    m = _pushed_start_model()
    m.corrupt_props = {"VariableInput"}
    out = _start(m)
    assert out["status"] == "unverified" and out["stopped_at"] == "open"
    assert [s["step"] for s in out["steps"]][-1] == "open"
    assert "Start" not in m.by_name("Plant__P-1")[1]["props"]


# ------------------------------------------------------------------ verify


READ_ONLY = {"tp:info", "tp:list", "tp:conns", "e3db_get_many", "e3db_group_census", "e3db_status", "enumerate_document",
             "find_visual"}


def test_verify_is_read_only():
    m = TPModel()
    prep = chain_prep()
    assert push(m, prep)["status"] == "ok"
    mark = len(m.calls)
    out = pid_tp_push.verify(m, prep, "Plant", PARAMS)
    assert out["status"] == "ok", out
    assert len(m.calls) > mark
    assert set(m.labels()[mark:]) <= READ_ONLY
    assert [c["present"] for c in out["connections"]] == [True]
    assert [(x["present"], x["aligned"]) for x in out["mounts"]] == [(True, True), (True, True)]
    assert out["missing"] == [] and out["misplaced"] == [] and out["orphans"] == []


def test_verify_reports_missing_connection():
    m = TPModel()
    prep = chain_prep()
    assert push(m, prep)["status"] == "ok"
    m.links.clear()  # the pipes are still there but nothing joins the tanks
    out = pid_tp_push.verify(m, prep, "Plant", PARAMS)
    assert out["status"] == "unverified"
    assert out["connections"] == [{"from": "Plant__TK-A", "to": "Plant__TK-B", "present": False}]


def test_verify_reports_a_missing_and_a_misplaced_part():
    m = TPModel()
    prep = chain_prep()
    assert push(m, prep)["status"] == "ok"
    m.by_name("Plant__TK-A")[1]["loc"] = (50.0, 0.0, 50.0)
    m.visuals.pop(m.by_name("Plant__TK-B")[0])
    out = pid_tp_push.verify(m, prep, "Plant", PARAMS)
    assert out["status"] == "unverified"
    assert "Plant__TK-B" in out["missing"]
    assert [x["name"] for x in out["misplaced"]] == ["Plant__TK-A"]
