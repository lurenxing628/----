"""Adoption gates every saved-scenario adoption and transactional save-and-adopt passes before archiving.

The early gate (``early_adoption_gate``) answers a stale baseline or a batch withdrawn since the draft from two
point-read admission scalars, the participating batches and that version's withdrawals alone; the gates after the
live check (``verify_adoption_gates``) keep their own lead code and message and each carries every blocker that
check already found.
"""

from __future__ import annotations

from itertools import chain
from typing import Any, Dict, Iterable, Mapping, NamedTuple, Optional

from core.models.content import same
from core.models.schedule_arrangement import ValidatedSchedulePayload, build_validated_schedule_payload
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_trial import same_baseline_version
from core.models.workbench_trial_adoption import AdoptionConflict, TrialAdoptionBlocked
from core.services.workbench.facts.official_scope_coverage import official_scope_gaps
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    closeout_operation_refs,
    format_split_merged_cycle_message,
)
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons
from core.services.workbench.facts.production_capture import CaptureScope
from core.services.workbench.facts.run_input_rows import batch_ready_date
from core.services.workbench.facts.trial_policy import AdmittedDraftScalars
from core.services.workbench.facts.trial_scenario_archive import saved_effective_members, schedule_rows
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.version_archive import withdrawn_batch_refs
from core.services.workbench.facts.work_freshness import execution_semantics
from core.services.workbench.run.input import SelectedScope, prepare_business_input, selected_rows
from core.services.workbench.run.input_effort import slot_quantity
from core.services.workbench.run.preflight_facts import LivePreflightFacts

from .arrangements import is_new_slot
from .execution_anchors import anchored_batch_ids
from .facts import stored_trial_scope
from .preparation import saved_scenario_execution

BASELINE_STALE = "正式计划已更新，请基于当前正式计划重新试调。"
_BATCH_WITHDRAWN_STALE = "试调方案里的批次已在当前正式计划撤出，请基于当前正式计划重新试调。"
_SAVE_EXECUTION_STALE = "保存试调方案之后现场执行数据已变化，请重新保存方案后再核对采用。"
_WORK_CHANGED = AdoptionConflict("scenario_work_changed", "试调方案里的工序、数量、工时或批次和当前资料不一致。")
_RESOURCE_IDENTITY_CHANGED = AdoptionConflict(
    "scenario_resource_identity_changed", "试调方案中的设备、人员、外协供应商或工种已删除或被替换。"
)
_SCOPE_INCOMPLETE = AdoptionConflict("scenario_scope_incomplete", "试调方案没有覆盖原来的全部范围，不能正式采用。")
_ADMISSION_STALE_DRAFT = AdoptionConflict(
    "snapshot_stale",
    "建草稿之后现场报工数据已变化，当前草稿无法采用，请点「按最新现场刷新」或新增试调。",
)
_ADMISSION_STALE_CANDIDATE = AdoptionConflict(
    "snapshot_stale",
    "建草稿之后现场报工数据已变化，当前试调无法采用，请重新排产后新增试调。",
)
_ADMISSION_STALE_SAVED = AdoptionConflict(
    "snapshot_stale",
    "建草稿之后现场报工数据已变化，当前试调方案无法采用，请基于当前正式计划新增试调。",
)
_SAVE_STALE = AdoptionConflict("snapshot_stale", _SAVE_EXECUTION_STALE)


class VerifiedAdoptionPlan(NamedTuple):
    """Admitted adoption business input, validated schedule payload and material-deferred map before archiving."""

    prepared: Any
    payload: ValidatedSchedulePayload
    deferred_reasons: Dict[int, str]


