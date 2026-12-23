"""Preflight reasons that judge a selection's rows together: reported dispositions, protected seeds and resource
admission over outside occupancies. ``preflight.evaluate_preflight`` reads them over one snapshot's facts; resource
admission is judged in the preflight's one kernel frame and written back here."""

from datetime import datetime
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, NamedTuple, Sequence, Tuple, cast

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import PfChainRow, PreflightResponse
from core.models.resource_occupancy import ResourceOccupancy
from core.models.workbench_preflight import issue
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.projection import projection_resource_refs
from core.services.scheduler.execution.execution_ledger_guard import (
    cached_ledger_fact_changes,
    protection_blocker_code,
    protection_blocker_message,
)
from core.services.workbench.facts.preflight_dependencies import predecessor_excluded_issue
from core.services.workbench.facts.preflight_frame import STATUS_NAMES, PfOp, PreflightFrame, op_fields
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .baseline_retention_seeds import BATCH_PINNED_SEED_SOURCE
from .input_execution import (
    AUTO_ASSIGN_MISSING_MACHINE_POOL,
    AUTO_ASSIGN_NO_OPERATOR_COMBINATION,
    UNPROVEN_RESOURCE_MESSAGE,
    cached_outside_execution,
)
from .input_external import GroupIdentity
from .preflight_capacity import chain_rows
from .preflight_facts import LivePreflightFacts
from .preflight_held import execution_fields, execution_resources, has_planned_segments
from .retained_seed_validation import RetainedSeedCheck, SeedCheckFacts, cycle_rows


def reported_dispositions(
    facts: LivePreflightFacts,
    operations,
    projections,
    closed_selected,
    plan_rows,
    *,
    evaluated_at: datetime,
) -> Dict[int, Dict[str, Any]]:
    """所选未结案且已有报工的工序按唯一处置入口归约一次，预检分类、阻断与同次受理共享结果。"""
    reported_ops = [
        op
        for op in operations
        if op["batch_id"] not in closed_selected and projections[facts.operation_refs[op["id"]]].reports
    ]
    if not reported_ops:
        return {}
    resource_refs = {
        ref for op in reported_ops for ref in projection_resource_refs(projections[facts.operation_refs[op["id"]]])
    }
    resources = (
        {item["ref"]: item for item in facts.ledger.reader.resources(facts.ledger, resource_refs)}
        if resource_refs
        else {}
    )
    result: Dict[int, Dict[str, Any]] = {}
    for op in reported_ops:
        plan_row = plan_rows.get(op["id"])
        # 唯一处置入口只对没有报工的工序不归约（返回 None），这里的工序都已有报工。
        result[op["id"]] = cast(
            Dict[str, Any],
            cached_ledger_fact_changes(
                facts.ledger,
                projections[facts.operation_refs[op["id"]]],
                resources,
                source=op["source"],
                setup_us=op["setup_us"],
                unit_us=op["unit_us"],
                planned_end=None if plan_row is None else us_to_datetime(plan_row["end_us"]),
                evaluated_at=evaluated_at,
            ),
        )
    return result


def active_seed_reasons(
    facts: LivePreflightFacts,
    rows,
    ops: Sequence[Mapping[str, Any]],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    *,
    ext_groups: Mapping[int, GroupIdentity],
):
    """窗口内未结案的已报工受保护工序必须能按 execution_ledger_guard 形成合法处置：报工数据无效、不完整或时段资源证不成立
    的受保护工序都只经这里阻断一次，与排产受理、候选采用同码同文（``protection_blocker_code`` /
    ``protection_blocker_message``）。``ops`` 是与 ``rows`` 逐行对齐的原始工序行，``ext_groups`` 是所选工序的合并外协组
    身份，组成员按合并外协组报工待核对阻断。"""
    blockers = []
    for row, op in zip(rows, ops):
        changes = ledger_changes_by_op.get(row["op_id"])
        if changes is None:
            continue
        reasons = changes["execution_protection_reasons"]
        if not reasons:
            continue
        code = protection_blocker_code(reasons, merged_external=row["op_id"] in ext_groups)
        message = protection_blocker_message(row["execution"]["execution_state"], reasons)
        blocker = facts.public_issue(issue(code, message), op)
        row["issues"].append(issue(code, message, disposition_target=blocker["disposition_target"]))
        blockers.append(blocker)
    return blockers


class OutsideExecution(NamedTuple):
    """所选范围外的已完工实际占用（``cached_outside_execution``）：``admitted`` 为 False 时范围外报工核对不了，
    ``reasons`` 是它的阻断，这次不做资源准入，占用与未证集合都为空。"""

    reasons: List[Dict[str, Any]]
    occupancies: Tuple[ResourceOccupancy, ...]
    unproven_machines: FrozenSet[str]
    unproven_operators: FrozenSet[str]
    admitted: bool


