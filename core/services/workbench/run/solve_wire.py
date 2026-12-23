"""排产求解请求（CMD_SOLVE）的宿主编码：一次排产的业务准备（``PreparedBusinessInput``）无损编成一帧 ``SolveRequest``，
连同把线上下标译回永久键的身份目录（``SolveDirectory``）一起交出。

编码只读 Python 已经算好的事实（业务准备与它的种子、捕获的资源、日历与停机表、执行事实、在用底盘），
不重算、不近似，零 SQLite 写；它必须在调用方仍持有的读快照里执行，返回值只含整数、布尔与永久键，不再引用连接。

逐表口径（Go 内核按同一口径读）：

- 目录：批次是业务准备的在排批次（剔除整批结案），按批次号升序；工序是这些批次的全部处置行，按 OpID 升序；机台是
  在用设备与任一处被引用的设备（有效预设、种子与分段、底盘候选、范围外占用、换型背景、可用时刻不明），人员同理，都按永久键
  升序、日历行带真实状态（停用、已删除照实）；工种是全部工序行、范围外占用、换型背景的工种与目录设备能做的全部工种；
  合并外协组按组身份 (批次, 组, 分件) 升序；分件身份是 (批次, 分件号)。
- SolveOps：Role 由硬底种子（HardSeed）、硬底待排（Pending）与其余处置行（Inactive，跳过行）定；有效预设取业务准备
  的保留预设（``PreparedBusinessInput.presets``，Pending 与 HardSeed 都编，Inactive 行无预设）；WorkUs 待排自制取本次排槽
  标准工时（``slot_standard_us``，暂停余段按剩余件数）、单道外协取 ``ext_us``，硬底自制种子、合并外协成员与 Inactive 恒为 0
  （内核只读待排行的工时）；MaterialDay 取处置行；ExecRelease 取暂停工序执行事实的放行时刻，FirstStart 取执行事实首次
  实开；前道按宿主前道列表原序（普通链也发）；工艺序取真实工艺关系的 (批次, 工序号, 工序) 序（``RetentionTopology.order``）。
- SolveExtGroups 的整组周期取冻结外协记录 ``total_us``（同组成员同一份组周期）；SolveBatches 的 BaseUs = max(起点, 齐套门槛
  开启时的齐套日零点)，InChassis 是活跃底盘批次（底盘批次减整批结案）；BaselineFinish 只给活跃底盘批次，是底盘版本里不含延后
  行的最晚完工（``baseline_batch_finishes``）。
- 资质四表：设备工种编目录内全部设备的完整能力（停用照编，内核按日历状态判）；授权编两端都在目录里的人机行（主操、
  技能等级照实）；人员技能声明每个目录人员恰好一行（不在资料里的人员记未声明），技能编工种目录里的工种。
- SolveSeeds 按硬底种子原序，首次遍历时一次定型 (Kind, 分段)，资源目录、日历视界、SolveSeeds 与 SolveSeedSegs 共用：Kind 按
  种子来源，基准类别是组实际推导（``basis_kind_by_op_id``，同组实绩派生的未报工成员，含钉死与不重排时段保留的成员）的恒为
  GroupDerived；自制种子带原安排设备人员。分段取执行事实的历史段（``execution_resource_segments``，多段照原样）：正长自制的
  Completed 下发全部已闭合历史实占，Continuation 在其后追加一次种子自身的未来续占尾段（种子起止与设备人员，没有闭合历史时就是
  这唯一一段）；外协（含 GroupDerived）、零长自制、Pinned 与 HoldWindow 没有分段。
- SolveFills：有活跃底盘时按 ``select_baseline_fill_op_ids`` 选出的候选，按 (StartUs, OpIdx) 升序，起止与设备人员照实取底盘行。
- 日历视界覆盖窗口、全部交期、种子/分段/底盘候选/范围外/背景/首开/放行/批次起点时刻与到料日，流式读各表已编码的行（时刻取
  整数微秒所在日，交期与到料日取纪元日），再按目录机台的有效停机行扩展；同一趟扫描选出与视界相交的停机行（原样下发，
  内核按机台排序合并）。
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from fractions import Fraction
from itertools import chain
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Set, Tuple, cast

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import DowntimeInputRow, RcMachineTypeInputRow, RcOperatorInputRow, RcSkillInputRow
from core.models.duration import DAY_US
from core.models.enums import SKILL_LEVEL_RANKS, ScheduleBasisKind, SortStrategy
from core.models.schedule_arrangement import is_point_work
from core.models.target_quantity import target_quantity
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.services.workbench.facts.calendar_days import epoch_day
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.eval_frame import EvalCalendar
from core.services.workbench.run.baseline_retention_seeds import select_baseline_fill_op_ids
from core.shared.local_datetime import datetime_to_us
from core.shared.stored_dates import require_optional_date, require_optional_datetime

from .input_effort import slot_standard_us
from .input_execution import machine_changeover_background

#: Weighted 策略权重量化后的到期权重刻度（``quantize_weights``）。
WEIGHT_SCALE = 160

#: 宿主配置值 → 线上枚举。解码（``solve_outcome``）按同一张表反译卡头来源，不另立第二份。
SORT_STRATEGY_CODES = {
    SortStrategy.PRIORITY_FIRST: wire_codec.SOLVE_SORT_PRIORITY,
    SortStrategy.DUE_DATE_FIRST: wire_codec.SOLVE_SORT_DUE,
    SortStrategy.WEIGHTED: wire_codec.SOLVE_SORT_WEIGHTED,
    SortStrategy.FIFO: wire_codec.SOLVE_SORT_FIFO,
}
DISPATCH_MODE_CODES = {"batch_order": wire_codec.SOLVE_DISPATCH_BATCH_ORDER, "sgs": wire_codec.SOLVE_DISPATCH_SGS}
DISPATCH_RULE_CODES = {
    "slack": wire_codec.SOLVE_RULE_SLACK,
    "cr": wire_codec.SOLVE_RULE_CR,
    "atc": wire_codec.SOLVE_RULE_ATC,
}
OBJECTIVE_CODES = {
    "min_overdue": wire_codec.SOLVE_OBJ_MIN_OVERDUE,
    "min_tardiness": wire_codec.SOLVE_OBJ_MIN_TARDINESS,
    "min_weighted_tardiness": wire_codec.SOLVE_OBJ_MIN_WEIGHTED_TARDINESS,
    "min_changeover": wire_codec.SOLVE_OBJ_MIN_CHANGEOVER,
}
DEPTH_TIER_CODES = {
    "fast": wire_codec.SOLVE_DEPTH_FAST,
    "standard": wire_codec.SOLVE_DEPTH_STANDARD,
    "deep": wire_codec.SOLVE_DEPTH_DEEP,
}
_PRIORITIES = {
    "critical": wire_codec.SOLVE_PRIORITY_CRITICAL,
    "urgent": wire_codec.SOLVE_PRIORITY_URGENT,
    "normal": wire_codec.SOLVE_PRIORITY_NORMAL,
}
_ALGO_MODES = {"greedy": wire_codec.SOLVE_ALGO_GREEDY, "improve": wire_codec.SOLVE_ALGO_IMPROVE}
_SEED_KINDS = {
    "execution_fact": wire_codec.SOLVE_SEED_COMPLETED,
    "wip_continuation": wire_codec.SOLVE_SEED_CONTINUATION,
    "batch_pinned": wire_codec.SOLVE_SEED_PINNED,
    "freeze_window": wire_codec.SOLVE_SEED_HOLD_WINDOW,
}
_SEGMENTED_KINDS = (wire_codec.SOLVE_SEED_COMPLETED, wire_codec.SOLVE_SEED_CONTINUATION)


# ---------------------------------------------------------------------------------------------------------------------
# 量化器、日历视界与底盘完工基准


def quantize_weights(priority_weight: float, due_weight: float) -> Tuple[int, int]:
    """Weighted 策略权重 (p, d) 严格保序量化成 (T, 160)。

    批次得分 p·PS + d·DS 只在两两比较里用：PS ∈ {100, 60, 20} 使 ΔPS ∈ 40·{0, ±1, ±2}，DS ∈ [0, 100] 使 ΔDS ∈ [-100, 100]。
    d > 0 时 sign(p·ΔPS + d·ΔDS) = sign(k·x/2 + ΔDS)（ΔPS = 40k，x = 80p/d），量化后是 sign(k·(T/2)/2 + ΔDS)；只要 T/2 相对
    [0, 200] 里每个整数的位置与 x 相同，全部比较同号：x 是整数 n 取 T = 2n，落在 (n, n+1) 取 T = 2n+1，大于 200 取 401。
    d = 0 时只剩优先级：p > 0 取 (1, 0)，p = 0（全平）取 (0, 0)。p、d 按 float 的精确二进制有理数计算。
    """
    p, d = Fraction(priority_weight), Fraction(due_weight)
    if d == 0:
        return (1 if p > 0 else 0), 0
    x = 80 * p / d
    if x > 200:
        return 401, WEIGHT_SCALE
    n = math.floor(x)
    return (2 * n if x == n else 2 * n + 1), WEIGHT_SCALE


def solve_calendar_horizon(
    *,
    window_start: datetime,
    window_end_exclusive: datetime,
    due_days: Iterable[int],
    days: Iterable[int],
    downtimes: Iterable[Tuple[int, int, int]],
) -> Tuple[int, int, List[DowntimeInputRow]]:
    """一帧日历视界 [CalFirstDay, CalLastDay]（纪元日）与视界里的停机行。``due_days`` 是各批次的交期日，``days`` 是帧内各表
    已编码时刻所在日与到料日（都是纪元日），``downtimes`` 是目录机台上的停机段 (机台下标, 起点微秒, 终点微秒)；三者都只遍历
    一次。

    首日：派工评分对早于窗口的历史交期查 ``working_us_between``（端点落在交期日次日零点），A 卡与证明会查早于窗口的底盘
    原安排、种子与历史段，所以首日取窗口起日、各交期日 + 1 与 ``days`` 的最早日三者的最小者再减 1（交期未指定的
    9999-12-31 远晚于窗口起日，取不中）。
    末日：内核每次推进都从推进起点日起看 ``MAX_CALENDAR_DATES`` 天，起点不晚于锚日（窗口止日次日与 ``days`` 的最晚日）
    或其推进途中跨过的停机结束；与视界相交的停机结束日更晚时扩展锚日。停机按起点升序扫一遍即得不动点，同一趟里与视界相交
    的停机段（端点不裁，RowID 0）按扫描序成为停机行（内核按机台分桶排序合并，不读行序）。
    """
    earliest, anchor = epoch_day(window_start.date()), epoch_day(window_end_exclusive.date())
    for day in days:
        if day < earliest:
            earliest = day
        if day > anchor:
            anchor = day
    first = min(earliest, min((due + 1 for due in due_days), default=earliest)) - 1
    low = first * DAY_US
    rows = []
    for machine_idx, start_us, end_us in sorted(downtimes, key=lambda segment: segment[1]):
        if start_us >= (anchor + MAX_CALENDAR_DATES) * DAY_US:
            break
        if end_us > low:
            anchor = max(anchor, end_us // DAY_US)
            rows.append(DowntimeInputRow(machine_idx, start_us, end_us, 0))
    return first, anchor + MAX_CALENDAR_DATES - 1, rows


def baseline_batch_finishes(facts: Any, version: int) -> Dict[str, int]:
    """正式版本 ``version`` 各批次不含延后行的最晚完工微秒（底盘批次的完工基准，只读这一版自有的归档）。"""
    archive = facts.capture.version_archive_scope(version)
    deferred_batches = {row["batch_id"] for row in archive.deferred.values()}
    finishes: Dict[str, int] = {}
    for row in archive.rows:
        bid = row["batch_id"]
        if bid in deferred_batches:
            continue
        end_us = row["end_us"]
        if bid not in finishes or end_us > finishes[bid]:
            finishes[bid] = end_us
    return finishes


# ---------------------------------------------------------------------------------------------------------------------
# 编码


class SolveDirectory(NamedTuple):
    """一帧的身份目录：线上下标 → 永久键。``fill_op_ids`` 是 FillIdx → OpID。"""

    op_ids: Tuple[int, ...]
    batch_ids: Tuple[str, ...]
    machines: Tuple[str, ...]
    operators: Tuple[str, ...]
    fill_op_ids: Tuple[int, ...]


class EncodedSolve(NamedTuple):
    request: wire_codec.SolveRequest
    directory: SolveDirectory


def _index(keys: Iterable[Any]) -> Dict[Any, int]:
    return {key: index for index, key in enumerate(keys)}


def _ref(directory: Mapping[Any, int], key: Any) -> Tuple[bool, int]:
    return (False, 0) if key is None else (True, directory[key])


def _instant(value: Optional[datetime]) -> Tuple[bool, int]:
    return (False, 0) if value is None else (True, datetime_to_us(value))


def _group_key(group: Any) -> Tuple[str, ...]:
    return tuple("" if part is None else str(part) for part in group)


def _add_present(keys: Set[str], key: Optional[str]) -> None:
    if key is not None:
        keys.add(key)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day)


def _seed_shape(
    seed: Mapping[str, Any], *, basis_kind_by_op_id: Mapping[int, str], execution_facts: Mapping[int, Any]
) -> Tuple[int, Tuple[Tuple[datetime, datetime, str, str], ...]]:
    """种子的 (Kind, 分段) 一次定型（口径见模块说明）。"""
    op_id = seed["op_id"]
    if basis_kind_by_op_id[op_id] == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value:
        return wire_codec.SOLVE_SEED_GROUP_DERIVED, ()
    kind = _SEED_KINDS[seed["seed_source"]]
    if seed["source"] != "internal" or seed["start_time"] >= seed["end_time"] or kind not in _SEGMENTED_KINDS:
        return kind, ()
    history = execution_facts[op_id].execution_resource_segments
    if kind == wire_codec.SOLVE_SEED_CONTINUATION:
        return kind, (*history, (seed["start_time"], seed["end_time"], seed["machine_id"], seed["operator_id"]))
    return kind, history


def encode_solve_request(business: Any) -> EncodedSolve:
    """业务准备 ``business`` 的一帧 CMD_SOLVE（口径见模块说明）；改进搜索的深度档取本次配置的 ``search_depth_tier``。"""
    facts = business.facts
    cfg = business.config
    guard = business.execution_guard
    topology = business.topology
    checks = facts.checks()
    seeds = business.seeds.seed_results
    seed_ids = {seed["op_id"] for seed in seeds}
    pending_ids = {op.id for op in business.seeds.to_schedule}
    solve_batch_map = {bid: b for bid, b in business.batches.items() if bid not in business.closed_out_batch_ids}
    batch_ids = tuple(sorted(solve_batch_map))
    chassis = facts.active_chassis_scope(business.baseline_version)
    active_chassis = chassis.batch_ids - business.closed_out_batch_ids
    rows = sorted(
        (row for row in business.dispositions if row["batch_id"] in solve_batch_map), key=lambda row: row["op_id"]
    )
    op_ids = tuple(row["op_id"] for row in rows)
    op_by_id = {op.id: op for op in business.operations}
    presets = business.presets
    roles = {
        op_id: wire_codec.SOLVE_OP_HARD_SEED
        if op_id in seed_ids
        else wire_codec.SOLVE_OP_PENDING
        if op_id in pending_ids
        else wire_codec.SOLVE_OP_INACTIVE
        for op_id in op_ids
    }
    execution_facts = guard.execution_facts
    shapes = [
        _seed_shape(seed, basis_kind_by_op_id=business.basis_kind_by_op_id, execution_facts=execution_facts)
        for seed in seeds
    ]

    # 底盘候选
    fill_ids = (
        select_baseline_fill_op_ids(
            business.seeds.to_schedule, plan_rows=chassis.plan_rows, paused_op_ids=guard.execution_paused_op_ids
        )
        if active_chassis
        else frozenset()
    )
    fills = sorted((chassis.plan_rows[op_id]["start_us"], op_id) for op_id in fill_ids)
    baseline_finishes = baseline_batch_finishes(facts, business.baseline_version) if active_chassis else {}

    # 目录
    resources = facts.capture.resource_facts()
    outside = guard.historical_occupancies
    background = machine_changeover_background(facts, business.execution_projections)
    unproven_machines, unproven_operators = guard.unproven_machine_ids, guard.unproven_operator_ids
    machines: Set[str] = set(resources.active_machine_ids) | unproven_machines
    operators: Set[str] = {key for key, row in resources.operators.items() if row["status"] == "active"}
    operators |= unproven_operators
    for op_id in op_ids:
        if roles[op_id] != wire_codec.SOLVE_OP_INACTIVE:
            preset = presets[op_id]
            _add_present(machines, preset.kept_machine_id)
            _add_present(operators, preset.kept_operator_id)
    for seed, (_kind, segments) in zip(seeds, shapes):
        _add_present(machines, seed["machine_id"])
        _add_present(operators, seed["operator_id"])
        for _start, _end, machine, operator in segments:
            machines.add(machine)
            operators.add(operator)
    for _start_us, op_id in fills:
        plan_row = chassis.plan_rows[op_id]
        _add_present(machines, plan_row["machine_id"])
        _add_present(operators, plan_row["operator_id"])
    for occ in outside:
        machines.add(occ.machine_id)
        operators.add(occ.operator_id)
    machines.update(background)
    machine_keys, operator_keys = tuple(sorted(machines)), tuple(sorted(operators))
    machine_index, operator_index = _index(machine_keys), _index(operator_keys)
    # 目录设备按下标能做的全部工种；已删除的设备不在资料里，没有能力。
    machine_types = [checks.machine_types.get(key, ()) for key in machine_keys]
    work_type_set = {op_by_id[op_id].op_type_id for op_id in op_ids if op_by_id[op_id].op_type_id}
    work_type_set.update(occ.op_type_id for occ in outside if occ.op_type_id)
    work_type_set.update(seg.op_type_id for segs in background.values() for seg in segs if seg.op_type_id)
    work_type_set.update(work_type for types in machine_types for work_type in types)
    work_type_index = _index(sorted(work_type_set))
    group_of = {op_id: topology.group_by_op_id[op_id] for op_id in op_ids if op_id in topology.group_by_op_id}
    groups = sorted(set(group_of.values()), key=_group_key)
    group_index = _index(groups)
    piece_index = _index(
        sorted(
            {
                (op_by_id[op_id].batch_id, op_by_id[op_id].piece_id)
                for op_id in op_ids
                if op_by_id[op_id].piece_id is not None
            }
        )
    )
    batch_index, op_index = _index(batch_ids), _index(op_ids)

    # 工序行与前道
    ref_rank = _index(sorted(row["operation_ref"] for row in rows))
    order_rank = _index(op_id for op_id in topology.order if op_id in op_index)
    solve_ops, solve_preds = [], []
    for row in rows:
        op_id = row["op_id"]
        op, role = op_by_id[op_id], roles[op_id]
        external = op.source == "external"
        group = group_of.get(op_id)
        batch = business.batches[op.batch_id]
        if role == wire_codec.SOLVE_OP_INACTIVE:
            machine_id = operator_id = None
            work_us = 0
        else:
            machine_id, operator_id = presets[op_id]
            if external:
                work_us = 0 if group is not None else cast(int, op.ext_us)
            elif role == wire_codec.SOLVE_OP_PENDING:
                work_us = slot_standard_us(op, batch, execution_facts)
            else:
                work_us = 0
        material = row["material_ready_date"]
        material_day = None if material is None else date.fromisoformat(material)
        release_at = execution_facts[op_id].pause_release_at if op_id in guard.execution_paused_op_ids else None
        fact = execution_facts.get(op_id)
        first_start = None if fact is None else fact.first_actual_start
        preds = topology.predecessor_ids_by_op_id[op_id]
        solve_preds.extend(wire_codec.SolvePredRow(op_index[pred]) for pred in preds)
        solve_ops.append(
            wire_codec.SolveOpRow(
                batch_index[op.batch_id],
                op_id,
                op.seq,
                ref_rank[row["operation_ref"]],
                order_rank[op_id],
                role,
                external,
                is_point_work(op.source, op.setup_us, op.unit_us, target_quantity(op.piece_id, batch.quantity)[1]),
                *_ref(work_type_index, op.op_type_id or None),
                *_ref(group_index, group),
                *_ref(piece_index, None if op.piece_id is None else (op.batch_id, op.piece_id)),
                *_ref(machine_index, machine_id),
                *_ref(operator_index, operator_id),
                work_us,
                material_day is not None,
                0 if material_day is None else epoch_day(material_day),
                *_instant(release_at),
                *_instant(first_start),
                len(preds),
            )
        )
    ext_groups = [
        wire_codec.SolveExtGroupRow(facts.external_contexts[min(topology.ops_by_group[group])]["total_us"])
        for group in groups
    ]

    # 批次
    solve_batches = []
    for bid in batch_ids:
        batch = solve_batch_map[bid]
        due = require_optional_date(batch.due_date, field="due_date")
        created = require_optional_datetime(batch.created_at, field="created_at")
        in_chassis = bid in active_chassis
        base = business.start
        if business.readiness_gate_enabled:
            ready = require_optional_date(batch.ready_date, field="ready_date")
            if ready is not None:
                base = max(base, _midnight(ready))
        finish = baseline_finishes.get(bid) if in_chassis else None
        solve_batches.append(
            wire_codec.SolveBatchRow(
                _PRIORITIES[batch.priority],
                due is not None,
                0 if due is None else epoch_day(due),
                *_instant(created),
                datetime_to_us(base),
                in_chassis,
                finish is not None,
                0 if finish is None else finish,
            )
        )

    # 种子
    solve_seeds, solve_seed_segs = [], []
    for seed, (kind, segments) in zip(seeds, shapes):
        internal = seed["source"] == "internal"
        solve_seeds.append(
            wire_codec.SolveSeedRow(
                op_index[seed["op_id"]],
                kind,
                *_ref(machine_index, seed["machine_id"] if internal else None),
                *_ref(operator_index, seed["operator_id"] if internal else None),
                datetime_to_us(seed["start_time"]),
                datetime_to_us(seed["end_time"]),
                len(segments),
            )
        )
        solve_seed_segs.extend(
            wire_codec.SolveSeedSegRow(
                machine_index[machine], operator_index[operator], datetime_to_us(start), datetime_to_us(end)
            )
            for start, end, machine, operator in segments
        )
    solve_fills = []
    for start_us, op_id in fills:
        plan_row = chassis.plan_rows[op_id]
        solve_fills.append(
            wire_codec.SolveFillRow(
                op_index[op_id],
                start_us,
                plan_row["end_us"],
                *_ref(machine_index, plan_row["machine_id"]),
                *_ref(operator_index, plan_row["operator_id"]),
            )
        )
    solve_unproven = sorted(
        [wire_codec.SolveUnprovenRow(False, machine_index[key]) for key in unproven_machines]
        + [wire_codec.SolveUnprovenRow(True, operator_index[key]) for key in unproven_operators]
    )
    solve_outside = [
        wire_codec.SolveOutsideRow(
            occ.op_id,
            machine_index[occ.machine_id],
            operator_index[occ.operator_id],
            *_ref(work_type_index, occ.op_type_id or None),
            datetime_to_us(occ.start_time),
            datetime_to_us(occ.end_time),
        )
        for occ in outside
    ]
    solve_bg = [
        wire_codec.SolveChangeoverBgRow(
            machine_index[machine],
            *_ref(work_type_index, seg.op_type_id or None),
            seg.op_id,
            datetime_to_us(seg.start_time),
            datetime_to_us(seg.end_time),
        )
        for machine in sorted(background, key=machine_index.__getitem__)
        for seg in background[machine]
    ]

    # 资质
    machine_type_rows = sorted(
        RcMachineTypeInputRow(idx, work_type_index[work_type])
        for idx, types in enumerate(machine_types)
        for work_type in types
    )
    authorizations = sorted(
        wire_codec.SolveAuthorizationRow(
            machine_index[row["machine_id"]],
            operator_index[row["operator_id"]],
            row["is_primary"] == "yes",
            SKILL_LEVEL_RANKS[row["skill_level"]],
        )
        for row in resources.links
        if row["machine_id"] in machine_index and row["operator_id"] in operator_index
    )
    # 资料里全部人员的技能资格（未声明为 None）；已删除的人员不在资料里，记未声明。
    qualifications = checks.qualifications
    qual_operators = [RcOperatorInputRow(qualifications.get(key) is not None) for key in operator_keys]
    qual_skills = sorted(
        RcSkillInputRow(idx, work_type_index[op_type_id])
        for key, idx in operator_index.items()
        for op_type_id in qualifications.get(key) or ()
        if op_type_id in work_type_index
    )

    # 日历与停机
    window_end = _midnight(business.end_date + timedelta(days=1))
    tables = facts.captured_tables((*CAPTURE_CALENDAR_TABLES, "MachineDowntimes"))
    instants = chain(
        (
            us
            for op in solve_ops
            for present, us in ((op.has_exec_release, op.exec_release_us), (op.has_first_start, op.first_start_us))
            if present
        ),
        (batch.base_us for batch in solve_batches),
        (
            us
            for table in (solve_seeds, solve_seed_segs, solve_fills, solve_outside, solve_bg)
            for timed in table
            for us in (timed.start_us, timed.end_us)
        ),
    )
    first_day, last_day, downtime_rows = solve_calendar_horizon(
        window_start=business.start,
        window_end_exclusive=window_end,
        due_days=(batch.due_day for batch in solve_batches if batch.has_due_day),
        days=chain((us // DAY_US for us in instants), (op.material_day for op in solve_ops if op.has_material_day)),
        downtimes=(
            (machine_index[row["machine_id"]], row["start_us"], row["end_us"])
            for row in tables["MachineDowntimes"]
            if row["status"] == "active" and row["machine_id"] in machine_index
        ),
    )
    calendar = EvalCalendar(tables.__getitem__, checks.catalogs).work.encode(
        first_day, last_day, machine_index, operator_index
    )

    priority_weight, due_weight = quantize_weights(cfg.priority_weight, cfg.due_weight)
    request = wire_codec.SolveRequest(
        algo_mode=_ALGO_MODES[cfg.algo_mode],
        search_depth_tier=DEPTH_TIER_CODES[cfg.search_depth_tier],
        objective=OBJECTIVE_CODES[cfg.objective],
        dispatch_mode=DISPATCH_MODE_CODES[cfg.dispatch_mode],
        sort_strategy=SORT_STRATEGY_CODES[cfg.sort_strategy],
        dispatch_rule=DISPATCH_RULE_CODES[cfg.dispatch_rule],
        graph_search_enabled=cfg.graph_analysis_mode == "on",
        auto_assign=cfg.auto_assign_enabled,
        priority_weight=priority_weight,
        due_weight=due_weight,
        machine_count=len(machine_keys),
        operator_count=len(operator_keys),
        window_start_us=datetime_to_us(business.start),
        window_end_excl_us=datetime_to_us(window_end),
        downtimes=downtime_rows,
        qual_machine_types=machine_type_rows,
        solve_authorizations=authorizations,
        qual_operators=qual_operators,
        qual_skills=qual_skills,
        solve_batches=solve_batches,
        solve_ops=solve_ops,
        solve_preds=solve_preds,
        solve_ext_groups=ext_groups,
        solve_seeds=solve_seeds,
        solve_seed_segs=solve_seed_segs,
        solve_fills=solve_fills,
        solve_unproven=solve_unproven,
        solve_outside=solve_outside,
        solve_changeover_bg=solve_bg,
        **calendar,
    )
    directory = SolveDirectory(
        op_ids, batch_ids, machine_keys, operator_keys, tuple(op_id for _start_us, op_id in fills)
    )
    return EncodedSolve(request, directory)
