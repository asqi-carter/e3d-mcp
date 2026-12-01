"""Steady-state solver for the reference process model (PRD 0019, Task A). Standard library only.

:func:`solve` finds, by mass balance with every tank at steady state: the flow on each run, each pump's duty point,
each control valve's opening, line velocities, tank levels and the scalars downstream. Problems are returned as
flags (``pump_cannot_deliver``, ``tank_not_balanced``, ``velocity_out_of_range``, ``loop_no_authority``,
``underdetermined``, ``infeasible``), each with the node and a sentence; nothing is guessed. :func:`write_params`
returns a sidecar with the solved operating point filled in. SI inside, m3/h at the interfaces that say so.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import process as P

FLAGS = ("pump_cannot_deliver", "tank_not_balanced", "velocity_out_of_range", "loop_no_authority", "underdetermined",
         "infeasible")
DEFAULT_VELOCITY_BAND = (0.5, 3.0)
AUTHORITY_LO, AUTHORITY_HI = 0.05, 0.95
TOL_M3S = 1e-7  # mass balance tolerance (about 0.0004 m3/h)
FLOW_TOL_M = 1e-6


@dataclass
class Solution:
    """Result of :func:`solve`. Flows in m3/h, heads and levels in m, velocities in m/s."""

    chain_flows_m3h: Dict[str, float] = field(default_factory=dict)
    run_flows_m3h: Dict[str, float] = field(default_factory=dict)
    pumps: Dict[str, Dict[str, float]] = field(default_factory=dict)
    valves: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    tanks: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    velocities_m_s: Dict[str, float] = field(default_factory=dict)
    run_scalars: Dict[str, Dict[str, float]] = field(default_factory=dict)
    flags: List[Dict[str, str]] = field(default_factory=list)
    decided: Dict[str, List[str]] = field(default_factory=lambda: {"valves": [], "tanks": [], "pumps": []})

    @property
    def ok(self) -> bool:
        """True when no flag was raised."""
        return not self.flags

    def flag(self, name: str, node: str, message: str) -> None:
        """Add a flag once per (name, node, message)."""
        item = {"flag": name, "node": node, "message": message}
        if item not in self.flags:
            self.flags.append(item)

    def to_dict(self) -> Dict[str, Any]:
        """Plain-JSON form (deterministic key order)."""
        return {"ok": self.ok, "flags": [dict(f) for f in self.flags], "chain_flows_m3h": dict(self.chain_flows_m3h),
                "run_flows_m3h": dict(self.run_flows_m3h), "pumps": {k: dict(v) for k, v in self.pumps.items()},
                "valves": {k: dict(v) for k, v in self.valves.items()},
                "tanks": {k: dict(v) for k, v in self.tanks.items()}, "velocities_m_s": dict(self.velocities_m_s),
                "run_scalars": {k: dict(v) for k, v in self.run_scalars.items()},
                "decided": {k: list(v) for k, v in self.decided.items()}}


def _split_rules(topology: Any, design: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """Valid split rules from the design: every outlet run named once, fractions adding to one."""
    outs: Dict[str, List[str]] = {}
    for r in topology.runs:
        if r["from"] is not None:
            outs.setdefault(r["from"], []).append(r["id"])
    rules: Dict[str, Dict[str, float]] = {}
    for node, rule in sorted((design.get("splits") or {}).items()):
        fr = {k: float(v) for k, v in rule.items()} if isinstance(rule, dict) else {}
        if sorted(fr) == sorted(outs.get(node, [])) and abs(sum(fr.values()) - 1.0) < 1e-6 \
                and all(v >= 0 for v in fr.values()):
            rules[node] = fr
    return rules


def _merges(topology: Any) -> List[str]:
    """Pass-through nodes where flows join into a single outlet: a join needs no rule."""
    ins: Dict[str, int] = {}
    outs: Dict[str, int] = {}
    for r in topology.runs:
        if r["to"] is not None:
            ins[r["to"]] = ins.get(r["to"], 0) + 1
        if r["from"] is not None:
            outs[r["from"]] = outs.get(r["from"], 0) + 1
    items = {i["id"]: i for i in topology.items}
    return sorted(n for n, c in ins.items() if c > 1 and outs.get(n) == 1 and n in items
                  and items[n].get("kind") != "heat_exchanger" and items[n].get("type") not in ("Boundary",)
                  and items[n].get("kind") != "tank")


class _Solver:
    def __init__(self, topology: Any, params: P.Params, design: Dict[str, Any]) -> None:
        self.topology, self.design = topology, design
        self.rules = _split_rules(topology, design)
        junctions = sorted(set(self.rules) | set(_merges(topology)))
        self.net = P.Network(topology, params, junctions)
        for node, q in sorted((design.get("sources") or {}).items()):
            self.net.params.boundaries.setdefault(node, {})["q_m3h"] = float(q)
        self.sol = Solution()
        self.q: Dict[str, float] = {}  # chain id -> m3/s
        self.level: Dict[str, float] = {}  # tank id -> m
        self.chain = {c.id: c for c in self.net.chains}
        self.sp: Dict[str, Optional[float]] = {}
        self.loops: List[Dict[str, Any]] = []
        self.flow_loop: Dict[str, Dict[str, Any]] = {}  # chain id -> loop
        self.level_loop: Dict[str, Dict[str, Any]] = {}  # tank id -> loop
        self.balance_valve: Dict[str, str] = {}  # chain id -> loop id (final element of a level loop)
        self.util_loop: Dict[str, Tuple[Dict[str, Any], str]] = {}  # chain id -> (loop, exchanger id)
        self.final_of: Dict[str, Dict[str, Any]] = {}  # element id -> loop
        self.scalars_at: Dict[str, Dict[str, float]] = {}  # tank id -> scalars
        self.profile: Dict[str, Dict[str, List[float]]] = {}  # name -> chain id -> values
        self._classify_loops()

    # ---- loops
    def _classify_loops(self) -> None:
        net, topo = self.net, self.topology
        attach = {a["id"]: a for a in topo.attachments if a["kind"] == "instrument"}
        graph = topo.graph
        for lp in topo.loops:
            if lp.get("loop_type") != "control" or not lp.get("sensors") or not lp.get("final_elements"):
                continue
            sensor, final = lp["sensors"][0], lp["final_elements"][0]
            sp = (self.design.get("setpoints") or {}).get(lp["id"], net.params.loops.get(lp["id"], {}).get("sp"))
            variable = lp.get("variable") or ""
            self.final_of[final] = lp
            self.sp[lp["id"]] = None if sp is None else float(sp)
            if variable == "level":
                a = attach.get(sensor)
                if a and a["target_kind"] == "item" and a["target"] in net.tanks and self.sp[lp["id"]] is not None:
                    self.level_loop[a["target"]] = lp
                    self.level[a["target"]] = self.sp[lp["id"]]
                    for c in net.chains:
                        if final in c.nodes and a["target"] in (c.start, c.end):
                            self.balance_valve[c.id] = lp["id"]
            elif variable == "flow":
                for c in net.chains:
                    if sensor in c.nodes and final in c.nodes and self.sp[lp["id"]] is not None:
                        self.flow_loop[c.id] = lp
            elif variable:
                for c in net.chains:
                    for n in c.nodes:
                        f = net.params.nodes.get(n, {})
                        tgt = f.get("target")
                        if final in c.nodes and f.get("scalar") == variable and isinstance(tgt, dict) \
                                and tgt.get("from_utility") in c.runs and self.sp[lp["id"]] is not None:
                            self.util_loop[c.id] = (lp, n)
        del graph

    # ---- flows
    def _blocked_known(self, c: P.Chain) -> bool:
        """Blocked by something the solver does not size: a closed manual valve or a stopped pump."""
        for n in c.nodes:
            v, p = self.net.valves.get(n), self.net.pumps.get(n)
            if v is not None and v.closed and n not in self.final_of:
                return True
            if p is not None and not p.active and n not in self.final_of:
                return True
        return not self.net.usable(c)

    def _known_flow(self, c: P.Chain) -> Optional[float]:
        net = self.net
        if self._blocked_known(c):
            return 0.0
        if c.id in self.flow_loop:
            return self.sp[self.flow_loop[c.id]["id"]] / 3600.0
        pd = net.pd_flow(c)
        if pd is not None:
            return pd
        if net.roles.get(c.start) == "source" and net.boundary(c.start)["q_m3h"] is not None:
            return float(net.boundary(c.start)["q_m3h"]) / 3600.0
        return None

    def _hydraulic(self, c: P.Chain) -> bool:
        """True when the flow follows from the heads alone (no loop or fixed flow decides it)."""
        return c.id not in self.balance_valve and c.id not in self.util_loop \
            and self.net.roles.get(c.start) != "junction"

    def _other_end_known(self, c: P.Chain, tank: str) -> bool:
        for end in (c.start, c.end):
            if end != tank and self.net.roles.get(end) == "tank" and end not in self.level:
                return False
        return True

    def sweep(self) -> None:
        net = self.net
        for c in net.chains:
            k = self._known_flow(c)
            if k is not None:
                self.q[c.id] = k
        for _ in range(4 * (len(net.chains) + len(net.tanks)) + 4):
            before = (len(self.q), len(self.level))
            for tid in net.topology.flow_order:
                if tid in net.tanks:
                    self._sweep_tank(tid)
            for c in net.chains:  # chains between non-tank ends (source to sink) are plain hydraulics
                if c.id not in self.q and self._hydraulic(c) and net.roles.get(c.start) != "tank" \
                        and net.roles.get(c.end) != "tank":
                    self.q[c.id] = net.solve_flow(c, self.level)
            self._sweep_junctions()
            if (len(self.q), len(self.level)) == before:
                break
        for c in net.chains:
            if c.id not in self.q and c.id not in self.util_loop:
                self.sol.flag("underdetermined", c.start,
                              f"the flow of {c.id} cannot be decided from the sidecar and the setpoints")
                self.q[c.id] = 0.0

    def _sweep_tank(self, tid: str) -> None:
        net = self.net
        ins, outs = net.chains_into(tid), net.chains_from(tid)
        unknown = [c for c in ins + outs if c.id not in self.q]
        if not unknown:
            return
        if tid in self.level:
            for c in unknown:
                if self._hydraulic(c) and self._other_end_known(c, tid):
                    self.q[c.id] = net.solve_flow(c, self.level)
            unknown = [c for c in unknown if c.id not in self.q]
            if len(unknown) == 1:
                c = unknown[0]
                q_in = sum(self.q[x.id] for x in ins if x.id in self.q)
                q_out = sum(self.q[x.id] for x in outs if x.id in self.q)
                self.q[c.id] = max(0.0, (q_out - q_in) if c in ins else (q_in - q_out))
                need = (q_out - q_in) if c in ins else (q_in - q_out)
                if need < -TOL_M3S:
                    self.sol.flag("tank_not_balanced", tid, f"{tid} at its level setpoint has {-need * 3600.0:.3g} "
                                  f"m3/h more flow {'out' if c in ins else 'in'} than it can pass the other way")
            return
        side = [c for c in unknown if c in ins] if all(c in ins for c in unknown) else \
            [c for c in unknown if c in outs] if all(c in outs for c in unknown) else []
        if not side or not all(self._hydraulic(c) and self._other_end_known(c, tid) for c in side):
            return
        known_in = sum(self.q[x.id] for x in ins if x.id in self.q)
        known_out = sum(self.q[x.id] for x in outs if x.id in self.q)
        self._solve_level(tid, side, ins, known_in, known_out)

    def _solve_level(self, tid: str, side: List[P.Chain], ins: List[P.Chain], known_in: float,
                     known_out: float) -> None:
        net, tank = self.net, self.net.tanks[tid]
        filling = side[0] in ins

        def imbalance(h: float) -> float:  # increases with the level in both cases
            lv = dict(self.level, **{tid: h})
            q_side = sum(net.solve_flow(c, lv) for c in side)
            return (known_in - (known_out + q_side)) * -1.0 if not filling else (known_in + q_side) * -1.0 + known_out

        h_top = tank.height_m * tank.overflow_frac
        lo, hi = 0.0, h_top
        f_lo, f_hi = imbalance(lo), imbalance(hi)
        if f_lo > TOL_M3S:  # more leaves than arrives even when empty
            level = 0.0
            self.sol.flag("tank_not_balanced", tid, f"{tid} runs dry: the outflow exceeds the inflow even when empty")
        elif f_hi < -TOL_M3S:  # not even the highest level lets enough out
            level = h_top
            self.sol.flag("tank_not_balanced", tid, f"{tid} overflows: no outflow matches the inflow below the "
                          "overflow level")
        else:
            for _ in range(80):
                mid = 0.5 * (lo + hi)
                if imbalance(mid) < 0.0:
                    lo = mid
                else:
                    hi = mid
            level = 0.5 * (lo + hi)
        self.level[tid] = level
        self.sol.decided["tanks"].append(tid)
        for c in side:
            self.q[c.id] = net.solve_flow(c, self.level)


    def _sweep_junctions(self) -> None:
        """A junction passes on what arrives: split by its rule, or all of it down its single outlet."""
        net = self.net
        for node in net.junctions:
            ins, outs = net.chains_into(node), net.chains_from(node)
            if not ins or any(c.id not in self.q for c in ins):
                continue
            total = sum(self.q[c.id] for c in ins)
            rule = self.rules.get(node)
            for c in outs:
                if c.id in self.q:
                    continue
                if rule is not None:
                    self.q[c.id] = total * rule[c.runs[0]]
                elif len(outs) == 1:
                    self.q[c.id] = total

    # ---- scalars (temperature and the like) and the utility flow that sets them
    def _scalar_names(self) -> List[str]:
        names = set()
        for b in self.net.params.boundaries.values():
            names |= set(b.get("scalars", {}))
        for n, f in self.net.params.nodes.items():
            if "scalar" in f and self.net.items.get(n, {}).get("kind") == "heat_exchanger":
                names.add(f["scalar"])
        return sorted(names)

    def _junction_value(self, node: str, name: str, seen: Tuple[str, ...]) -> Optional[float]:
        num = den = 0.0
        for c in self.net.chains_into(node):
            q = self.q.get(c.id, 0.0)
            v = None if c.id in seen else self._profile(c, name, seen)[-1]
            if q > 0.0 and v is not None:
                num, den = num + q * v, den + q
        return num / den if den > 0.0 else None

    def _profile(self, c: P.Chain, name: str, seen: Tuple[str, ...] = ()) -> List[Optional[float]]:
        """Scalar at the start of a chain and after each pass-through node (``None`` where unknown)."""
        net = self.net
        if c.start in net.tanks:
            v = self.scalars_at.get(c.start, {}).get(name)
        elif net.roles.get(c.start) == "junction":
            v = self._junction_value(c.start, name, seen + (c.id,))
        else:
            v = net.boundary(c.start)["scalars"].get(name)
        out: List[Optional[float]] = [v]
        for n in c.nodes:
            f = net.params.nodes.get(n, {})
            tgt = f.get("target")
            util_run = tgt.get("from_utility") if isinstance(tgt, dict) else None
            if net.items[n].get("kind") == "heat_exchanger" and f.get("scalar") == name and util_run not in c.runs:
                v = self._exchanger_out(n, f, name, v)
            out.append(v)
        return out

    def _exchanger_out(self, node: str, f: Dict[str, Any], name: str, t_in: Optional[float]) -> Optional[float]:
        net = self.net
        tgt = f["target"]
        if not isinstance(tgt, dict):
            return float(tgt)
        if t_in is None:
            return None
        uc = next((x for x in net.chains if tgt.get("from_utility") in x.runs), None)
        if uc is None:
            return t_in
        t_util = net.boundary(uc.start)["scalars"].get(name) if uc.start not in net.tanks \
            else self.scalars_at.get(uc.start, {}).get(name)
        if t_util is None:
            return t_in
        eff = float(f.get("effectiveness", 1.0))
        qd = f.get("utility_q_design_m3h")
        if uc.id not in self.q and uc.id in self.util_loop and self.util_loop[uc.id][1] == node:
            self._set_utility_flow(uc, node, t_in, t_util, eff, qd)
        if qd:
            eff *= min(1.0, self.q.get(uc.id, 0.0) / (float(qd) / 3600.0))
        return t_in + eff * (t_util - t_in)

    def _set_utility_flow(self, uc: P.Chain, node: str, t_in: float, t_util: float, eff: float,
                          qd: Optional[float]) -> None:
        """Utility flow that makes the exchanger outlet reach the loop setpoint."""
        lp = self.util_loop[uc.id][0]
        final = lp["final_elements"][0]
        sp = self.sp[lp["id"]]
        denom = eff * (t_util - t_in)
        if not qd:
            self.sol.flag("underdetermined", node, f"{node} has no utility_q_design_m3h: the utility flow for "
                          f"{lp['id']} cannot be worked out")
            self.q[uc.id] = 0.0
            return
        frac = (sp - t_in) / denom if denom != 0.0 else math.inf
        if frac < 0.0 or frac > 1.0:
            self.sol.flag("loop_no_authority", final, f"{lp['id']}: the setpoint {sp:g} cannot be reached at {node} "
                          f"(inlet {t_in:g}, utility {t_util:g}, effectiveness {eff:g})")
            frac = min(max(frac, 0.0), 1.0)
        self.q[uc.id] = frac * float(qd) / 3600.0

    def _scalars(self) -> None:
        net = self.net
        names = self._scalar_names()
        for tid in net.topology.flow_order:
            if tid not in net.tanks:
                continue
            for name in names:
                num = den = 0.0
                for c in net.chains_into(tid):
                    v = self._profile(c, name)[-1]
                    q = self.q.get(c.id, 0.0)
                    if q > 0.0 and v is not None:
                        num, den = num + q * v, den + q
                if den > 0.0:
                    self.scalars_at.setdefault(tid, {})[name] = num / den
        for c in net.chains:
            if c.id not in self.q:  # a utility chain no exchanger reached
                self.sol.flag("underdetermined", c.start, f"the flow of {c.id} cannot be decided from the sidecar "
                              "and the setpoints")
                self.q[c.id] = 0.0
        for c in net.chains:
            for name in names:
                prof = self._profile(c, name)
                for j, rid in enumerate(c.runs):
                    if j < len(prof) and prof[j] is not None:
                        self.sol.run_scalars.setdefault(rid, {})[name] = prof[j]

    # ---- final elements
    def _chain_of(self, node: str) -> Optional[P.Chain]:
        return next((c for c in self.net.chains if node in c.nodes), None)

    def _decidable(self, node: str) -> Optional[P.Chain]:
        """The chain of a loop's final element when the solver is to size it (a setpoint and a flow exist)."""
        lp, c = self.final_of.get(node), self._chain_of(node)
        if lp is None or c is None or self.sp.get(lp["id"]) is None:
            return None
        if c.id not in self.flow_loop and c.id not in self.balance_valve and c.id not in self.util_loop:
            return None
        return c if self.q.get(c.id, 0.0) > 1e-12 else None

    def _has_pump(self, c: P.Chain) -> bool:
        return any(isinstance(self.net.pumps.get(n), P.CentrifugalPump) and self.net.pumps[n].active
                   for n in c.nodes)

    def _required_head(self, c: P.Chain, q: float, skip: str, open_nodes: Tuple[str, ...] = ()) -> float:
        """Head (m) the chain needs at flow ``q`` from its pump(s): lift, lines, valves; ``skip`` is left out and the
        valves in ``open_nodes`` count as fully open."""
        net = self.net
        hs, he = net.heads(c, self.level)
        h = he - hs + net.static_total(c) + net.k_total(c) * q * q
        for n in c.nodes:
            if n == skip:
                continue
            if n in net.valves:
                h += net.valves[n].head_loss(q, 1.0 if n in open_nodes else None)
            elif isinstance(net.pumps.get(n), P.CentrifugalPump):
                h -= net.pumps[n].head(q)
        return h

    def _decide_pump_speeds(self) -> None:
        """A pump that is the final element of a flow loop runs at the speed that gives the setpoint flow."""
        net = self.net
        for pid in sorted(net.pumps):
            p, c = net.pumps[pid], self._chain_of(pid)
            lp = self.final_of.get(pid)
            if lp is None or c is None or not isinstance(p, P.CentrifugalPump) or c.id not in self.flow_loop \
                    or self.sp.get(lp["id"]) is None or self.q.get(c.id, 0.0) <= 1e-12:
                continue
            q = self.q[c.id]
            need = self._required_head(c, q, pid) + p.k_s2_m5 * q * q
            s = math.sqrt(max(need, 0.0) / p.h0_m) if p.h0_m > 0 else math.inf
            if s > 1.0 + 1e-9:
                self.sol.flag("pump_cannot_deliver", pid, f"{pid} needs {need:.3g} m of shut-off head at "
                              f"{q * 3600.0:.3g} m3/h, above its {p.h0_m:g} m at full speed")
            elif s < AUTHORITY_LO:
                self.sol.flag("loop_no_authority", pid, f"{lp['id']}: {pid} would run at {s * 100.0:.1f} % speed")
            p.speed_frac = min(s, 1.0)
            self.sol.decided["pumps"].append(pid)

    def _size_valves(self) -> None:
        net = self.net
        for vid in sorted(net.valves):
            v = net.valves[vid]
            entry: Dict[str, Any] = {"opening_frac": v.opening, "decided": False}
            c = self._decidable(vid)
            if c is not None:
                q = self.q[c.id]
                hs, he = net.heads(c, self.level)
                h_av = net.residual(c, q, hs, he, skip=vid)
                lp = self.final_of[vid]["id"]
                if h_av <= 1e-9:
                    x = 1.0
                    if not self._has_pump(c):
                        self.sol.flag("infeasible", vid, f"{lp}: no flow of {q * 3600.0:.3g} m3/h satisfies "
                                      f"{c.start} to {c.end}: {-h_av:.3g} m of head is missing before {vid}")
                else:
                    frac = (q * 3600.0 / v.kv_m3h_bar) * math.sqrt(P.VALVE_HEAD_FACTOR / h_av)
                    if frac > 1.0 + 1e-9:
                        x = 1.0
                        self.sol.flag("loop_no_authority", vid, f"{lp}: {vid} cannot pass {q * 3600.0:.3g} m3/h "
                                      f"with {h_av:.3g} m of head (needs {frac * 100.0:.0f} % of its capacity)")
                    else:
                        x = v.inverse(frac)
                        if x < AUTHORITY_LO or frac < AUTHORITY_LO:
                            self.sol.flag("loop_no_authority", vid, f"{lp}: {vid} would sit {x * 100.0:.1f} % open "
                                          f"using {frac * 100.0:.1f} % of its capacity")
                        elif x > AUTHORITY_HI:
                            self.sol.flag("loop_no_authority", vid, f"{lp}: {vid} would sit {x * 100.0:.1f} % open")
                v.opening = v.command = x
                entry = {"opening_frac": x, "decided": True}
                self.sol.decided["valves"].append(vid)
            entry["q_m3h"] = (self.q[self._chain_of(vid).id] * 3600.0) if self._chain_of(vid) else 0.0
            self.sol.valves[vid] = entry

    def _pump_duty(self) -> None:
        net = self.net
        opened = tuple(self.sol.decided["valves"])
        for pid in sorted(net.pumps):
            p, c = net.pumps[pid], self._chain_of(pid)
            q = self.q.get(c.id, 0.0) if c is not None else 0.0
            if c is None or q <= 1e-12 or not p.active:
                self.sol.pumps[pid] = {"q_m3h": 0.0, "head_m": 0.0, "margin_m": 0.0, "speed_frac": p.speed_frac}
                continue
            if isinstance(p, P.PDPump):
                head = self._required_head(c, q, pid)
                self.sol.pumps[pid] = {"q_m3h": q * 3600.0, "head_m": head, "margin_m": 0.0,
                                       "speed_frac": p.speed_frac}
                continue
            if pid in self.sol.decided["pumps"]:  # speed decided: the margin is what full speed has in hand
                need = self._required_head(c, q, pid)
                margin = p.head(q, 1.0) - need
            else:
                need = self._required_head(c, q, pid, opened)  # control valves fully open: the least it must give
                margin = p.head(q) - need
            if margin < -1e-6 and pid not in self.sol.decided["pumps"]:
                self.sol.flag("pump_cannot_deliver", pid, f"{pid} gives {p.head(q):.3g} m at {q * 3600.0:.3g} m3/h "
                              f"but the chain needs {need:.3g} m")
            self.sol.pumps[pid] = {"q_m3h": q * 3600.0, "head_m": p.head(q), "margin_m": margin,
                                   "speed_frac": p.speed_frac}

    def _tanks(self) -> None:
        net = self.net
        self.sol.decided["tanks"] = sorted(self.level)
        flagged = {f["node"] for f in self.sol.flags if f["flag"] == "tank_not_balanced"}
        for tid in sorted(net.tanks):
            t = net.tanks[tid]
            level = self.level.get(tid, t.level_m)
            q_in = sum(self.q.get(c.id, 0.0) for c in net.chains_into(tid))
            q_out = sum(self.q.get(c.id, 0.0) for c in net.chains_from(tid))
            self.sol.tanks[tid] = {"level_m": level, "level_frac": level / t.height_m, "height_m": t.height_m,
                                   "inflow_m3h": q_in * 3600.0, "outflow_m3h": q_out * 3600.0,
                                   "scalars": dict(sorted(self.scalars_at.get(tid, {}).items()))}
            near = {r["to"] for r in net.topology.runs if r["from"] == tid} | \
                {r["from"] for r in net.topology.runs if r["to"] == tid}
            if tid not in flagged and abs(q_in - q_out) > TOL_M3S \
                    and not any(n == tid or n in near for n, _m in net.unresolved_nodes):
                self.sol.flag("tank_not_balanced", tid, f"{tid} receives {q_in * 3600.0:.3g} m3/h and passes "
                              f"{q_out * 3600.0:.3g} m3/h")

    def _lines(self) -> None:
        net = self.net
        lo, hi = (float(x) for x in (self.design.get("velocity_band_m_s") or DEFAULT_VELOCITY_BAND))
        by_run = {r: c for c in net.chains for r in c.runs}
        for rid in sorted(net.runs):
            q = self.q.get(by_run[rid].id, 0.0) if rid in by_run else 0.0
            self.sol.run_flows_m3h[rid] = q * 3600.0
            if net.runs[rid].get("off_page"):
                continue
            v = P.velocity_m_s(q, net.runs[rid].get("size_in"))
            if v is None:
                continue
            self.sol.velocities_m_s[rid] = v
            if v > 1e-9 and not lo <= v <= hi:
                self.sol.flag("velocity_out_of_range", rid, f"{rid} runs at {v:.3g} m/s, outside {lo:g} to {hi:g} m/s")
        self.sol.chain_flows_m3h = {c.id: self.q.get(c.id, 0.0) * 3600.0 for c in net.chains}

    def run(self) -> Solution:
        """Solve: flows, scalars and utility flow, pump speeds, valve openings, pump duty, tanks, lines, open ends."""
        self.sweep()
        self._scalars()
        self._decide_pump_speeds()
        self._size_valves()
        self._pump_duty()
        self._tanks()
        self._lines()
        for node, message in self.net.unresolved_nodes:
            self.sol.flag("underdetermined", node, message)
        return self.sol


