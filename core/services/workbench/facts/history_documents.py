"""ScheduleHistory 的三份 JSON 文档与正式版本冻结执行依据的唯一编解码。

写侧只有正式计划落库一处（``plan/official_persistence.py``，经 ``canonical_json``）。每份文档在第一次
被读到时解码并准入一次，之后复用；读者用不到的文档不解码——工时账随工序数增长，计划来源只读算法摘要。
一版的待料工序、冻结历史报工分段与冻结工艺前驱是关系表（``ScheduleDeferredOperations``、
``ScheduleFrozenSegments``、``ScheduleVersionRelations``），属版本归档（``facts.version_archive``）。
节点上冻结的执行依据（``FrozenNodeExecution``）发布写入（``frozen_schedule_scalars`` /
``project_frozen_node_execution``）与回读（``frozen_node_execution_from_row``）共用这里的同一套条件，
试调采用零变化判重比的就是它。
"""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Callable, Dict, Iterable, List, Mapping, NoReturn, Optional, Sequence, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.enums import ScheduleBasisKind, SourceType
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .operation_effort_evidence import saved_operation_efforts


def _corrupt() -> NoReturn:
    raise StoredJsonCorrupt()


@dataclass(frozen=True)
class FrozenSegment:
    """正式版本归档表 ``ScheduleFrozenSegments`` 中冻结的一段本厂历史报工实占。"""

    start: datetime
    end: datetime
    machine_ref: str
    machine_label: str
    operator_ref: str
    operator_label: str
    report_ref: str


#: 一段冻结的本厂历史报工实占：``(起, 止, 设备永久编号, 人员永久编号, 报工编号)``；不含名称，设备人员改名不是执行变化。
FrozenExecutionSegment = Tuple[datetime, datetime, str, str, str]


@dataclass(frozen=True)
class FrozenNodeExecution:
    """正式版本一条排程行发布时冻结的执行依据：完工种子的首尾报工编号（``entry_report_ref`` /
    ``exit_report_ref``）、暂停余段的暂停事件编号（``pause_ref``）、在制续占的开放尾单编号
    （``continuation_report_ref``）、未完工已报工本厂工序的首开时刻（``first_actual_start``，
    ISO 文本，含零时长点报工）与本厂历史报工实占段（``segments``，保序）。"""

    entry_report_ref: Optional[str] = None
    exit_report_ref: Optional[str] = None
    pause_ref: Optional[str] = None
    continuation_report_ref: Optional[str] = None
    first_actual_start: Optional[str] = None
    segments: Tuple[FrozenExecutionSegment, ...] = ()


def frozen_schedule_scalars(exec_fact: Any, *, source: str, basis_kind: str) -> Dict[str, Any]:
    """一道工序按其执行事实 ``exec_fact``（没有为 None）写入 ``Schedule`` 表的五个冻结执行标量列：
    执行种子冻结首尾报工编号，暂停余段冻结暂停事件编号，在制续占冻结开放尾单编号，非执行种子的本厂已报工工序
    冻结首开微秒——首开与历史段分开冻结，零时长点报工开了工却不占历史段，首开不能从历史段反推。"""
    if exec_fact is None:
        return {
            "entry_report_ref": None,
            "exit_report_ref": None,
            "pause_ref": None,
            "continuation_report_ref": None,
            "first_actual_start_us": None,
        }
    seed = basis_kind == ScheduleBasisKind.EXECUTION_SEED.value
    return {
        "entry_report_ref": exec_fact.entry_report_ref if seed else None,
        "exit_report_ref": exec_fact.exit_report_ref if seed else None,
        "pause_ref": exec_fact.open_pause_ref if exec_fact.disposition_kind == "paused" else None,
        "continuation_report_ref": (
            exec_fact.continuation_report_ref if exec_fact.disposition_kind == "continuation" else None
        ),
        "first_actual_start_us": (
            datetime_to_us(exec_fact.first_actual_start)
            if source == SourceType.INTERNAL.value and not seed and exec_fact.first_actual_start is not None
            else None
        ),
    }


def frozen_node_execution_from_row(
    row: Mapping[str, Any],
    segments: Sequence[FrozenSegment],
) -> FrozenNodeExecution:
    """从正式版 ``Schedule`` 行的五个冻结执行标量列与 ``ScheduleFrozenSegments`` 还原 ``FrozenNodeExecution``。"""
    first_us = row["first_actual_start_us"]
    return FrozenNodeExecution(
        entry_report_ref=row["entry_report_ref"],
        exit_report_ref=row["exit_report_ref"],
        pause_ref=row["pause_ref"],
        continuation_report_ref=row["continuation_report_ref"],
        first_actual_start=None if first_us is None else us_to_datetime(first_us).isoformat(),
        segments=tuple((seg.start, seg.end, seg.machine_ref, seg.operator_ref, seg.report_ref) for seg in segments),
    )


