"""Apply an explicit shift to a valid global day policy, after personal overrides.

The anchor is a cycle phase reference, not the first employment date. A shift
can move the clock window but cannot reopen a global non-working day, add hours
beyond that day's capacity, change efficiency, or relax either priority flag.
"""

from collections import defaultdict
from dataclasses import replace
from datetime import date
from typing import Any, Dict, NamedTuple, Optional, Tuple

from core.errors import ValidationError
from core.shared.stored_dates import stored_day

_EMPTY_SHIFT_PROFILE = {
    "profile_id": None,
    "anchor_date": None,
    "cycle_days": None,
    "status": None,
}


class ShiftFacts(NamedTuple):
    """Shift rows read together by one snapshot, already indexed for lookup."""

    profiles: Dict[Any, Dict[str, Any]]  # operator_id -> profile row with its pattern-day range
    patterns: Dict[Tuple[Any, Any], Any]  # (profile_id, day_offset) -> pattern row


def _pattern_index(rows):
    """Pattern days by (profile, offset) plus each profile's recorded offsets."""
    patterns, offsets = {}, defaultdict(list)
    for row in rows:
        patterns[row["profile_id"], row["day_offset"]] = row
        offsets[row["profile_id"]].append(row["day_offset"])
    return patterns, offsets


def _with_pattern_range(profile, offsets) -> Dict[str, Any]:
    days = offsets.get(profile["profile_id"], ())
    return dict(
        profile,
        day_count=len(days),
        first_day=min(days) if days else None,
        last_day=max(days) if days else None,
    )


def index_shift_facts(operator_profiles, shift_profiles, shift_patterns) -> ShiftFacts:
    """Index one snapshot's operator profile rows, shift profile rows and pattern-day rows."""
    patterns, offsets = _pattern_index(shift_patterns or ())
    by_profile_id = {row["profile_id"]: row for row in (shift_profiles or ())}
    profiles: Dict[Any, Dict[str, Any]] = {}
    for row in operator_profiles or ():
        operator_id = row["operator_id"]
        shift_profile_id = row["shift_profile_id"]
        if shift_profile_id is None:
            continue
        if shift_profile_id in by_profile_id:
            target = by_profile_id[shift_profile_id]
        else:
            target = _EMPTY_SHIFT_PROFILE
        merged = {**target, "operator_id": operator_id, "shift_profile_id": shift_profile_id}
        profiles[operator_id] = _with_pattern_range(merged, offsets)
    return ShiftFacts(profiles, patterns)


class OperatorShiftCalendar:
    def __init__(self, *, operator_profiles, shift_profiles, shift_patterns):
        self.facts = index_shift_facts(operator_profiles, shift_profiles, shift_patterns)
        self._profiles = {}
        self._patterns = {}

    def discard_operator(self, operator_id):
        self._profiles.pop(operator_id, None)

    def _profile(self, operator_id):
        if operator_id not in self._profiles:
            self._profiles[operator_id] = self._resolve_profile(operator_id)
        return self._profiles[operator_id]

    def _resolve_profile(self, operator_id):
        profile = self.facts.profiles.get(operator_id)
        if profile is None:
            return None
        error = self._profile_error(profile)
        if error is not None:
            return None, None, error
        anchor = stored_day(profile["anchor_date"])
        if anchor is None:
            return None, None, "人员班次的轮换基准日期无效，不能推测排班。"
        return profile, anchor, None

    def _apply_resolved(self, policy, profile, anchor, *, prepare_periods):
        current = date.fromisoformat(policy.date_str)
        offset = (current - anchor).days % profile["cycle_days"]
        key = profile["profile_id"], offset
        if key not in self._patterns:
            self._patterns[key] = self._pattern(profile["profile_id"], offset, prepare_periods)
        minutes, periods_json, offsets = self._patterns[key]
        return replace(policy, work_minutes=min(policy.work_minutes, minutes), periods_json=periods_json, _period_offsets=offsets)

    def apply_policy(self, policy, operator_id, *, prepare_periods):
        prepared = self._profile(operator_id)
        if prepared is None:
            return policy
        profile, anchor, error = prepared
        if error is not None:
            raise ValidationError(error, field="shift_profile")
        return self._apply_resolved(policy, profile, anchor, prepare_periods=prepare_periods)

    def apply_policy_for_scheduling(self, policy, operator_id, *, prepare_periods):
        """排产班段投影口径：轮班档停用或配置不全时仅对该人员该日返回 ``None``（无班段），不吞 ``periods_json`` 损坏。"""
        prepared = self._profile(operator_id)
        if prepared is None:
            return policy
        profile, anchor, error = prepared
        if error is not None:
            return None
        return self._apply_resolved(policy, profile, anchor, prepare_periods=prepare_periods)

    def _pattern(self, profile_id, offset, prepare_periods):
        # _profile_error 核过第 0 至周期末一天各有一条；(profile_id, day_offset) 是主键（库里与归档准入都不重复）。
        day = self.facts.patterns[profile_id, offset]
        periods_json = day["periods_json"]
        offsets, full_minutes = prepare_periods(periods_json)
        return (0 if day["is_rest"] else full_minutes), periods_json, offsets

    @staticmethod
    def _profile_error(profile) -> Optional[str]:
        if profile["profile_id"] is None or profile["status"] != "active":
            return "人员关联的班次不存在或已停用，请先维护班次。"
        # 周期、日期序号和休息标记的值域由建表 CHECK 与归档准入保证；这里只核对各天是否齐全。
        days = profile["cycle_days"]
        if profile["day_count"] != days or profile["first_day"] != 0 or profile["last_day"] != days - 1:
            return "人员班次的轮换日期不完整，不能推测缺失安排。"
        return None