def early_adoption_gate(
    facts: LivePreflightFacts, admitted: AdmittedDraftScalars, latest_head: Mapping[str, Any]
) -> None:
    """The early gate, read in the caller's managed live read ``facts`` (``LivePreflightFacts.open``), so a draft it
    blocks leaves that read sealed with no write stamp. A draft admitted on another official version than
    ``latest_head`` (the newest, point-read by the caller once in this snapshot) is stale; on the same version, so is
    one whose participating batches that version withdrew since. Only the two baseline scalars, the participating
    batches and that version's withdrawals are read, never the source revisions, a trial row, the whole admission or a
    scenario's snapshot or resources. The live check goes on reading the same capture (``bind_admitted_capture``):
    the withdrawals stay read once and the capture reads its source revisions once, when first needed."""
    if not same_baseline_version(admitted.baseline, latest_head):
        raise TrialAdoptionBlocked(
            "snapshot_stale",
            BASELINE_STALE,
            (AdoptionConflict("trial_baseline_changed", BASELINE_STALE),),
        )
    version = latest_head["version"]
    if version is not None:
        # 撤出表是版本表，只按版本读：先只绑这一版读它（为窄读先行的中间绑定，只绑捕获、不碰台账），读到的行留在
        # 捕获里，之后按试调闭包最终绑定也不再重读。
        capture = facts.capture
        capture.bind_scope(CaptureScope((version,), frozenset(), latest_head))
        if withdrawn_batch_refs(capture.table("ScheduleBatchWithdrawals"), version) & admitted.participating_batch_refs:
            raise TrialAdoptionBlocked("snapshot_stale", _BATCH_WITHDRAWN_STALE)


def bind_admitted_capture(facts: LivePreflightFacts, admission, origin, latest_head: Mapping[str, Any]) -> None:
    """Go on reading the early gate's capture for the stored trial: whole tables still matching the admission come from
    its archive, the tables growing with history from the trial's final live closure only, bound once at
    ``latest_head`` (``LivePreflightFacts.bind_scope``, which also binds the ledger scope's current plan)."""
    facts.capture.use_admitted_tables(admission["facts"])
    facts.bind_scope(stored_trial_scope(facts.conn, origin, latest_head))


def _rejection(code: str, message: str, details: Iterable[AdoptionConflict]) -> TrialAdoptionBlocked:
    """The rejection with ``details`` in order, where one conflict (every field equal) is shown once, while conflicts
    sharing a code or message but locating different batches or tasks all stay."""
    return TrialAdoptionBlocked(code, message, list(dict.fromkeys(details)))


def _blocked(lead: AdoptionConflict, *details: Iterable[AdoptionConflict]) -> TrialAdoptionBlocked:
    """``lead``'s code and message first, then each group of details in order."""
    return _rejection(lead.code, lead.message, chain((lead,), *details))


def verify_adoption_gates(
    admission, origin, rows, live, evaluation, *, saved_scenario: Optional[Mapping[str, Any]]
) -> VerifiedAdoptionPlan:
    """Shared pre-archive adoption gates for saved-scenario adoption and transactional save-and-adopt.

    Saved-scenario adoption passes ``saved_scenario=scenario.saved`` to enforce three-timepoint execution fidelity
    (creation == save == live); transactional save-and-adopt passes ``saved_scenario=None`` since save == live."""
    # 这次核对已算出的逐件、逐任务 blocker 一次投影：每道门的主码与首条提示照旧，明细都带上它们。
    blockers = [AdoptionConflict.of_issue(item) for item in evaluation.issues if item["severity"] == "blocker"]
    # 参与本次试调的批次与工序仍是现场同一份工作（同一批、恰好同一组工序、工作字段未变），才谈得上按原工作复核；
    # 建稿后批次里新增、删除或替换了工序在这里先拦下，不进后面的范围比对。
    if not evaluation.live_work.adoption_work_valid:
        pinned = next((item for item in blockers if item.code == "pinned_arrangement_changed"), None)
        raise _blocked(_WORK_CHANGED if pinned is None else pinned, blockers)
    # 参与成员的工序点名的设备、人员、外协供应商与工种，和参与行当前槽位的设备人员，都还得是现场同一永久身份。
    if evaluation.live_work.identity_changed_batch_refs:
        raise _blocked(_RESOURCE_IDENTITY_CHANGED, blockers)
    # 解析执行锚的批次的外协周期分裂已由执行锚报进 blocker，这里只补其余批次的。
    anchored = anchored_batch_ids(live)
    other_splits = _split_conflicts(
        [split for split in live["official_scope"].split_merged_cycles if split.batch_id not in anchored], rows
    )
    if origin.uncovered_refs:
        raise _blocked(_SCOPE_INCOMPLETE, other_splits, blockers)
    trailing = [*blockers, *other_splits]
    live_semantics = _trial_execution_semantics(live["execution"], origin)
    if not same(_trial_execution_semantics(admission["execution"], origin), live_semantics):
        stale = (
            _ADMISSION_STALE_CANDIDATE
            if isinstance(origin.source, CandidateTrialSource)
            else (_ADMISSION_STALE_SAVED if saved_scenario is not None else _ADMISSION_STALE_DRAFT)
        )
        raise _blocked(stale, trailing)
    if saved_scenario is not None:
        _, _, saved_effective_refs = saved_effective_members(saved_scenario, rows, origin)
        saved_exec = saved_scenario_execution(saved_scenario, rows)
        if not same(
            {ref: execution_semantics(saved_exec[ref]) for ref in saved_effective_refs},
            {ref: live_semantics[ref] for ref in saved_effective_refs},
        ):
            raise _blocked(_SAVE_STALE, trailing)
    if blockers:
        raise _rejection("scenario_constraint_unproven", "试调方案没有通过当前的完整核对，正式计划没有改变。", trailing)
    return _prepare_trial_adoption_plan(rows=rows, origin=origin, live=live, evaluation=evaluation)


