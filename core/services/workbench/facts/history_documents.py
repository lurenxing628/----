"""ScheduleHistory 的四份 JSON 文档：在线计划头行和捕获归档行共用的唯一解码与准入。

写侧只有正式计划落库一处（``plan/official_persistence.py``，经 ``canonical_json``）。每份文档在第一次
被读到时解码并准入一次，之后复用；读者用不到的文档不解码——工时账与甘特图随工序数增长（上万道工序时有数 MB），
计划来源只读算法摘要。一版的待料工序是关系表 ``ScheduleDeferredOperations``，属版本归档（``facts.version_archive``）。
同一读作用域里几个读者共读的版本共用同一个对象：在线计划经 ``PlanReadContext.history_documents(version)``，捕获与运行
归档经各自读源的 ``history_documents(history)`` / ``saved_history_documents(version)``，排产事实的在线读源经
``LivePreflightFacts.history_documents(version)``；只有一个读者的行由它直接构造。只取了一版甘特关系图原文、只读它的冻结
分段的读者经 ``decode_frozen_segments``，与 ``HistoryDocuments.frozen_segments`` 同一条规则。节点上冻结的执行依据
（``FrozenNodeExecution``）发布写入（``frozen_node_meta`` / ``project_frozen_node_execution``）与回读
（``HistoryDocuments.frozen_node_executions``）共用这里的同一套条件，试调采用零变化判重比的就是它。
"""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, NoReturn, Optional, Sequence, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.enums import ScheduleBasisKind, SourceType

from .gantt_graph import GANTT_NODE_EXECUTION_KEYS
from .operation_effort_evidence import saved_operation_efforts


def _corrupt() -> NoReturn:
    raise StoredJsonCorrupt()


def decode_gantt_graph(raw: Optional[str]) -> Dict[str, Any]:
    """一版 ``gantt_graph_json`` 原文的唯一解码：发布时冻结的甘特关系图。"""
    return read_stored_json(raw, dict)


