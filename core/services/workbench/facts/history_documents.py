"""ScheduleHistory 的四份 JSON 文档：在线计划头行和捕获归档行共用的唯一解码与准入。

写侧只有正式计划落库一处（``plan/official_persistence.py``，经 ``canonical_json``）。每份文档在第一次
被读到时解码并准入一次，之后复用；读者用不到的文档不解码——工时账与甘特图随工序数增长（上万道工序时有数 MB），
计划来源只读算法摘要。一版的待料工序是关系表 ``ScheduleDeferredOperations``，属版本归档（``facts.version_archive``）。
同一读作用域里几个读者共读的版本共用同一个对象：在线计划经 ``PlanReadContext.history_documents(version)``，捕获与运行
归档经各自读源的 ``history_documents(history)``；只有一个读者的行由它直接构造。
"""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, NoReturn, Optional, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json

from .operation_effort_evidence import saved_operation_efforts


def _corrupt() -> NoReturn:
    raise StoredJsonCorrupt()


@dataclass(frozen=True)
class FrozenSegment:
    """正式版本甘特关系图节点中冻结的一段本厂历史报工实占。"""

    start: datetime
    end: datetime
    start_iso: str
    end_iso: str
    machine_ref: str
    machine_label: str
    operator_ref: str
    operator_label: str
    report_ref: str


class HistoryDocuments:
    def __init__(self, row: Mapping[str, Any]) -> None:
        self._read: Callable[[str], Any] = row.__getitem__

    @classmethod
    def lazy(cls, read_column: Callable[[str], Optional[str]]) -> "HistoryDocuments":
        """按需仅查询实际访问的那一文档列，由调用方读快照提供单列读取函数。"""
        instance = object.__new__(cls)
        instance._read = read_column
        return instance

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

    @cached_property
    def gantt_graph(self) -> Dict[str, Any]:
        """这一版发布时冻结的甘特关系图：每个节点的工序永久编号、前道工序与有历史实占工序的冻结分段。"""
        return read_stored_json(self._read("gantt_graph_json"), dict)

    @cached_property
    def frozen_segments(self) -> Dict[str, List[Dict[str, Any]]]:
        """这一版各有历史实占的本厂工序（执行种子、在制续占、暂停余段）发布时冻结的历史报工分段
        （含每段的设备、人员永久编号、当时名称与报工编号），按工序永久编号。"""
        return {node["operation_ref"]: node["segments"] for node in self.gantt_graph["nodes"] if "segments" in node}

    @cached_property
    def frozen_pause_refs(self) -> Dict[str, str]:
        """这一版暂停余段工序在发布时冻结的暂停事件编号（``pause_ref``），按工序永久编号。"""
        return {node["operation_ref"]: node["pause_ref"] for node in self.gantt_graph["nodes"] if "pause_ref" in node}

    @cached_property
    def parsed_frozen_segments(self) -> Dict[str, Tuple[FrozenSegment, ...]]:
        """``frozen_segments`` 的已解析强类型视图，同一版本文档只解析一次。"""
        return {
            operation_ref: tuple(
                FrozenSegment(
                    start=datetime.fromisoformat(seg["start"]),
                    end=datetime.fromisoformat(seg["end"]),
                    start_iso=seg["start"],
                    end_iso=seg["end"],
                    machine_ref=seg["machine_ref"],
                    machine_label=seg["machine_label"],
                    operator_ref=seg["operator_ref"],
                    operator_label=seg["operator_label"],
                    report_ref=seg["report_ref"],
                )
                for seg in segments
            )
            for operation_ref, segments in self.frozen_segments.items()
        }

    def frozen_segment_window_ops(self, start: datetime, end: datetime) -> FrozenSet[str]:
        """在内存中求至少有一条冻结历史段与半开时间窗 ``[start, end)`` 相交的工序永久编号集合。"""
        return frozenset(
            operation_ref
            for operation_ref, segments in self.parsed_frozen_segments.items()
            if any(seg.start < end and seg.end > start for seg in segments)
        )
