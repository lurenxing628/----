"""从在用底盘排程行物化保留种子的唯一原语（供钉死批次、不重排时段与 A/B 底盘保留共用）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence
from core.services.scheduler.run.fixed_topology import RetentionTopology
from core.shared.local_datetime import row_interval

BATCH_PINNED_SEED_SOURCE = "batch_pinned"
FREEZE_WINDOW_SEED_SOURCE = "freeze_window"
BASELINE_FILL_SEED_SOURCE = "baseline_fill"


@dataclass(frozen=True)
class BaselineFillIndex:
    """单次构建的原开工时刻、原槽区间、人机、批次与已受理工艺关系（零重复扫描 ``plan_rows``）。"""

    retainable_op_ids: FrozenSet[int]
    start_by_op_id: Mapping[int, datetime]
    interval_by_op_id: Mapping[int, Tuple[datetime, datetime]]
    machine_by_op_id: Mapping[int, Optional[str]]
    operator_by_op_id: Mapping[int, Optional[str]]
    batch_id_by_op_id: Mapping[int, str]
    topology: RetentionTopology


def _released_closure(
    initial: AbstractSet[int],
    topology: RetentionTopology,
    *,
    stop_op_ids: AbstractSet[int],
) -> Set[int]:
    """沿真实后继与合并外协组一遍 O(N+E) 释放闭包：可穿过中间非保留工序，每个外协组整组只展开一次；
    命中 ``stop_op_ids`` 的节点及任一成员命中 ``stop_op_ids`` 的合并外协整组截断传播，起点 ``initial`` 本身不截断。"""
    blocked_groups: Set[Any] = set()
    if stop_op_ids and topology.group_by_op_id:
        for oid in stop_op_ids:
            group = topology.group_by_op_id.get(oid)
            if group is not None:
                blocked_groups.add(group)
    released = set(initial)
    queue = list(initial)
    expanded_groups: Set[Any] = set()
    while queue:
        oid = queue.pop()
        for succ in topology.successor_ids_by_op_id[oid]:
            if succ in released or succ in stop_op_ids:
                continue
            succ_group = topology.group_by_op_id.get(succ)
            if succ_group is not None and succ_group in blocked_groups:
                continue
            released.add(succ)
            queue.append(succ)
        group = topology.group_by_op_id.get(oid)
        if group is not None and group not in expanded_groups:
            expanded_groups.add(group)
            if group not in blocked_groups:
                for member in topology.ops_by_group[group]:
                    if member not in released:
                        released.add(member)
                        queue.append(member)
    return released


def build_baseline_fill_index(
    retainable_op_ids: FrozenSet[int],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    topology: RetentionTopology,
) -> BaselineFillIndex:
    start_by_op: Dict[int, datetime] = {}
    interval_by_op: Dict[int, Tuple[datetime, datetime]] = {}
    machine_by_op: Dict[int, Optional[str]] = {}
    operator_by_op: Dict[int, Optional[str]] = {}
    batch_id_by_op: Dict[int, str] = {}
    for oid in retainable_op_ids:
        row = plan_rows[oid]
        start, end = row_interval(row)
        start_by_op[oid] = start
        interval_by_op[oid] = (start, end)
        machine_by_op[oid] = row["machine_id"]
        operator_by_op[oid] = row["operator_id"]
        batch_id_by_op[oid] = row["batch_id"]
    return BaselineFillIndex(
        retainable_op_ids=retainable_op_ids,
        start_by_op_id=start_by_op,
        interval_by_op_id=interval_by_op,
        machine_by_op_id=machine_by_op,
        operator_by_op_id=operator_by_op,
        batch_id_by_op_id=batch_id_by_op,
        topology=topology,
    )


def closed_fill_set(
    index: BaselineFillIndex,
    *,
    retained_op_ids: FrozenSet[int],
    release_roots: AbstractSet[int],
    stop_op_ids: AbstractSet[int],
) -> FrozenSet[int]:
    """从 ``retained_op_ids`` 沿真实后继与合并外协组释放 ``release_roots``（遇 ``stop_op_ids`` 截断），返回闭合的底盘保留集合。"""
    if not retained_op_ids or not release_roots:
        return retained_op_ids
    return retained_op_ids - _released_closure(release_roots, index.topology, stop_op_ids=stop_op_ids)


def materialize_baseline_retention_seeds(
    selected_op_ids: Iterable[int],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    op_by_id: Mapping[int, Any],
    seed_source: str,
    intervals_by_op_id: Optional[Mapping[int, Tuple[datetime, datetime]]] = None,
) -> List[Dict[str, Any]]:
    """把 ``selected_op_ids`` 在上一版在用底盘排程行里的原安排统一物化为保留种子。

    - 起止与人机沿用 ``plan_rows[oid]``（上游已解码过区间时通过 ``intervals_by_op_id`` 直接复用）；
    - 零时长行直接从该排程行构造点事件见证（``SchedulePointEvidence``），不再回扫整版或同原行自比；
    - 输出按 ``(start_time, op_id)`` 排序。
    """
    results: List[Dict[str, Any]] = []
    for raw_oid in selected_op_ids:
        oid = int(raw_oid)
        op = op_by_id[oid]
        row = plan_rows[oid]
        start, end = row_interval(row) if intervals_by_op_id is None else intervals_by_op_id[oid]
        result: Dict[str, Any] = {
            "op_id": oid,
            "op_code": op.op_code,
            "batch_id": op.batch_id,
            "seq": op.seq,
            "machine_id": row["machine_id"],
            "operator_id": row["operator_id"],
            "start_time": start,
            "end_time": end,
            "source": op.source,
            "op_type_name": op.op_type_name,
            "op_type_id": op.op_type_id,
            "seed_source": seed_source,
        }
        if start == end:
            result["_point_evidence"] = SchedulePointEvidence(
                op_id=oid,
                machine_id=row["machine_id"],
                operator_id=row["operator_id"],
                at=start,
                setup_hours=row["setup_hours"],
                unit_hours=row["unit_hours"],
                quantity=row["quantity"],
            )
        results.append(result)
    results.sort(key=lambda item: (item["start_time"], item["op_id"]))
    return results


def select_pinned_op_ids(
    operations: Sequence[Any],
    *,
    pinned_batch_ids: AbstractSet[str],
    plan_rows: Mapping[int, Mapping[str, Any]],
) -> FrozenSet[int]:
    """钉死批次选择规则：该批在上一版在用底盘排程行里有原安排的全部待排工序。

    上一版无原安排的工序（待料延后或后补工序）不在 ``plan_rows`` 中，按真实拓扑照常重排；
    已完工、在制续占、已暂停与已结案工序由调用方先从 ``operations`` 剔除（执行事实优先于钉死）。
    """
    if not pinned_batch_ids or not plan_rows:
        return frozenset()
    return frozenset(
        int(op.id)
        for op in operations
        if op.batch_id in pinned_batch_ids and int(op.id) in plan_rows
    )


def build_pinned_batch_seeds(
    operations: Sequence[Any],
    *,
    pinned_batch_ids: AbstractSet[str],
    plan_rows: Mapping[int, Mapping[str, Any]],
) -> Tuple[FrozenSet[int], List[Dict[str, Any]]]:
    """选出并物化钉死批次的保留种子，返回 ``(pinned_op_ids, seed_results)``。"""
    pinned_op_ids = select_pinned_op_ids(
        operations,
        pinned_batch_ids=pinned_batch_ids,
        plan_rows=plan_rows,
    )
    if not pinned_op_ids:
        return frozenset(), []
    op_by_id = {int(op.id): op for op in operations}
    seeds = materialize_baseline_retention_seeds(
        pinned_op_ids,
        plan_rows=plan_rows,
        op_by_id=op_by_id,
        seed_source=BATCH_PINNED_SEED_SOURCE,
    )
    return pinned_op_ids, seeds


def select_baseline_fill_op_ids(
    to_schedule_operations: Sequence[Any],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    paused_op_ids: AbstractSet[int],
) -> FrozenSet[int]:
    """底盘保留选择规则：硬底之外、非暂停且在上一版在用底盘排程行里有原安排的全部可释放老工序。"""
    if not to_schedule_operations or not plan_rows:
        return frozenset()
    return frozenset(
        int(op.id)
        for op in to_schedule_operations
        if int(op.id) in plan_rows and int(op.id) not in paused_op_ids
    )