def gantt_graph_frozen_segments(graph: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """甘特关系图里各有历史实占的本厂工序（执行种子、在制续占、暂停余段）发布时冻结的历史报工分段（含每段的设备、人员
    永久编号、当时名称与报工编号），按工序永久编号。"""
    return {node["operation_ref"]: node["segments"] for node in graph["nodes"] if "segments" in node}


def decode_frozen_segments(raw_graph: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
    """只取了一版 ``gantt_graph_json`` 原文的读者的冻结分段：与 ``HistoryDocuments.frozen_segments`` 同一条规则。"""
    return gantt_graph_frozen_segments(decode_gantt_graph(raw_graph))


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


#: 一段冻结的本厂历史报工实占：``(起, 止, 设备永久编号, 人员永久编号, 报工编号)``；不含名称，设备人员改名不是执行变化。
FrozenExecutionSegment = Tuple[datetime, datetime, str, str, str]


@dataclass(frozen=True)
class FrozenNodeExecution:
    """正式版本甘特关系图一个节点发布时冻结的执行依据：完工种子的首尾报工编号（``entry_report_ref`` /
    ``exit_report_ref``）、暂停余段的暂停事件编号（``pause_ref``）、未完工已报工本厂工序的首开时刻（``first_actual_start``，
    ISO 文本，含零时长点报工）与本厂历史报工实占段（``segments``，保序）。"""

    entry_report_ref: Optional[str] = None
    exit_report_ref: Optional[str] = None
    pause_ref: Optional[str] = None
    first_actual_start: Optional[str] = None
    segments: Tuple[FrozenExecutionSegment, ...] = ()


EMPTY_FROZEN_NODE_EXECUTION = FrozenNodeExecution()


def frozen_node_meta(exec_fact: Any, *, source: str, basis_kind: str) -> Dict[str, Optional[str]]:
    """一道工序按其执行事实 ``exec_fact``（没有为 None）发布到节点上的冻结执行标量，键与 ``FrozenNodeExecution`` 同名：
    执行种子冻结首尾报工编号，暂停余段冻结暂停事件编号，非执行种子的本厂已报工工序冻结首开时刻——首开与历史段分开
    冻结，零时长点报工开了工却不占历史段，首开不能从历史段反推。"""
    meta: Dict[str, Optional[str]] = {}
    if exec_fact is None:
        return meta
    seed = basis_kind == ScheduleBasisKind.EXECUTION_SEED.value
    if seed:
        meta["entry_report_ref"] = exec_fact.entry_report_ref
        meta["exit_report_ref"] = exec_fact.exit_report_ref
    if exec_fact.disposition_kind == "paused":
        meta["pause_ref"] = exec_fact.open_pause_ref
    if source == SourceType.INTERNAL.value and not seed and exec_fact.first_actual_start is not None:
        meta["first_actual_start"] = exec_fact.first_actual_start.isoformat()
    return meta


def project_frozen_node_execution(
    exec_fact: Any, *, source: str, basis_kind: str, entity_refs: Mapping[Tuple[str, str], str],
) -> FrozenNodeExecution:
    """一道工序拟发布节点的冻结执行依据：标量取 ``frozen_node_meta``，历史段取执行事实的 ``execution_frozen_segments``
    （外协与没有执行事实的工序没有）并把设备人员业务键按 ``entity_refs`` 换成永久编号，与
    ``HistoryDocuments.frozen_node_executions`` 回读的同一形状。"""
    return FrozenNodeExecution(
        **frozen_node_meta(exec_fact, source=source, basis_kind=basis_kind),
        segments=tuple(
            (seg_start, seg_end, entity_refs["machine", machine_id], entity_refs["operator", operator_id], report_ref)
            for seg_start, seg_end, machine_id, operator_id, report_ref in (
                () if exec_fact is None else exec_fact.execution_frozen_segments
            )
        ),
    )


def parse_frozen_segments(
    frozen_segments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, Tuple[FrozenSegment, ...]]:
    """把冻结历史报工分段字典解析为强类型元组，供版本制品与 ``HistoryDocuments`` 共用。"""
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
        for operation_ref, segments in frozen_segments.items()
    }


def frozen_segment_labels(
    frozen_segments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, str]:
    """从冻结历史报工分段提取永久设备与人员在发布时冻结的名称。"""
    labels: Dict[str, str] = {}
    for segments in frozen_segments.values():
        for seg in segments:
            labels.setdefault(seg["machine_ref"], seg["machine_label"])
            labels.setdefault(seg["operator_ref"], seg["operator_label"])
    return labels


def frozen_segments_overlap_window_ops(
    parsed_frozen_segments: Mapping[str, Tuple[FrozenSegment, ...]],
    start: datetime,
    end: datetime,
) -> FrozenSet[str]:
    """在内存中求至少有一条冻结历史段与半开时间窗 ``[start, end)`` 相交的工序永久编号集合。"""
    return frozenset(
        operation_ref
        for operation_ref, segments in parsed_frozen_segments.items()
        if any(seg.start < end and seg.end > start for seg in segments)
    )


@dataclass(frozen=True)
class OfficialVersionGraphArtifact:
    """已发布正式版本的不可变甘特关系图、冻结分段、冻结资源标签与正时长预约制品（零数据库连接）。"""

    version: int
    gantt_graph: Dict[str, Any]
    frozen_segments: Dict[str, List[Dict[str, Any]]]
    parsed_frozen_segments: Dict[str, Tuple[FrozenSegment, ...]]
    frozen_segment_labels: Dict[str, str]
    reservations_by_task_ref: Dict[str, Dict[str, Any]]

    def frozen_segment_window_ops(self, start: datetime, end: datetime) -> FrozenSet[str]:
        return frozen_segments_overlap_window_ops(self.parsed_frozen_segments, start, end)


def build_official_version_graph_artifact(
    version: int,
    raw_graph: Optional[str],
    reservations_by_task_ref: Dict[str, Dict[str, Any]],
) -> OfficialVersionGraphArtifact:
    """从单次读出的 ``gantt_graph_json`` 原文与本版正时长预约行构建不可变版本图制品。"""
    gantt_graph = decode_gantt_graph(raw_graph)
    frozen = gantt_graph_frozen_segments(gantt_graph)
    parsed = parse_frozen_segments(frozen)
    labels = frozen_segment_labels(frozen)
    return OfficialVersionGraphArtifact(
        version=int(version),
        gantt_graph=gantt_graph,
        frozen_segments=frozen,
        parsed_frozen_segments=parsed,
        frozen_segment_labels=labels,
        reservations_by_task_ref=reservations_by_task_ref,
    )


class HistoryDocuments:
    """一版计划头行的文档，经 ``read_column`` 按列名取原文：已读到的头行传 ``row.__getitem__``；只知道版本号的读者传按需
    取单列原文的读取函数，它只持有读取所需的连接与封存态，不持有缓存这份文档的读源本身。"""

    def __init__(
        self,
        read_column: Callable[[str], Optional[str]],
        *,
        graph_artifact: Optional[OfficialVersionGraphArtifact] = None,
    ) -> None:
        self._read = read_column
        self._graph_artifact: Optional[OfficialVersionGraphArtifact] = graph_artifact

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
        """这一版发布时冻结的甘特关系图：每个节点的工序永久编号、前道工序与冻结执行依据（``frozen_node_executions``）。"""
        if self._graph_artifact is not None:
            return self._graph_artifact.gantt_graph
        return decode_gantt_graph(self._read("gantt_graph_json"))

    @cached_property
    def frozen_segments(self) -> Dict[str, List[Dict[str, Any]]]:
        """这一版的冻结历史报工分段（``gantt_graph_frozen_segments``），取自已解码的 ``gantt_graph``。"""
        if self._graph_artifact is not None:
            return self._graph_artifact.frozen_segments
        return gantt_graph_frozen_segments(self.gantt_graph)

    @cached_property
    def frozen_pause_refs(self) -> Dict[str, str]:
        """这一版暂停余段工序在发布时冻结的暂停事件编号（``pause_ref``），按工序永久编号。"""
        return {node["operation_ref"]: node["pause_ref"] for node in self.gantt_graph["nodes"] if "pause_ref" in node}

    @cached_property
    def frozen_first_actual_starts(self) -> Dict[str, str]:
        """这一版未完工已报工的本厂工序（在制续占、暂停余段等非执行种子行）发布时冻结的首开时刻
        （``first_actual_start``，含零时长点报工），按工序永久编号；它与冻结历史段各自独立，首开不从历史段反推。"""
        return {
            node["operation_ref"]: node["first_actual_start"]
            for node in self.gantt_graph["nodes"] if "first_actual_start" in node
        }

    @cached_property
    def parsed_frozen_segments(self) -> Dict[str, Tuple[FrozenSegment, ...]]:
        """``frozen_segments`` 的已解析强类型视图，同一版本文档只解析一次。"""
        if self._graph_artifact is not None:
            return self._graph_artifact.parsed_frozen_segments
        return parse_frozen_segments(self.frozen_segments)

    @cached_property
    def frozen_node_executions(self) -> Dict[str, FrozenNodeExecution]:
        """这一版各节点发布时冻结的执行依据，按工序永久编号；不带任何冻结执行字段（``GANTT_NODE_EXECUTION_KEYS``）的
        节点不入表，读者按 ``EMPTY_FROZEN_NODE_EXECUTION`` 取。"""
        parsed = self.parsed_frozen_segments
        return {
            node["operation_ref"]: FrozenNodeExecution(
                entry_report_ref=node.get("entry_report_ref"),
                exit_report_ref=node.get("exit_report_ref"),
                pause_ref=node.get("pause_ref"),
                first_actual_start=node.get("first_actual_start"),
                segments=tuple(
                    (seg.start, seg.end, seg.machine_ref, seg.operator_ref, seg.report_ref)
                    for seg in parsed[node["operation_ref"]]
                ) if "segments" in node else (),
            )
            for node in self.gantt_graph["nodes"]
            if any(key in node for key in GANTT_NODE_EXECUTION_KEYS)
        }

    def frozen_segment_window_ops(self, start: datetime, end: datetime) -> FrozenSet[str]:
        """在内存中求至少有一条冻结历史段与半开时间窗 ``[start, end)`` 相交的工序永久编号集合。"""
        return frozen_segments_overlap_window_ops(self.parsed_frozen_segments, start, end)
