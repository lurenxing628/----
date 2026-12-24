"""工作台工种切换的纯值：一条设备占用安排、它的物理占用身份，换型统计对外的版本、缺口与冲突口径，以及排产求解读取的
设备换型左邻背景。

切换规则本身只在 aps-solver 内核（``solver_go/internal/project/changeovers.go``）里实现一次，工作台经
``core.services.workbench.facts.changeover_scans`` 组帧并组装公开字段。
"""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping, NamedTuple, Optional, Tuple

#: 保存的切换事件按设备上的每段占用计（``ChangeoverArrangement.segment_index``），成员与未知工作按范围内的永久工序计。
CHANGEOVER_METRIC_VERSION = "type_changeover_v2"
#: 没有保存安排的一侧：它的扫描问题与原因，以及它的计数指标原因（``build_changeover_metrics``）。
ARRANGEMENTS_UNAVAILABLE_MESSAGE = "缺少已保存的排产安排，工种切换次数未知。"
#: 一条安排缺设备或缺工种时报的缺口：(字段, 问题码, 消息)，按设备、工种的固定次序。
MACHINE_GAP = ("machine_ref", "resource_identity_unknown", "保存安排缺少设备信息，切换顺序未知。")
TYPE_GAP = ("type_ref", "process_type_unknown", "保存安排缺少工种信息，切换次数仅含已确认部分。")
ARRANGEMENT_CONFLICT_CODE = "arrangement_conflict"
ARRANGEMENT_CONFLICT_MESSAGE = "设备上的不同工序安排重叠，工种切换统计附冲突状态。"


@dataclass(frozen=True)
class ChangeoverArrangement:
    """一台设备上的一段正时长自制占用：保存行的整段（``segment_index`` 为 None），或占用就是其报工实占段的保存行的一个
    0 起报工段；没有保存行持有的历史段（试调或候选不排的已结案、未排的暂停/在制工作）不指名任何行（``row_ref`` 为 None）。
    ``display_segment_index`` 是候选行 ``occupied_segments`` 的 0 起导航下标，决策下钻据此选段（普通单段计划行、无行持有的
    历史前驱与试调的安排为 None）。``sort_key`` 只在同设备同起止时定先后。"""

    machine_ref: Optional[str]
    machine_label: Optional[str]
    operation_ref: str
    row_ref: Optional[str]
    segment_index: Optional[int]
    type_ref: Optional[str]
    type_label: Optional[str]
    start: datetime
    end: datetime
    sort_key: Tuple[Any, ...]
    display_segment_index: Optional[int] = None
    operation_label: Optional[str] = None


#: 一个物理占用：设备、工序与实际起止。共用它的安排（试调预约与其后记录在同一时段的报工）是同一个物理证人。
ChangeoverPhysicalKey = Tuple[Optional[str], str, datetime, datetime]


def segment_key(
    machine_ref: Optional[str], operation_ref: str, start: datetime, end: datetime
) -> ChangeoverPhysicalKey:
    """物理身份的唯一形状：安排的（``physical_key``），以及在保存处读到的实占段的（报工占用段、无行持有的历史段）。"""
    return machine_ref, operation_ref, start, end


def physical_key(arrangement: ChangeoverArrangement) -> ChangeoverPhysicalKey:
    return segment_key(arrangement.machine_ref, arrangement.operation_ref, arrangement.start, arrangement.end)


class ChangeoverSegment(NamedTuple):
    """设备上一段正时长的有效自制实占，只作排产求解的换型左邻背景。"""

    start_time: datetime
    end_time: datetime
    op_id: int
    op_type_id: Optional[str]


#: 各设备按 ``(start_time, end_time, op_id)`` 去重排好序的换型背景（``input_execution.machine_changeover_background``）。
MachineChangeoverBackground = Mapping[str, Tuple[ChangeoverSegment, ...]]
EMPTY_CHANGEOVER_BACKGROUND: MachineChangeoverBackground = MappingProxyType({})