def project_frozen_node_execution(
    exec_fact: Any,
    *,
    source: str,
    basis_kind: str,
    entity_refs: Mapping[Tuple[str, str], str],
) -> FrozenNodeExecution:
    """一道工序拟发布行的冻结执行依据：标量取 ``frozen_schedule_scalars``，历史段取执行事实的 ``execution_frozen_segments``
    （外协与没有执行事实的工序没有）并把设备人员业务键按 ``entity_refs`` 换成永久编号，与
    ``frozen_node_execution_from_row`` 回读的同一形状。"""
    scalars = frozen_schedule_scalars(exec_fact, source=source, basis_kind=basis_kind)
    first_us = scalars["first_actual_start_us"]
    return FrozenNodeExecution(
        entry_report_ref=scalars["entry_report_ref"],
        exit_report_ref=scalars["exit_report_ref"],
        pause_ref=scalars["pause_ref"],
        continuation_report_ref=scalars["continuation_report_ref"],
        first_actual_start=None if first_us is None else us_to_datetime(first_us).isoformat(),
        segments=tuple(
            (seg_start, seg_end, entity_refs["machine", machine_id], entity_refs["operator", operator_id], report_ref)
            for seg_start, seg_end, machine_id, operator_id, report_ref in (
                () if exec_fact is None else exec_fact.execution_frozen_segments
            )
        ),
    )


def frozen_segment_from_row(row: Mapping[str, Any]) -> FrozenSegment:
    """把 ``ScheduleFrozenSegments`` 单行还原为强类型 ``FrozenSegment``。"""
    return FrozenSegment(
        start=us_to_datetime(row["start_us"]),
        end=us_to_datetime(row["end_us"]),
        machine_ref=row["machine_ref"],
        machine_label=row["machine_label"],
        operator_ref=row["operator_ref"],
        operator_label=row["operator_label"],
        report_ref=row["report_ref"],
    )


def frozen_segment_to_dict(seg: FrozenSegment) -> Dict[str, str]:
    """把强类型 ``FrozenSegment`` 投影为公开甘特图与归档比较共用的字典形状。"""
    return {
        "start": seg.start.isoformat(),
        "end": seg.end.isoformat(),
        "machine_ref": seg.machine_ref,
        "machine_label": seg.machine_label,
        "operator_ref": seg.operator_ref,
        "operator_label": seg.operator_label,
        "report_ref": seg.report_ref,
    }


def group_frozen_segments(
    rows: Iterable[Mapping[str, Any]],
) -> Dict[str, Tuple[FrozenSegment, ...]]:
    """把 ``ScheduleFrozenSegments`` 行按 ``operation_ref`` 分组并严格保持 ``segment_index`` 顺序。"""
    grouped: Dict[str, List[Tuple[int, FrozenSegment]]] = {}
    for row in rows:
        grouped.setdefault(row["operation_ref"], []).append((row["segment_index"], frozen_segment_from_row(row)))
    return {
        op_ref: tuple(seg for _, seg in sorted(items, key=lambda item: item[0])) for op_ref, items in grouped.items()
    }


def frozen_segment_dicts(
    segments_by_op: Mapping[str, Sequence[FrozenSegment]],
) -> Dict[str, List[Dict[str, str]]]:
    """按工序把强类型冻结分段映射转为归档与基线比对共用的字典列表。"""
    return {op_ref: [frozen_segment_to_dict(seg) for seg in segs] for op_ref, segs in segments_by_op.items()}


class HistoryDocuments:
    """一版计划头行的文档，经 ``read_column`` 按列名取原文：已读到的头行传 ``row.__getitem__``；只知道版本号的读者传按需
    取单列原文的读取函数，它只持有读取所需的连接与封存态，不持有缓存这份文档的读源本身。"""

    def __init__(self, read_column: Callable[[str], Optional[str]]) -> None:
        self._read = read_column

    @cached_property
    def operation_effort(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """这一版的实际需求账，按工序永久编号取已准入的条目；来源没有需求账时存 NULL，读出 None。

        条目损坏与文档读不出是同一种存储损坏。
        """
        raw = self._read("operation_effort_json")
        return None if raw is None else saved_operation_efforts(read_stored_json(raw, dict), on_corrupt=_corrupt)

    @cached_property
    def material_policy(self) -> Dict[str, Any]:
        return read_stored_json(self._read("material_policy_json"), dict)

    @cached_property
    def algorithm(self) -> Optional[Dict[str, Any]]:
        """候选采用时的算法摘要；试调采用没有算法，存 NULL，读出 None。"""
        raw = self._read("algorithm_json")
        return None if raw is None else read_stored_json(raw, dict)
