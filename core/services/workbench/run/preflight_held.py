"""排产检查保留安排与在制续占冲突入口：从存活底盘先选保留集合，把执行处置与范围外实占编进排产检查那一帧，再把内核
判出的续占尾段停机与历史段、续占尾段、保留安排的资源重叠复原成原文案。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set, Tuple

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import (
    PfFrozenSegRow,
    PfLedgerRow,
    PfOutsideRow,
    PfScanConflictRow,
    PfTailDowntimeRow,
)
from core.models.workbench_preflight import issue, window_label
from core.services.workbench.facts.preflight_frame import PreflightFrame
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .input_runtime import RetainedArrangements, retained_arrangements
from .retained_seed_validation import KEEP_MESSAGE, HeldSeedLabel, format_held_time

_LEDGER_KINDS = {
    None: wire_codec.PF_LEDGER_UNRESOLVED,
    "completed": wire_codec.PF_LEDGER_COMPLETED,
    "continuation": wire_codec.PF_LEDGER_CONTINUATION,
    "paused": wire_codec.PF_LEDGER_PAUSED,
}


def _skipped_freeze(held, batches):
    if not held.skipped_batch_ids:
        return []
    refs = {row["batch_id"]: row["ref"] for row in batches}
    message = (
        f"这批后面工序的原安排在不重排时段（{window_label(held.hold_window)}）内，但前面还有没报工的工序原安排"
        "排在排产起日之前，或者还没排过，整批前后顺序保不住，这次这批不保留原安排，会和其它工序一起重排。"
        "如前道其实已经开工或做完，请先到现场记录登记报工再排产，就能保留后道的原安排。"
    )
    return [
        issue("freeze_window_skipped", message, batch_ref=refs[batch_id], batch_id=batch_id)
        for batch_id in sorted(held.skipped_batch_ids)
    ]


def retained_seeds(
    facts,
    version,
    batches,
    operations,
    *,
    start,
    hold_window_bounds,
    execution_projections,
    closed_out_op_ids,
    pinned_batch_ids,
) -> Tuple[List[Dict[str, Any]], RetainedArrangements]:
    """返回 (提醒, 保留安排结果)：从存活底盘原排程行扣减已结案与已报工（由执行处置接管）工序，选出钉死批次与不重排
    时段必须保留的原预约集合；它们的逐行复核在排产检查那一帧里（``RetainedSeedCheck``）。没有正式版、或既无钉死批次
    也不设不重排时段时无从选起，不物化工序模型，由 ``retained_arrangements`` 按它的唯一规则交出未设或无基准版本的结果。"""
    retained = retained_arrangements(
        facts=facts,
        prev_version=version,
        start_dt=start,
        operations=(
            [stored_batch_operation(op) for op in operations]
            if version > 0 and (pinned_batch_ids or hold_window_bounds is not None)
            else ()
        ),
        execution_projections=execution_projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        hold_window=hold_window_bounds,
    )
    return _skipped_freeze(retained.freeze, batches), retained


def has_planned_segments(
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    seeds: Iterable[Mapping[str, Any]],
) -> bool:
    """本帧资源重叠扫描线有计划段可扫：有在制续占，或有自制正时长保留种子（合并外协派生成员都是外协；内核只扫仍保留的
    种子，入帧前的保留只多不少）。没有计划段时内核不扫，历史段与范围外实占都不用编进本帧。"""
    return any(changes["disposition_kind"] == "continuation" for changes in ledger_changes_by_op.values()) or any(
        seed["source"] == "internal" and seed["start_time"] < seed["end_time"] for seed in seeds
    )


def execution_resources(
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    outside_occupancies,
    *,
    history: bool,
) -> Tuple[Set[str], Set[str]]:
    """执行处置的续占实际设备人员，与 ``history`` 时（本帧有计划段，``has_planned_segments``）处置历史段与范围外实占
    引用到的设备、人员，进本帧目录。"""
    machines: Set[str] = set()
    operators: Set[str] = set()
    for changes in ledger_changes_by_op.values():
        if changes["disposition_kind"] == "continuation":
            machines.add(changes["actual_machine_id"])
            operators.add(changes["actual_operator_id"])
        if history:
            for _start, _end, machine_id, operator_id, _ in changes["execution_frozen_segments"]:
                machines.add(machine_id)
                operators.add(operator_id)
    if history:
        for occupancy in outside_occupancies:
            machines.add(occupancy.machine_id)
            operators.add(occupancy.operator_id)
    return machines, operators


def execution_fields(
    frame: PreflightFrame,
    op_index: Mapping[int, int],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    outside_occupancies,
    *,
    history: bool,
) -> Dict[str, Any]:
    """``pf_ledger`` / ``pf_frozen_segs`` / ``pf_outside``：每道已报工的工序按工序主键升序一行（已完工是实际开完工，
    续占是正时长尾段与实际设备人员、要核停机；台账已确认完工而重排处置未证的只带确认完工，给保留种子前道完工下界），续占
    尾段停机、资源准入、保留种子前道完工下界与固定前后道都读它；``history`` 时（本帧有计划段，``has_planned_segments``）
    历史正时长段随行铺开、范围外实占按原顺序，否则不编、每行历史段数为 0。"""
    ledger, segments = [], []
    for op_id, changes in sorted(ledger_changes_by_op.items()):
        kind = changes["disposition_kind"]
        ledger_kind = _LEDGER_KINDS[kind]
        first_start = changes["first_actual_start"]
        first_start_us = 0 if first_start is None else datetime_to_us(first_start)
        start_us = end_us = 0
        machine, operator = (False, 0), (False, 0)
        if kind == "completed":
            # 已证完工的实际开工就是首次实开（全部报工起止齐全，``actual_period`` 与报工时间线首开同一时刻）。
            start_us, end_us = first_start_us, datetime_to_us(changes["actual_end_time"])
        elif kind == "continuation":
            start_us, end_us = (
                datetime_to_us(changes["continuation_tail_start"]),
                datetime_to_us(changes["continuation_eta"]),
            )
            machine = frame.machine_ref(changes["actual_machine_id"])
            operator = frame.operator_ref(changes["actual_operator_id"])
            frame.hold_machine()
        elif kind is None and changes["ledger_execution_state"] == "complete":
            ledger_kind = wire_codec.PF_LEDGER_CONFIRMED_UNRESOLVED
            end_us = datetime_to_us(changes["actual_end_time"])
        frozen = changes["execution_frozen_segments"] if history else ()
        ledger.append(
            PfLedgerRow(
                op_index[op_id],
                ledger_kind,
                first_start is not None,
                first_start_us,
                start_us,
                end_us,
                *machine,
                *operator,
                len(frozen),
            )
        )
        segments.extend(
            PfFrozenSegRow(
                datetime_to_us(seg_start),
                datetime_to_us(seg_end),
                frame.machines[machine_id],
                frame.operators[operator_id],
            )
            for seg_start, seg_end, machine_id, operator_id, _ in frozen
        )
    outside = (
        [
            PfOutsideRow(
                occupancy.op_id,
                datetime_to_us(occupancy.start_time),
                datetime_to_us(occupancy.end_time),
                frame.machines[occupancy.machine_id],
                frame.operators[occupancy.operator_id],
            )
            for occupancy in outside_occupancies
        ]
        if history
        else []
    )
    return {"pf_ledger": ledger, "pf_frozen_segs": segments, "pf_outside": outside}


def _overlap_blocker(
    conflict: PfScanConflictRow,
    resource,
    ops,
    *,
    held_by_op,
    ledger_changes_by_op,
    operators: Mapping[str, Mapping[str, Any]],
    window,
):
    """一条资源超容归责（``conflict``：归责工序与代表对照段）的 (归责工序行, 处置工序行或 None, 原因)；
    ``ops`` 与本帧工序表逐行对齐。"""
    kind, resource_id = resource
    resource_label = f"设备 {resource_id}" if kind == "machine_id" else f"人员 {resource_id}"
    cap = 1 if kind == "machine_id" else operators[resource_id]["max_concurrent_machines"]
    blamed = ops[conflict.blamed_idx]
    other_span = (
        f"{format_held_time(us_to_datetime(conflict.other_start_us))} 至 "
        f"{format_held_time(us_to_datetime(conflict.other_end_us))}"
    )
    if blamed["id"] in held_by_op:
        held = HeldSeedLabel(held_by_op[blamed["id"]], window)
        prefix = held.text
        if conflict.other_is_history:
            disposition, cap1_cause, other_label, action = None, "实际生产占用", "实际生产占用", "核对现场记录"
        else:
            other = ops[conflict.other_idx]
            if other["id"] in held_by_op:
                disposition, cap1_cause, other_label, action = (
                    None,
                    "另一道保留安排占用",
                    "其他保留安排",
                    "调整保留安排",
                )
            else:
                disposition, cap1_cause, other_label, action = (
                    other,
                    "正在加工工序（继续占机）",
                    "正在加工工序（继续占机）",
                    "核对现场记录",
                )
        suffix = KEEP_MESSAGE + held.action(action)
    else:
        changes = ledger_changes_by_op[blamed["id"]]
        own_span = (
            f"{format_held_time(changes['continuation_tail_start'])} 至 {format_held_time(changes['continuation_eta'])}"
        )
        prefix, disposition = f"这道工序正在连续占机（{own_span}）", blamed
        if conflict.other_is_history:
            cap1_cause, other_label = "实际生产占用", "实际生产占用"
            suffix = "请到现场记录核对报工时间，或调整预计完工时间或登记暂停。"
        else:
            cap1_cause, other_label = "另一道正在加工工序（继续占机）", "另一道正在加工工序（继续占机）"
            suffix = "请到现场记录核对预计完工时间或登记暂停。"
    if cap == 1:
        message = f"{prefix}，但{resource_label}在 {other_span} 已有{cap1_cause}。" + suffix
    else:
        message = (
            f"{prefix}，但{resource_label}已超过同时看管 {cap} 台设备的上限。"
            f"参与超限的占用中，有一段是{other_label}（{other_span}）。" + suffix
        )
    return blamed, disposition, issue("locked_execution_resource_overlap", message)


def held_execution_overlap_reasons(
    facts,
    frame: PreflightFrame,
    ops: Sequence[Mapping[str, Any]],
    *,
    tail_downtimes: Sequence[PfTailDowntimeRow],
    scan_conflicts: Sequence[PfScanConflictRow],
    held_by_op: Mapping[int, Mapping[str, Any]],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    operators: Mapping[str, Mapping[str, Any]],
    hold_window,
):
    """内核判出的续占尾段停机（``tail_downtimes``）与续占尾段、保留安排（``held_by_op``，仍保留的种子）和历史实占的
    资源重叠（``scan_conflicts``）复原成阻断；``ops`` 是与本帧工序表逐行对齐的原始工序行。"""
    blockers = []
    for row in tail_downtimes:
        op = ops[row.row_idx]
        changes = ledger_changes_by_op[op["id"]]
        span = (
            f"{format_held_time(changes['continuation_tail_start'])} 至 {format_held_time(changes['continuation_eta'])}"
        )
        dt_span = f"{format_held_time(us_to_datetime(row.start_us))} 至 {format_held_time(us_to_datetime(row.end_us))}"
        problem = issue(
            "locked_downtime_conflict",
            f"这道工序正在连续占机（{span}，设备 {changes['actual_machine_id']}），但这台设备在 {dt_span} 有停机。"
            "请到工作日历核对这条停机，或到现场记录调整预计完工时间或登记暂停。",
        )
        blockers.append(facts.public_issue(problem, op, disposition_op=op))
    for conflict in scan_conflicts:
        blamed, disposition, problem = _overlap_blocker(
            conflict,
            frame.resource_key(conflict.resource_idx),
            ops,
            held_by_op=held_by_op,
            ledger_changes_by_op=ledger_changes_by_op,
            operators=operators,
            window=hold_window,
        )
        blockers.append(facts.public_issue(problem, blamed, disposition_op=disposition))
    return blockers
