"""Task feasibility facts (``BIT_ROW_CONSTRAINTS``) do not redefine a resource's own calendar capacity.

``RowConstraints`` is a frame's only contributor of the row-constraint bit: the caller registers each internal,
non-seed plan row of the checked window with the arrangement it put in the frame, ``submit`` encodes the side tables
the kernel checks them against (work types, machine capabilities, authorizations, declared skills) from the same raw
calendar facts the calendar context was encoded from, and ``issues`` reads the per-code operation counts. The kernel
checks calendars, resource states, downtime, work types and qualifications; with the calendar facts unread every row
counts only as ``assignment_calendar_unavailable``.
"""

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from core.infrastructure.wire_codec import (
    BIT_ROW_CONSTRAINTS,
    RC_ISSUE_CALENDAR_UNAVAILABLE,
    RC_ISSUE_MACHINE_DOWNTIME,
    RC_ISSUE_NOT_AUTHORIZED,
    RC_ISSUE_NOT_QUALIFIED,
    RC_ISSUE_OUTSIDE_CALENDAR,
    RC_ISSUE_RESOURCE_INACTIVE,
    RC_ISSUE_RESOURCE_MISSING,
    RC_ISSUE_WORK_TYPE_MISMATCH,
    RC_ISSUE_WORK_TYPE_UNKNOWN,
    ProjectResponse,
    RcAuthorizationInputRow,
    RcMachineInputRow,
    RcMachineTypeInputRow,
    RcOperatorInputRow,
    RcRowInputRow,
    RcSkillInputRow,
    RcWorkTypeInputRow,
)
from core.models.duration import DAY_US
from core.models.enums import RetentionReason
from core.models.resource_capabilities import machine_type_index, skills_are_declared, supports_source
from core.models.workbench_capacity_issues import issue
from core.services.workbench.facts.project_frame import ProjectFrame
from core.shared.local_datetime import LocalWindow

# 行约束问题的线上码与公开问题码一一对应。
_ISSUES = {
    RC_ISSUE_CALENDAR_UNAVAILABLE: "assignment_calendar_unavailable",
    RC_ISSUE_MACHINE_DOWNTIME: "assignment_machine_downtime",
    RC_ISSUE_NOT_AUTHORIZED: "assignment_not_authorized",
    RC_ISSUE_NOT_QUALIFIED: "assignment_not_qualified",
    RC_ISSUE_OUTSIDE_CALENDAR: "assignment_outside_calendar",
    RC_ISSUE_RESOURCE_INACTIVE: "assignment_resource_inactive",
    RC_ISSUE_RESOURCE_MISSING: "assignment_resource_missing",
    RC_ISSUE_WORK_TYPE_MISMATCH: "assignment_work_type_mismatch",
    RC_ISSUE_WORK_TYPE_UNKNOWN: "assignment_work_type_unknown",
}


def recorded_op_type_refs(rows):
    """The work-type refs ``rows`` recorded (an operation without a work type records none), the work types task
    feasibility checks them against; the calendar facts read them as a key set."""
    return {row["op_type_ref"] for row in rows if row["op_type_ref"] is not None}


class RowConstraints:
    """``sources`` are the window's raw calendar fact rows the frame's calendar context was encoded from, None when
    not read."""

    def __init__(self, frame: ProjectFrame, sources: Optional[Mapping[str, Any]], window: LocalWindow):
        self.frame, self.sources = frame, sources
        start_us, end_excl_us = window.bounds_us
        self.window = frame.window(start_us, end_excl_us)
        # 完整计划止于点事件时末端那一刻也在窗内：它所在的自然日（及前一策略日）须进日历视界。
        self.end_includes_point = window.end_inclusive
        if self.end_includes_point:
            frame.policy_days(end_excl_us // DAY_US - 1, end_excl_us // DAY_US)
        self._op_types = (
            {} if sources is None else {row["op_type_ref"]: row["op_type_id"] for row in sources["operation_types"]}
        )
        self._work_types: Dict[str, int] = {}
        self._rows: List[RcRowInputRow] = []

    def row(self, row: Mapping[str, Any], arrangement: int) -> None:
        """One checked plan row (internal, not an execution seed) whose arrangement the frame already holds."""
        code = self._op_types.get(row["op_type_ref"])
        work_type = 0 if code is None else self._work_types.setdefault(code, len(self._work_types))
        self._rows.append(
            RcRowInputRow(
                arrangement,
                row["batch_priority"] != "normal",
                row["retention_reason"] == RetentionReason.WIP_CONTINUATION.value,
                code is not None,
                work_type,
            )
        )

    def submit(self) -> None:
        self.frame.add(
            BIT_ROW_CONSTRAINTS,
            rc_window_idx=self.window,
            rc_end_includes_point=self.end_includes_point,
            rc_rows=self._rows,
            **self._side_tables(),
        )

    def _side_tables(self) -> Dict[str, Any]:
        if self.sources is None:
            return {}
        facts, frame = self.sources, self.frame
        work_types = {row["op_type_id"]: row for row in facts["work_types"]}
        codes = sorted(self._work_types, key=self._work_types.__getitem__)
        capabilities = machine_type_index(facts["machines"], facts["machine_capabilities"])
        skill_rows: Dict[str, List[str]] = {}
        for row in facts["skills"]:
            skill_rows.setdefault(row["operator_id"], []).append(row["op_type_id"])
        declared = {
            row["operator_id"]: skills_are_declared(row["skills_declared"], row["operator_id"] in skill_rows)
            for row in facts["skill_profiles"]
        }

        def pairs(
            items: List[Tuple[str, str]], left: Mapping[str, int], right: Mapping[str, int]
        ) -> List[Tuple[int, int]]:
            return sorted({(left[a], right[b]) for a, b in items if a in left and b in right})

        return {
            "rc_work_types": [
                RcWorkTypeInputRow(supports_source(work_types[code]["category"], "internal")) for code in codes
            ],
            "rc_machines": [RcMachineInputRow(bool(capabilities.get(key))) for key in frame.machine_keys],
            "rc_machine_types": [
                RcMachineTypeInputRow(*pair)
                for pair in pairs(
                    [(machine, code) for machine, types in capabilities.items() for code in types],
                    frame.machines,
                    self._work_types,
                )
            ],
            "rc_authorizations": [
                RcAuthorizationInputRow(*pair)
                for pair in pairs(
                    [(row["operator_id"], row["machine_id"]) for row in facts["authorizations"]],
                    frame.operators,
                    frame.machines,
                )
            ],
            "rc_operators": [RcOperatorInputRow(declared.get(key, False)) for key in frame.operator_keys],
            "rc_skills": [
                RcSkillInputRow(*pair)
                for pair in pairs(
                    [(operator, code) for operator, codes_ in skill_rows.items() for code in codes_],
                    frame.operators,
                    self._work_types,
                )
            ],
        }

    @staticmethod
    def unread_issues(operation_refs: Iterable[str]) -> List[Dict[str, Any]]:
        """The issues of checked rows of ``operation_refs`` whose calendar facts were not read, without a frame: each
        operation counts only as ``assignment_calendar_unavailable``, as a frame without the facts counts it."""
        count = len(set(operation_refs))
        return [issue(_ISSUES[RC_ISSUE_CALENDAR_UNAVAILABLE], operation_count=count)] if count else []

    @staticmethod
    def issues(response: ProjectResponse) -> List[Dict[str, Any]]:
        """The checked rows' issues, one per code with its operation count, in code order."""
        return [issue(_ISSUES[row.code], operation_count=row.operation_count) for row in response.rc_issue_counts]