def outside_execution(
    facts: LivePreflightFacts,
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    *,
    since,
) -> OutsideExecution:
    """按算出的读取下界 ``since`` 扫一次范围外已完工实际占用；所选未结案的台账已完工工序（``reported_dispositions``，含
    重排处置未证的确认完工）是种子，不当范围外占用。"""
    seeded_refs = {
        changes["ledger_operation_ref"]
        for changes in ledger_changes_by_op.values()
        if changes["ledger_execution_state"] == "complete"
    }
    try:
        occupancies, unproven_machines, unproven_operators = cached_outside_execution(
            facts, facts.execution.by_ref, seeded_refs, since
        )
    except CandidateRunInputError as exc:
        return OutsideExecution(list(exc.issues), (), frozenset(), frozenset(), False)
    return OutsideExecution([], occupancies, unproven_machines, unproven_operators, True)


def _admission_blocker(kind: int, op_types: Mapping[str, Any], op_type_id: str) -> Tuple[str, str, Dict[str, Any]]:
    if kind == wire_codec.PF_ADMIT_INTERVAL_UNKNOWN:
        return "execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, {}
    op_type = op_types[op_type_id]
    ot_name = op_type["name"]
    if kind == wire_codec.PF_ADMIT_MISSING_MACHINE_POOL:
        code, target_kind = AUTO_ASSIGN_MISSING_MACHINE_POOL, "machine"
        message = f"工种「{ot_name}」在系统中没有已启用的可用设备，自动分配无法排入。请到基础资料 → 设备维护。"
    else:
        assert kind == wire_codec.PF_ADMIT_NO_OPERATOR_COMBINATION, kind
        code, target_kind = AUTO_ASSIGN_NO_OPERATOR_COMBINATION, "operator"
        message = (
            f"工种「{ot_name}」没有具备资格且获授权的在岗设备人员组合，自动分配无法排入。请到基础资料 → 人员维护。"
        )
    return (
        code,
        message,
        {
            "op_type_code": op_type["op_type_id"],
            "op_type_name": ot_name,
            "maintenance_target": {"view": "process", "source": "production", "kind": target_kind},
        },
    )


def resource_admission_reasons(rows, ops, response: PreflightResponse, checks) -> List[Dict[str, Any]]:
    """内核的资源准入与前道排除传播（``admit_issues`` / ``row_states``）回填到任务行，返回准入阻断。

    准入只核自制的待排与待派行（种子按原安排设备人员，其余按可用预设设备人员；自动派工再按静态人机池诊断），以及受保护
    续占的实际设备人员；被阻断的行标红、去掉保留标记，并向同批后序传播为前道排除。``ops`` 与 ``rows`` 逐行对齐。"""
    blockers = []
    for item in response.admit_issues:
        row = rows[item.row_idx]
        if item.kind == wire_codec.PF_ADMIT_PREDECESSOR_EXCLUDED:
            previous = rows[item.related_idx]
            row["issues"].append(predecessor_excluded_issue(previous["operation_ref"], previous["sequence"]))
            continue
        code, message, extra = _admission_blocker(
            item.kind, checks.catalogs["op_type"], ops[item.row_idx]["op_type_id"]
        )
        row["issues"].append(issue(code, message, **extra))
        blockers.append(
            issue(
                code,
                message,
                operation_ref=row["operation_ref"],
                operation_code=row["operation_code"],
                batch_ref=row["batch_ref"],
                batch_id=row["batch_id"],
                **extra,
            )
        )
    for row, state in zip(rows, response.row_states):
        row["status"] = STATUS_NAMES[state.status]
    return blockers


class PreflightVerdict(NamedTuple):
    """排产检查唯一一帧 ``PreflightModeEvaluate`` 的请求侧与内核判定：``ops`` / ``chain`` 与任务行逐行对齐（原始工序行、
    链路行），``op_index`` 是工序主键到行下标，``seeds`` 复原种子判定的文案。"""

    frame: PreflightFrame
    ops: List[Mapping[str, Any]]
    op_index: Dict[int, int]
    chain: List[PfChainRow]
    seeds: RetainedSeedCheck
    response: PreflightResponse

    def held_seeds_by_op(self) -> Dict[int, Mapping[str, Any]]:
        """{工序: 种子}：内核判定仍保留的种子（``row_states[...].held``，资源准入与前道排除传播后；合并外协派生成员由组推导
        保留、内核不标保留）。"""
        states = self.response.row_states
        return {seed["op_id"]: seed for seed in self.seeds.seeds if states[self.op_index[seed["op_id"]]].held}


