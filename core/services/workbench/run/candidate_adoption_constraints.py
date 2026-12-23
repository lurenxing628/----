"""Formal adoption's constraint proof over its kernel frame (``AdoptionVerdicts``): resources, occupied intervals,
calendar duration and readiness, in the candidate or piece wording."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence

from core.models.schedule_arrangement import ValidatedSchedulePayload, ValidatedScheduleRow
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.workbench.facts.piece_scope import block

from .adoption_evaluate import AdoptionVerdicts

if TYPE_CHECKING:
    from .input import PreparedBusinessInput


#: 分件采用排出的工序不是共同工序与每个分件各一次（不含已结案、跳过的）时的拒绝说法。
PIECE_SCOPE_INCOMPLETE = "排产结果没有把共同工序和每个分件各排一次，本次没有采用。请回「执行排产」重新排一次。"
CANDIDATE_CONSTRAINT_UNPROVEN = "这个候选方案没有通过完整复核，不能采用，正式计划没有改动。请重新排产后再试。"


def require_adoption_schedule_scope(prepared: PreparedBusinessInput, payload: ValidatedSchedulePayload) -> None:
    """A formal adoption arranges exactly the operations ``prepared`` allows, checked once per adoption: a piece scope
    refuses by its own code before its constraint issues (``piece_adoption.validate_piece_adoption``), any other scope
    after them and after its saved record is matched; publication keeps a lawful partial result."""
    if payload.scheduled_op_ids != prepared.allowed_op_ids:
        if prepared.piece_scope is not None:
            block("piece_scope_incomplete", PIECE_SCOPE_INCOMPLETE)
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

_PIECE_ISSUES = {
    "protected_resource_invalid": {
        "code": "piece_resource_invalid",
        "message": "原工序资料或分配的设备、人员、工种资格有问题，本次没有采用。请到基础资料核对后重新排产。",
    },
    "resource_invalid": {
        "code": "piece_resource_invalid",
        "message": "原工序资料或分配的设备、人员、工种资格有问题，本次没有采用。请到基础资料核对后重新排产。",
    },
    "before_material": {
        "code": "piece_before_material",
        "message": "有工序早于本序物料到齐日期，本次没有采用。请重新排产。",
    },
    "before_ready_date": {
        "code": "piece_before_ready_date",
        "message": "有工序排在齐套日期之前，本次没有采用。请回「执行排产」重新排一次。",
    },
    "before_execution_release": {
        "code": "piece_before_execution_release",
        "message": "有工序排在暂停后的最早可重排时间之前，本次没有采用。请回「执行排产」重新排一次。",
    },
    "calendar_duration_conflict": {
        "code": "piece_calendar_duration_conflict",
        "message": "工序时长和数量、工时定额、工作日历算出来的对不上，本次没有采用。请回「执行排产」重新排一次。",
    },
    "calendar_unproven": {
        "code": "piece_constraint_unproven",
        "message": "按现在的工作日历算不出这道工序的完工时间，本次没有采用。请核对工作日历、个人日历或班次后重新排产。",
    },
    "execution_resource_interval_unknown": {
        "code": "execution_resource_interval_unknown",
        "message": "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。",
    },
    "external_resource_conflict": {
        "code": "piece_external_duration_conflict",
        "message": "外协工序的周期或设备人员安排和原资料不一致，本次没有采用。请回「执行排产」重新排一次。",
    },
    "external_duration_conflict": {
        "code": "piece_external_duration_conflict",
        "message": "外协工序的周期或设备人员安排和原资料不一致，本次没有采用。请回「执行排产」重新排一次。",
    },
}


def adoption_issue(prepared: PreparedBusinessInput, verdicts: AdoptionVerdicts) -> Optional[Dict[str, Any]]:
    """A formal adoption's first constraint issue over its validated payload (``verdicts.payload``): an occupancy
    overlap, else its first row problem, in the piece or candidate wording."""
    if verdicts.resource_overlap:
        return {"code": "candidate_resource_overlap", "message": "候选内设备或人员安排重叠，不能正式采用。"}
    problem = verdicts.first_problem()
    if problem is None:
        return None
    return (_PIECE_ISSUES if prepared.piece_scope is not None else _CANDIDATE_ISSUES)[problem]


def validate_adoption_constraints(
    prepared: PreparedBusinessInput,
    payload: Sequence[ValidatedScheduleRow],
) -> ValidatedSchedulePayload:
    """A formal candidate adoption's constraint proof: one kernel frame, then payload admission, occupancy and rows."""
    verdicts = AdoptionVerdicts(prepared, payload)
    issue = adoption_issue(prepared, verdicts)
    if issue is not None:
        raise CandidateAdoptionBlocked(issue["code"], issue["message"])
    return verdicts.payload
