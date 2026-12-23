"""Explain exclusions over the same route relations used by candidate input."""

from typing import Any, Collection, Dict, Set

from core.models.enums import DEFERRED_OPERATION_REASON_VALUES, DeferredOperationReason
from core.models.workbench_preflight import issue

#: 处置行里表示等料的原因码，就是版本待料工序记录的延后原因（``DeferredOperationReason``）。
_MATERIAL_CODES = frozenset(DEFERRED_OPERATION_REASON_VALUES)
_RESOURCE_GAP_CODES = frozenset(
    {
        "machine_missing",
        "operator_missing",
        "operator_skill_missing",
        "machine_authorization_missing",
    }
)


def material_deferred_reasons(rows, settings) -> Dict[int, str]:
    """Only explicit material waits may remain pending in a stage plan: each such disposition row's op id with its
    deferral reason, material not ready outranking arrival after the run window. ``settings`` are admitted run
    settings or the material policy an official plan recorded from them, so a stage plan always runs the readiness
    check (``admit_preflight_input`` rejects stage without it).

    Resource gaps under ``exclude``, closed operations, invalid material facts and arbitrary omissions never acquire
    the same adoption permission; under ``auto_assign``, preset resource gaps are auto-assigned rather than skipped
    and do not pollute stage material deferral.
    """
    if settings["material_strategy"] != "stage":
        return {}
    allowed_codes = _MATERIAL_CODES | {"predecessor_excluded"}
    if settings.get("missing_resource_policy") == "auto_assign":
        allowed_codes = allowed_codes | _RESOURCE_GAP_CODES
    result = {}
    for row in rows:
        if row["status"] != "skipped":
            continue
        codes = {item["code"] for item in row["issues"]}
        if codes & _MATERIAL_CODES and codes <= allowed_codes:
            result[row["op_id"]] = (
                DeferredOperationReason.MATERIAL_NOT_READY.value
                if DeferredOperationReason.MATERIAL_NOT_READY.value in codes
                else DeferredOperationReason.MATERIAL_AFTER_WINDOW.value
            )
    return result


def material_deferred_ids(rows, settings) -> Set[int]:
    """The op ids ``material_deferred_reasons`` keeps pending."""
    return set(material_deferred_reasons(rows, settings))


def unadoptable_skipped_batches(rows, deferred: Collection[int]) -> Dict[str, str]:
    """Batch id → batch ref of each batch with a skipped disposition row whose op id is not in ``deferred`` (the op
    ids ``material_deferred_reasons`` keeps pending): a skipped operation that is no stage material wait, a material
    wait under the strict strategy included, leaves the result viewable only. The preflight warns about these batches
    (``preflight_result.adoption_warnings``) and candidate adoption refuses them by name
    (``candidate_archive.require_candidate_scope``)."""
    result: Dict[str, str] = {}
    for row in rows:
        if row["status"] == "skipped" and row["op_id"] not in deferred:
            result.setdefault(row["batch_id"], row["batch_ref"])
    return result


def is_mandatory_protected(row) -> bool:
    if row["status"] != "protected":
        return False
    if row.get("external_execution_cycle") or row.get("execution_disposition") == "continuation":
        return True
    return row["execution"]["execution_state"] == "complete" and row["execution"]["data_quality"] != "invalid"


def predecessor_satisfied(row):
    return row["status"] in ("eligible", "auto_assign_required") or is_mandatory_protected(row)


def predecessor_excluded_issue(previous_ref: str, previous_sequence: int) -> Dict[str, Any]:
    """前道排除的唯一问题：没进这次排产、也没有可信完工的直接前道（永久编号 ``previous_ref``、工序号
    ``previous_sequence``）。宿主首轮链接与内核资源准入传播共用。"""
    return issue(
        "predecessor_excluded",
        "前道工序没有进这次排产，也没有可信的完工记录，后道工序不能跳过它单独排。",
        related_operation_ref=previous_ref,
        predecessor_sequence=previous_sequence,
    )


def exclude_predecessors(row, predecessors):
    row["predecessor_refs"] = [previous["operation_ref"] for previous in predecessors]
    if row["status"] == "protected":
        return
    for previous in predecessors:
        if not predecessor_satisfied(previous):
            if row["status"] != "blocked":
                row["status"] = "skipped"
            row["issues"].append(predecessor_excluded_issue(previous["operation_ref"], previous["sequence"]))


def link_chain(chain):
    previous = None
    for row in sorted(chain, key=lambda item: item["sequence"]):
        if previous:
            exclude_predecessors(row, [previous])
        previous = row


def link_predecessors(rows, piece_scope) -> None:
    by_id = {row["op_id"]: row for row in rows}
    for work in sorted(piece_scope.operations, key=lambda item: (item.sequence, item.op_id)):
        exclude_predecessors(by_id[work.op_id], [by_id[key] for key in work.predecessor_op_ids])
