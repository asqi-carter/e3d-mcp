"""PRD 0017: ``list_bindings`` read-back matches a visual that sits inside a group (``<group>.<visual>.<prop>``).

The bind tests reuse the stateful fake from test_tags.py (built on FakeUpstream from fake_upstream.py) and configure
it here to answer ``list_bindings`` with the grouped text row the live tag server returns.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_tags import FakeTags, audit, clock, refusal, run  # noqa: E402,F401  (fixtures are used by name)

GROUPED_ROW = "Server: E3DNight, Tag: LT_Run, Expression: SL1.SL1__Green.Lit"


def _matches(row: Any, visual: str, prop: str) -> bool:
    from service import tags
    return tags._binding_matches(row, visual, prop)


class GroupedFake(FakeTags):
    """FakeTags whose ``list_bindings`` returns text rows; ``bind_properties`` adds ``row_after_bind`` once called."""

    def __init__(self, row: str, already_bound: bool) -> None:
        super().__init__()
        self.row = row
        self.rows: List[Any] = [row] if already_bound else []
        self.fake_bound: List[Dict[str, Any]] = []

    def _list_bindings(self, a: Dict[str, Any]) -> Dict[str, Any]:
        return self._result(self.rows)

    def _bind(self, a: Dict[str, Any]) -> Dict[str, Any]:
        out = super()._bind(a)
        self.rows.append(self.row)
        return out


def _fake(already_bound: bool) -> GroupedFake:
    fk = GroupedFake(GROUPED_ROW, already_bound)
    fk.custom_props.add(("SL1__Green", "Lit"))
    return fk


def test_grouped_text_row_matches_visual_and_property():
    assert _matches(GROUPED_ROW, "SL1__Green", "Lit")


def test_grouped_text_row_deeper_path_matches():
    assert _matches("Server: E3DNight, Tag: LT_Run, Expression: Area.SL1.SL1__Green.Lit", "SL1__Green", "Lit")


def test_grouped_row_other_property_does_not_match():
    assert not _matches(GROUPED_ROW, "SL1__Green", "Visible")


def test_grouped_row_other_visual_with_same_suffix_does_not_match():
    assert not _matches(GROUPED_ROW, "Green", "Lit")


def test_prefix_visual_still_does_not_match():
    assert not _matches("Line3.PE1.IsMotorOn -> X", "Line3", "IsMotorOn")


def test_grouped_object_row_expression_key_matches():
    assert _matches({"Expression": "Area.SL1.SL1__Green.Lit", "Tag": "LT_Run"}, "SL1__Green", "Lit")
    assert not _matches({"Expression": "Area.SL1.SL1__Green.Lit", "Tag": "LT_Run"}, "Green", "Lit")


def test_earlier_matches_still_match():
    assert _matches("Line3.IsMotorOn -> Tag2:Line_Motor_Run", "Line3", "IsMotorOn")
    assert _matches("Visual: Line3, Property: IsMotorOn, Tag: X", "Line3", "IsMotorOn")
    assert _matches({"VisualName": "Line3.PE1", "PropertyName": "IsMotorOn"}, "PE1", "IsMotorOn")
    assert _matches({"VisualName": "Line3", "PropertyName": "IsMotorOn"}, "Line3", "IsMotorOn")


def test_bind_custom_property_on_grouped_visual_reads_back_bound(audit):
    fk = _fake(already_bound=False)
    out = run(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="SL1__Green", property="Lit")
    assert out["bound"] is True and out["status"] == "ok" and out["verified"] is True
    assert out["access"] == "ReadFromPLC"


def test_bind_grouped_visual_twice_is_duplicate_binding(audit):
    fk = _fake(already_bound=True)
    err = refusal(fk, audit, "bind", server="Tag2", tag="Line_Motor_Run", visual="SL1__Green", property="Lit")
    assert err.code == "duplicate_binding"
    assert "bind_properties" not in fk.calls