def _trial_execution_semantics(execution, origin):
    """试调工作成员（参与工序与建稿时已结案工序，不含建稿前已退出的成员）的业务执行语义投影；外批执行变化只经
    现场重叠复核体现，不在此处整份拦截。"""
    return {ref: execution_semantics(execution[ref]) for ref in origin.work_refs}


def _split_conflicts(splits, rows):
    """合并外协周期分裂的公开冲突：带批次，组内第一道落在试调行里的工序给出 ``task_ref``。"""
    if not splits:
        return []
    task_refs = {row["original"]["operation"]["id"]: row["task_ref"] for row in rows}
    return [
        AdoptionConflict(
            MERGED_CYCLE_SPLIT_CODE,
            format_split_merged_cycle_message(split),
            batch_id=split.batch_id,
            task_ref=next((task_refs[op_id] for op_id, *_ in split.members if op_id in task_refs), None),
        )
        for split in splits
    ]


def _prepare_trial_adoption_plan(*, rows, origin, live, evaluation) -> VerifiedAdoptionPlan:
    facts = live["preflight_facts"]
    projections = facts.execution_slice(closeout_operation_refs(live["closeout_by_batch"], facts.operation_refs))
    if not origin.participating_refs:
        raise TrialAdoptionBlocked(
            "no_eligible_operations",
            "试调方案里的批次在建草稿时都已整批完工结案、撤出或删除，没有需要写入新正式计划的工序，正式计划没有改变。",
        )
    active_rows = [row for row in rows if row["operation_ref"] in origin.participating_refs]
    try:
        raw_batches, operations = selected_rows(facts, evaluation.run_input.settings["batch_refs"])
        # 有试调行的批次复用这次核对已定型的齐套日结论；整批待料、没有试调行的参与批次按它的批次原值判定。
        ready_date_invalid_by_batch = {
            row["batch_id"]: (
                evaluation.batch_ready_dates[row["batch_id"]].invalid
                if row["batch_id"] in evaluation.batch_ready_dates
                else batch_ready_date(row)[1]
            )
            for row in raw_batches
        }
        prepared = prepare_business_input(
            evaluation.run_input,
            projections,
            facts=facts,
            selection=SelectedScope(raw_batches, operations, evaluation.piece_scope),
            evaluated_at=live["evaluated_at"],
            config_snapshot=facts.configuration(),
            baseline_version=live["baseline"]["version"],
            held=evaluation.held,
            include_outside_occupancies=False,
            admitted_official_scope=live["official_scope"],
            ready_date_invalid_by_batch=ready_date_invalid_by_batch,
            readiness_end_for=evaluation.readiness_end_for,
        )
    except CandidateRunInputError as exc:
        if exc.reason == MERGED_CYCLE_SPLIT_CODE:
            conflicts = _split_conflicts(live["official_scope"].split_merged_cycles, rows)
            raise TrialAdoptionBlocked(exc.reason, str(exc), conflicts) from exc
        if exc.reason == "no_eligible_operations":
            raise TrialAdoptionBlocked(
                "no_eligible_operations",
                "试调方案里的工序均已按实绩固定或因缺料暂缓，没有需要调整采用的工序，正式计划没有改变。",
            ) from exc
        raise
    deferred_reasons = material_deferred_reasons(prepared.dispositions, prepared.settings)
    _complete_scope(active_rows, prepared, deferred_reasons)
    trial_rows = evaluation.trial_intervals.rows
    # 零时长终行只认这次核对给当前侧签发、与它完全吻合的点见证（``TrialSide.witness``），这里不另行推证。
    proven_points = {
        side.witness.op_id: side.witness
        for side in (trial_rows[row["operation_ref"]].current for row in active_rows)
        if side.witness is not None
    }
    payload = build_validated_schedule_payload(
        schedule_rows(active_rows, trial_rows),
        operation_sources=prepared.operation_sources,
        allowed_op_ids=prepared.allowed_op_ids,
        point_validator=lambda row: proven_points.get(row.op_id),
    )
    if payload.scheduled_op_ids != prepared.allowed_op_ids:
        raise TrialAdoptionBlocked(
            "scenario_scope_incomplete", "试调方案没有覆盖所选批次的全部工序，正式计划没有改变。"
        )
    gaps = official_scope_gaps(prepared.active_official_op_ids, prepared.operation_sources.keys(), deferred_reasons)
    if not gaps.covered:
        happened, steps = gaps.wording()
        raise TrialAdoptionBlocked(
            "official_scope_not_covered",
            f"{happened}，这份试调方案只能查看、不能正式采用，正式计划没有改变。请{steps}后重新排产，再基于新的排产结果试调。",
        )
    _verify_new_slot_quantities(active_rows, prepared)
    return VerifiedAdoptionPlan(prepared, payload, deferred_reasons)


