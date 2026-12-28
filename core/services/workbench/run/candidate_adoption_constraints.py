"""Formal adoption's constraint proof over its kernel frame (``AdoptionVerdicts``): resources, occupied intervals,
calendar duration and readiness."""

from __future__ import annotations

from typing import TYPE_CHECKING, Sequence

from core.models.schedule_arrangement import ValidatedSchedulePayload, ValidatedScheduleRow
from core.models.workbench_run_adoption import CandidateAdoptionBlocked

from .adoption_evaluate import AdoptionVerdicts

if TYPE_CHECKING:
    from .input import PreparedBusinessInput


CANDIDATE_CONSTRAINT_UNPROVEN = "这个候选方案没有通过完整复核，不能采用，正式计划没有改动。请重新排产后再试。"


def require_adoption_schedule_scope(prepared: PreparedBusinessInput, payload: ValidatedSchedulePayload) -> None:
    """A formal adoption arranges exactly the operations ``prepared`` allows, checked once per adoption after its
    constraint issues and after its saved record is matched; publication keeps a lawful partial result."""
    if payload.scheduled_op_ids != prepared.allowed_op_ids:
        raise CandidateAdoptionBlocked(
            "candidate_scope_incomplete", "这个候选方案没有排全选中的工序，不能采用。请重新排产后再试。"
        )


_CANDIDATE_ISSUES = {
    "protected_resource_invalid": {
        "code": "candidate_resource_invalid",
        "message": "实际安排的原资源身份或自制外协归属不完整，不能正式采用。",
    },
    "resource_invalid": {
        "code": "candidate_resource_invalid",
        "message": "候选实际使用的设备、人员资质、工种或供应商不合法。",
    },
    "before_material": {
        "code": "candidate_before_material",
        "message": "候选安排早于本工序物料到齐日期。",
    },
    "before_ready_date": {
        "code": "candidate_before_ready_date",
        "message": "候选安排早于实际可开工日期。",
    },
    "before_execution_release": {
        "code": "candidate_before_execution_release",
        "message": "候选安排早于暂停后的最早可重排时间。",
    },
    "calendar_duration_conflict": {
        "code": "candidate_calendar_duration_conflict",
        "message": "候选开完工时间与真实班次、效率、停机或工时不一致。",
    },
    "calendar_unproven": {
        "code": "candidate_constraint_unproven",
        "message": CANDIDATE_CONSTRAINT_UNPROVEN,
    },
    "execution_resource_interval_unknown": {
        "code": "execution_resource_interval_unknown",
        "message": "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。",
    },
    "external_resource_conflict": {
        "code": "candidate_external_resource_conflict",
        "message": "外协候选带有未支持的内部资源占用。",
    },
    "external_duration_conflict": {
        "code": "candidate_external_duration_conflict",
        "message": "外协候选与真实外协周期不一致。",
    },
}


def validate_adoption_constraints(
    prepared: PreparedBusinessInput,
    payload: Sequence[ValidatedScheduleRow],
) -> ValidatedSchedulePayload:
    """A formal candidate adoption's constraint proof: one kernel frame, then payload admission, occupancy and rows."""
    verdicts = AdoptionVerdicts(prepared, payload)
    if verdicts.resource_overlap:
        raise CandidateAdoptionBlocked("candidate_resource_overlap", "候选内设备或人员安排重叠，不能正式采用。")
    problem = verdicts.first_problem()
    if problem is not None:
        issue = _CANDIDATE_ISSUES[problem]
        raise CandidateAdoptionBlocked(issue["code"], issue["message"])
    return verdicts.payload