def solve(topology: Any, params: P.Params, design: Optional[Dict[str, Any]] = None) -> Solution:
    """Steady-state operating point of ``topology`` with ``params``.

    ``design`` (all optional): ``setpoints`` ``{loop_id: value}`` over the sidecar's, ``splits``
    ``{node: {run_id: fraction}}`` (fractions add to one), ``sources`` ``{boundary_id: q_m3h}``, and
    ``velocity_band_m_s`` ``[lo, hi]``. Never raises for a bad network: the problem comes back as a flag.
    """
    return _Solver(topology, params, dict(design or {})).run()


def write_params(solution: Solution, params: P.Params) -> P.Params:
    """A copy of ``params`` with the solved operating point filled in: ``opening0_frac`` of the valves, ``level0_frac``
    of the tanks and ``speed0_frac`` of the pumps the solver decided. Nothing else changes."""
    out = params.copy()
    for vid in solution.decided.get("valves", []):
        out.nodes.setdefault(vid, {})["opening0_frac"] = solution.valves[vid]["opening_frac"]
    for tid in solution.decided.get("tanks", []):
        out.nodes.setdefault(tid, {})["level0_frac"] = solution.tanks[tid]["level_frac"]
    for pid in solution.decided.get("pumps", []):
        out.nodes.setdefault(pid, {})["speed0_frac"] = solution.pumps[pid]["speed_frac"]
    return out
