"""排产检查核对排产会原样保留的原安排：落在本次不重排时段里的（含同批次一起保留的前道）。

排产计算把这些安排原样留下，候选采用时却按现在的资料逐条复核（与 candidate_adoption_constraints 同一口径）；
两边对不上，排出的方案都采用不了。这里在开始前用排产计算同一套保留规则先找出这些安排，
指出是哪道工序、该去哪里改：改资料，或在排产检查把不重排时段改短或不设。
正式计划里的锁定标记不再起作用（见 input_runtime.held_arrangements），这里也不再按它核对。
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from typing import TYPE_CHECKING

from core.errors import BusinessError
from core.models.operation_execution_scope import parse_operation_event_time
from core.models.target_quantity import target_quantity
from core.models.workbench_preflight import issue, window_label
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.scheduler.run.freeze_window import DISABLED_BY_CONFIG, NOT_HELD
from core.services.scheduler.run.schedule_input_builder import algo_operation
from core.services.scheduler.run.schedule_payload_contract import arrangement_row
from core.services.workbench.facts.stored_algo_inputs import stored_batch, stored_batch_operation
from core.services.workbench.facts.table_cells import number_text
from core.services.workbench.facts.zero_duration import PointEventError, estimate_point_event

from .input_execution import proven_actual_resource_timelines
from .input_runtime import downtime_overlap, held_arrangements, held_machine_downtimes
from .schedule_occupancy_constraints import find_held_occupancy_conflicts
from .schedule_row_constraints import (
    ArrangementProblem,
    arrangement_problem,
    calendar_duration_conflict,
    external_holds_resources,
)

if TYPE_CHECKING:
    from core.services.workbench.facts.preflight_checks import PreflightChecks

_KEEP = "排产会原样保留这个安排，排出的方案都不能采用。"
# 设备人员资格问题逐项说清楚；工种、自制外协、供应商等工序资料问题合成一句。
_RESOURCE_REASONS = {
    "machine_missing": "设备已停用或不再做这个工种",
    "operator_missing": "人员已停用或不在岗",
    "operator_skill_missing": "人员没有这个工种的资格",
    "machine_authorization_missing": "人员没有这台设备的操作授权",
}


def _time(value):
    return value.isoformat(sep=" ")


def _name(value):
    return value if value is not None else "（未填）"


_SHORTEN = "到排产检查把不重排时段改短或不设"


class _Held:
    """一条保留安排在提示里的说法和出路。"""

    def __init__(self, seed, window):
        self.seed = seed
        span = f"{_time(seed['start_time'])} 至 {_time(seed['end_time'])}"
        self.text = f"这道工序在正式计划里排在 {span}，因不重排时段（{window_label(window)}）保持原安排"

    @staticmethod
    def action(fix):
        return f"请{fix}，或{_SHORTEN}。"

    def calendar_unproven(self):
        """按现在的日历算不出这条保留安排的完工时间（班次里找不到可排时间或超出工时范围）。"""
        return issue("locked_calendar_unproven", f"{self.text}，但按现在的工作日历或外协周期算不出这道工序的完工时间。"
                     + _KEEP + self.action("核对相关的工作日历、个人日历、班次或外协周期"))


class _Context:
    def __init__(self, checks: PreflightChecks, calendar, downtimes, settings, batches, finished):
        self.checks, self.calendar, self.downtimes, self.settings = checks, calendar, downtimes, settings
        self.finished = finished
        self.batches = {row["batch_id"]: row for row in batches}


def _resource_problem(held: _Held, gaps):
    found = [item["code"] for item in gaps]
    reasons = [_RESOURCE_REASONS[code] for code in found if code in _RESOURCE_REASONS]
    if len(reasons) < len(found):
        reasons.append("这道工序的工种、自制外协或供应商资料和原安排对不上")
    seed = held.seed
    return issue("locked_resource_invalid",
        f"{held.text}，用的是设备 {_name(seed['machine_id'])}、人员 {_name(seed['operator_id'])}，但"
        + "、".join(reasons) + "。" + _KEEP + held.action("到资料总览核对设备、人员和工种"))


def _release_problem(held: _Held, batch, problem: ArrangementProblem):
    if problem.code == "before_ready_date":
        return issue("locked_before_ready_date", f"{held.text}，但这批的齐套日期是 {batch['ready_date']}，比原安排晚。"
                     + _KEEP + held.action("到批次管理核对齐套日期"))
    day = problem.material_day
    late = f"本序物料要到 {day} 才到齐" if day else "本序物料还没到齐"
    return issue("locked_material_late", f"{held.text}，但{late}。" + _KEEP + held.action("到批次管理核对物料到料"))


def _timing_problem(context: _Context, held: _Held, op, batch):
    seed = held.seed
    overlap = downtime_overlap(seed, context.downtimes)
    if overlap is not None:
        return issue("locked_downtime_conflict",
            f"{held.text}（设备 {seed['machine_id']}），但这台设备在 {_time(overlap[0])} 至 {_time(overlap[1])} 有停机。"
            "保留的安排排产时原样保留、不会避开停机，排出的方案都不能采用。" + held.action("到工作日历核对这条停机"))
    if seed["start_time"] == seed["end_time"]:
        return _point_problem(context, held, op, batch)
    try:
        conflict = _duration_conflict(context, seed, op, batch)
    except BusinessError:
        return held.calendar_unproven()
    if conflict:
        return issue("locked_calendar_conflict",
            f"{held.text}（设备 {seed['machine_id']}、人员 {seed['operator_id']}），但按现在的工作日历、个人日历和效率重算，"
            "这道工序的开工、完工时间和这段安排对不上（例如其间改成了休息或请假，或工时、效率改过）。" + _KEEP + held.action("到工作日历或这个人的个人日历核对这几天"))
    return None


def _duration_conflict(context: _Context, seed, op, batch):
    downtimes = context.downtimes.get(seed["machine_id"], ())
    return calendar_duration_conflict(context.calendar, arrangement_row(seed),
                                      algo_operation(stored_batch_operation(op), None), stored_batch(batch), downtimes)


def _point_problem(context: _Context, held: _Held, op, batch):
    """零工时安排与采用同口径：按现在的工时、班次和效率，这个时刻本身要成立。"""
    seed = held.seed
    try:
        start, _end = estimate_point_event(context.calendar, setup_hours=op["setup_hours"], unit_hours=op["unit_hours"],
            quantity=target_quantity(op["piece_id"], batch["quantity"])[1], machine_id=seed["machine_id"],
            operator_id=seed["operator_id"], priority=batch["priority"], start=seed["start_time"])
    except PointEventError as exc:
        reason = "这道工序现在有工时，不再是零工时工序。" if exc.code == "point_duration_nonzero" else str(exc)
    except BusinessError:
        return held.calendar_unproven()
    else:
        if start == seed["start_time"]:
            return None
        reason = f"按现在的工作日历，这一刻不能开工，最早要到 {_time(start)}。"
    return issue("locked_point_conflict", f"{held.text}，原安排是开工即完工的零工时安排，但{reason}"
                 + _KEEP + held.action("到批次管理核对这道工序的工时，或到工作日历核对这一天"))


def _external_problem(context: _Context, held: _Held, op):
    seed = held.seed
    if external_holds_resources(arrangement_row(seed)):
        return issue("locked_external_resource_conflict",
            f"{held.text}，原安排占着设备 {_name(seed['machine_id'])}、人员 {_name(seed['operator_id'])}，"
            "但这道工序现在是外协，外协安排不能占本厂设备人员。" + _KEEP + held.action("到批次管理核对这道工序的自制外协设置"))
    days = context.checks.external_days(op)
    expected = context.calendar.add_calendar_days(seed["start_time"], days)
    if expected == seed["end_time"]:
        return None
    return issue("locked_external_cycle_conflict",
        f"{held.text}，但这道外协工序现在的周期是 {number_text(days)} 天，按工作日历应在 {_time(expected)} 回厂，"
        "和原安排的回厂时间对不上（例如改过外协周期或合并分组）。" + _KEEP + held.action("到批次管理核对这道工序的外协周期"))


def _build_seq_prefix(items):
    if not items:
        return (), ()
    by_seq = {}
    for seq, finish in items:
        prev = by_seq.get(seq)
        if prev is None or finish > prev:
            by_seq[seq] = finish
    seqs = []
    max_finishes = []
    running_max = None
    for seq in sorted(by_seq):
        finish = by_seq[seq]
        if running_max is None or finish > running_max:
            running_max = finish
        seqs.append(seq)
        max_finishes.append(running_max)
    return tuple(seqs), tuple(max_finishes)


def _prefix_max_before(prefix, seq):
    seqs, max_finishes = prefix
    idx = bisect_left(seqs, seq) - 1
    return max_finishes[idx] if idx >= 0 else None


def _completed(facts, operations):
    """{批次: 已完工前缀索引与明细}：排产计算以实际完工为准，同批后道的保留安排不能早于它开工。"""
    raw = defaultdict(list)
    for op in operations:
        ref = facts.operation_refs.get(op["id"])
        if ref is None:
            continue
        projection = facts.execution_projections[ref]
        if projection.execution_state != "complete":
            continue
        raw[op["batch_id"]].append((op, parse_operation_event_time(projection.confirmed_finish)))
    result = {}
    for batch_id, entries in raw.items():
        all_items = [(op["seq"], finish) for op, finish in entries]
        shared_items = [(op["seq"], finish) for op, finish in entries if op["piece_id"] is None]
        by_piece_items = defaultdict(list)
        for op, finish in entries:
            if op["piece_id"] is not None:
                by_piece_items[op["piece_id"]].append((op["seq"], finish))
        result[batch_id] = {
            "entries": tuple(entries),
            "all": _build_seq_prefix(all_items),
            "shared": _build_seq_prefix(shared_items),
            "by_piece": {piece_id: _build_seq_prefix(items) for piece_id, items in by_piece_items.items()},
        }
    return result


def _finish_problem(context: _Context, held: _Held, op):
    """与排产计算同口径（分件只比同一件和共同工序）：保留的安排早于同批已完工前道的实际完工，整次排产会被拦下。"""
    batch_finished = context.finished.get(op["batch_id"])
    if not batch_finished:
        return None
    start_time = held.seed["start_time"]
    seq = op["seq"]
    piece_id = op["piece_id"]
    if piece_id is None:
        max_finish = _prefix_max_before(batch_finished["all"], seq)
        if max_finish is None or start_time >= max_finish:
            return None
    else:
        shared_max = _prefix_max_before(batch_finished["shared"], seq)
        piece_prefix = batch_finished["by_piece"].get(piece_id)
        piece_max = _prefix_max_before(piece_prefix, seq) if piece_prefix is not None else None
        if (shared_max is None or start_time >= shared_max) and (piece_max is None or start_time >= piece_max):
            return None
    for done, finish in batch_finished["entries"]:
        related = done["piece_id"] is None or piece_id is None or done["piece_id"] == piece_id
        if related and done["seq"] < seq and start_time < finish:
            return issue("locked_predecessor_finish_conflict",
                f"{held.text}，但同批前道第 {done['seq']} 道（{done['op_type_name']}）实际 {_time(finish)} 才完工，"
                "晚于这个安排的开工，排产会被拦下。" + held.action("到现场记录核对前道的实际完工时间"))
    return None


def _seed_problem(context: _Context, held: _Held, op):
    """与候选采用逐行复核同一顺序：先资料和资格、物料和齐套日期，再按自制外协核对占用和时长。"""
    finish = _finish_problem(context, held, op)
    if finish is not None:
        return finish
    seed = held.seed
    batch = context.batches[op["batch_id"]]
    raw = dict(op, machine_id=seed["machine_id"], operator_id=seed["operator_id"])
    problem = arrangement_problem(context.checks, batch, raw, seed["start_time"], context.settings)
    if problem is not None:
        return (_resource_problem(held, problem.gaps) if problem.code == "resource_invalid"
                else _release_problem(held, batch, problem))
    if seed["source"] == "internal":
        return _timing_problem(context, held, op, batch)
    return _external_problem(context, held, op)


def _cycle_problem(held: _Held, cycle):
    """合并外协组已有实际周期 ``cycle``（开始, 结束）时，同组未报工成员的保留安排必须与它一致，否则排产会拒绝整次计算。"""
    seed = held.seed
    if (seed["start_time"], seed["end_time"]) == cycle:
        return None
    start, end = cycle
    head = f"合并外协组已按报工确认实际周期 {_time(start)} 至 {_time(end)}，但同组"
    return issue("external_cycle_locked_conflict", head + held.text + "，排产会原样保留它，和实际周期对不上，排产会被拦下。"
                 f"请到现场记录核对同组报工的实际时间；报工无误时，请{_SHORTEN}。")


def _skipped_freeze(held, batches):
    if not held.skipped_batch_ids:
        return []
    refs = {row["batch_id"]: row["ref"] for row in batches}
    message = (f"这批后面工序的原安排在不重排时段（{window_label(held.hold_window)}）内，但前面还有没报工的工序原安排"
               "排在排产起日之前，或者还没排过，整批前后顺序保不住，这次这批不保留原安排，会和其它工序一起重排。"
               "如前道其实已经开工或做完，请先到现场记录登记报工再排产，就能保留后道的原安排。")
    return [issue("freeze_window_skipped", message, batch_ref=refs[batch_id], batch_id=batch_id)
            for batch_id in sorted(held.skipped_batch_ids)]


def _held(facts, version, operations, held_ids, *, start, hold_window_bounds):
    return held_arrangements(
        prev_version=version, facts=facts, start_dt=start,
        reschedulable_operations=[stored_batch_operation(op) for op in operations if op["id"] in held_ids],
        hold_window=hold_window_bounds)


def _marks(seeds):
    """{工序: 保留标记}：排产检查结果里每道工序 held 字段的来源。"""
    return {seed["op_id"]: {"basis": "hold_window",
                            "start": seed["start_time"].isoformat(), "end": seed["end_time"].isoformat()} for seed in seeds}


def held_arrangement_reasons(facts, checks, settings, version, batches, operations, held_ids, cycles,
                             *, start, hold_window_bounds):
    """返回 (阻断原因, 提醒, {工序: 保留标记}, 保留安排结果)。

    held_ids 是这次要重排的工序（资料有效、自动分配待补）加上合并外协组派生保留的成员，与排产计算查不重排时段的范围一致；
    cycles 是这些成员的实际周期（开始, 结束）；其余外协按现在的外协周期、零工时按现在的班次、分件按每件数量复核，与采用同口径；
    已完工前道的实际完工按 facts.execution_projections 核对；start 是这次排产输入准入时定型的排产起日 00:00（``AdmittedRunInput.dates.start``）。
    """
    # 没有可重排工序时未求值；不重排时段未启用时直接返回配置停用结果。
    if not held_ids:
        return [], [], {}, NOT_HELD
    if hold_window_bounds is None:
        return [], [], {}, DISABLED_BY_CONFIG
    by_id = {op["id"]: op for op in operations}
    try:
        held_obj = _held(facts, version, operations, held_ids, start=start, hold_window_bounds=hold_window_bounds)
        seeds = held_obj.seed_results
        if not seeds:
            return [], _skipped_freeze(held_obj, batches), {}, held_obj
        held_operators = (
            {seed["operator_id"] for seed in seeds if seed["operator_id"] is not None}
            | {op["operator_id"] for op in operations if op["operator_id"] is not None}
        )
        context = _Context(
            checks,
            facts.calendar(held_operators),
            held_machine_downtimes(seeds, facts=facts),
            settings,
            batches,
            _completed(facts, operations),
        )
        blockers = _seed_blockers(facts, context, seeds, by_id, held_obj.hold_window, cycles)
    except CandidateRunInputError as exc:
        return [facts.public_issue(item, by_id[item["op_id"]]) if item.get("op_id") in by_id else item for item in exc.issues], [], {}, None
    # 合并外协组成员只在不在保留安排里时才由排产按实际周期派生、排产照常出结果；全都在保留安排里排产会直接停下。
    if held_ids <= held_obj.frozen_op_ids:
        blockers.append(_all_held())
    return blockers, _skipped_freeze(held_obj, batches), _marks(seeds), held_obj


def _seed_blockers(facts, context: _Context, seeds, by_id, window, cycles):
    blockers = []
    for seed in seeds:
        held = _Held(seed, window)
        op = by_id[seed["op_id"]]
        problem = _cycle_problem(held, cycles[op["id"]]) if op["id"] in cycles else _seed_problem(context, held, op)
        if problem is not None:
            blockers.append(facts.public_issue(problem, op))
    return blockers


def held_execution_overlap_reasons(
    facts,
    operations,
    held_obj,
    outside_occupancies,
    closed_selected,
    *,
    active_held_op_ids,
):
    """不重排保留安排撞上所选执行种子或范围外已知实占时，在排产检查阶段即精准指出冲突工序与时段。"""
    if held_obj is None:
        return []
    active_seeds = [seed for seed in held_obj.seed_results if seed["op_id"] in active_held_op_ids]
    if not active_seeds:
        return []
    actual_timelines = proven_actual_resource_timelines(
        facts, operations, closed_selected, outside_occupancies
    )
    conflicts = find_held_occupancy_conflicts(active_seeds, actual_timelines)
    if not conflicts:
        return []
    by_id = {op["id"]: op for op in operations}
    window = held_obj.hold_window
    blockers = []
    for seed in active_seeds:
        conflict = conflicts.get(seed["op_id"])
        if conflict is None:
            continue
        held = _Held(seed, window)
        resource_label = (
            f"设备 {conflict.resource_id}"
            if conflict.resource_kind == "machine_id"
            else f"人员 {conflict.resource_id}"
        )
        actual_span = f"{_time(conflict.other_start)} 至 {_time(conflict.other_end)}"
        problem = issue(
            "locked_execution_resource_overlap",
            f"{held.text}，但{resource_label}在 {actual_span} 已有实际生产占用。"
            + _KEEP
            + held.action("核对现场记录"),
        )
        blockers.append(facts.public_issue(problem, by_id[seed["op_id"]]))
    return blockers


def _all_held():
    """要重排的工序全都原样保留时，排产计算没有可排的工序会直接停下；排产检查先说清楚。"""
    return issue("all_tasks_held", "选中批次里要排的工序都落在不重排时段里，排产会原样保留它们，这次没有可以重新排的工序，"
                 f"排产会直接停下。请多勾选要排的批次，或{_SHORTEN}。")