def _verify_new_slot_quantities(active_rows, prepared) -> None:
    """确认每个拟新排自制槽编辑时锁定的排槽件数与本次正式发布所需件数一致。"""
    to_schedule = {op.id: op for op in prepared.seeds.to_schedule if op.source == "internal"}
    if not to_schedule:
        return
    execution_facts = prepared.execution_guard.execution_facts
    conflicts = []
    for row in active_rows:
        if not is_new_slot(row["current"]):
            continue
        op = to_schedule.get(row["original"]["operation"]["id"])
        if op is None:
            continue
        required_qty = slot_quantity(op, prepared.batches[op.batch_id], execution_facts)
        if row["current"]["operation_effort"]["slot_quantity"] != required_qty:
            conflicts.append(
                AdoptionConflict(
                    "scenario_constraint_unproven",
                    "这道工序试调时的加工件数与现场当前剩余件数不一致，请返回试调重新调整后再采用。",
                    batch_id=op.batch_id,
                    task_ref=row["task_ref"],
                )
            )
    if conflicts:
        raise TrialAdoptionBlocked(conflicts[0].code, conflicts[0].message, conflicts)


def _complete_scope(rows, prepared, deferred_reasons):
    """Verify participating rows match all scheduled non-deferred, non-closed-out operations and predecessors."""
    saved = {row["operation_ref"]: row for row in rows}
    expected_refs = set()
    dependency_changed = False
    for item in prepared.dispositions:
        if item["op_id"] in deferred_reasons or item["op_id"] in prepared.closed_out_op_ids:
            continue
        ref = item["operation_ref"]
        expected_refs.add(ref)
        if not dependency_changed and ref in saved:
            original = saved[ref]["original"]
            dependency_changed = (
                original["operation"]["id"] != item["op_id"]
                or original["predecessor_operation_refs"] != item["predecessor_refs"]
            )
    if expected_refs != saved.keys():
        raise TrialAdoptionBlocked("scenario_scope_incomplete", "试调方案未覆盖批次的全部工序，无法正式采用。")
    if dependency_changed:
        raise TrialAdoptionBlocked("scenario_dependency_changed", "试调方案里的工序或前后序和当前工艺不一致。")