def held_marks(held_by_op: Mapping[int, Mapping[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """{工序: 保留标记}：排产检查结果里每道工序 held 字段的来源，取仍保留的种子（``PreflightVerdict.held_seeds_by_op``），
    与候选任务行的保留原因同一口径（``facts/retention``）。"""
    return {
        op_id: {
            "basis": "batch_pinned" if seed["seed_source"] == BATCH_PINNED_SEED_SOURCE else "hold_window",
            "start": seed["start_time"].isoformat(),
            "end": seed["end_time"].isoformat(),
        }
        for op_id, seed in held_by_op.items()
    }


def evaluate_rows(
    facts: LivePreflightFacts,
    checks,
    settings,
    dates,
    rows,
    *,
    held_obj,
    cycles,
    ledger_changes_by_op,
    outside: OutsideExecution,
    groups,
    ready_dates_by_batch,
    seed_facts_by_op: Mapping[int, SeedCheckFacts],
    seed_op_ids: AbstractSet[int],
    evaluate_capacity: bool,
) -> PreflightVerdict:
    """按任务行编出排产检查那一帧（种子逐行复核、资源准入与前道排除、续占尾段停机与资源重叠、固定前后道、
    ``evaluate_capacity`` 时的有界名义产能）并一次调内核。保留种子的前道完工下界取执行处置与合并外协推导周期；
    ``seed_facts_by_op`` 是分类时按工序现在资料算好的种子资料事实，``seed_op_ids`` 是保留种子所在工序。"""
    ops_by_id = facts.capture.index("BatchOperations", "id")
    batches_by_id = facts.capture.index("Batches", "batch_id")
    ops = [ops_by_id[row["op_id"]] for row in rows]
    op_index = {row["op_id"]: idx for idx, row in enumerate(rows)}
    ref_index = {row["operation_ref"]: idx for idx, row in enumerate(rows)}
    seeds = RetainedSeedCheck(
        checks,
        held_obj.seed_results,
        ops_by_id=ops_by_id,
        batches_by_id=batches_by_id,
        seed_facts_by_op=seed_facts_by_op,
        cycles=cycles,
        hold_window=held_obj.freeze.hold_window,
        start=dates.start,
    )
    history = has_planned_segments(ledger_changes_by_op, held_obj.seed_results)
    execution_machines, execution_operators = execution_resources(
        ledger_changes_by_op,
        outside.occupancies,
        history=history,
    )
    frame = PreflightFrame(
        wire_codec.PREFLIGHT_MODE_EVALUATE,
        checks.catalogs,
        machines={
            *(op["machine_id"] for op in ops if op["machine_id"] is not None),
            *seeds.machines,
            *execution_machines,
            *outside.unproven_machines,
        },
        operators={
            *(op["operator_id"] for op in ops if op["operator_id"] is not None),
            *seeds.operators,
            *execution_operators,
            *outside.unproven_operators,
        },
        work_types={op["op_type_id"] for op in ops if op["op_type_id"] is not None},
    )
    pf_ops = [
        PfOp(
            row["op_id"],
            row["sequence"],
            row["operation_ref"],
            row["batch_id"],
            groups.get(row["op_id"]),
            tuple(ref_index[ref] for ref in row["predecessor_refs"]),
        )
        for row in rows
    ]
    chain = chain_rows(
        frame,
        rows,
        pf_ops,
        ops_by_id=ops_by_id,
        batches_by_id=batches_by_id,
        checks=checks,
        settings=settings,
        start=dates.start,
        ready_dates_by_batch=ready_dates_by_batch,
        capacity=evaluate_capacity,
        ledger_changes_by_op=ledger_changes_by_op,
        cycles=cycles,
        seed_op_ids=seed_op_ids,
    )
    execution = execution_fields(frame, op_index, ledger_changes_by_op, outside.occupancies, history=history)
    window_start_us = datetime_to_us(dates.start)
    pf_seeds = seeds.rows(frame, op_index, window_start_us=window_start_us)
    response = frame.run(
        facts,
        checks,
        qualified=any(row["source"] == "internal" for row in rows),
        window_start_us=window_start_us,
        window_end_excl_us=datetime_to_us(dates.end_exclusive) if evaluate_capacity else 0,
        auto_assign=settings["missing_resource_policy"] == "auto_assign",
        resource_admission=outside.admitted,
        evaluate_capacity=evaluate_capacity,
        **op_fields(pf_ops),
        pf_chain=chain,
        **execution,
        pf_cycles=cycle_rows(cycles, op_index),
        pf_seeds=pf_seeds,
        **frame.unproven_fields(outside.unproven_machines, outside.unproven_operators),
    )
    return PreflightVerdict(frame, ops, op_index, chain, seeds, response)
