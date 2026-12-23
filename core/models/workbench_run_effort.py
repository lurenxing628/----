"""一次排产的运行需求项（``OperationEffort``）与工时账本的公开换算：运行需求项、归档工序标准（``archived_standard_effort``）
与可空工时在存储和读模型里都是整数微秒（``*_us``）；公开 DTO 与导出文件仍是既有的小时、天键，只在这里换一次。"""

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from core.models.duration import us_to_days, us_to_hours
from core.models.enums import (
    OperationEffortBasis,
    OperationQuantityBasis,
    OperationRequirementRole,
    OperationSetupState,
)


@dataclass(frozen=True)
class OperationEffort:
    """一道工序在这次排产里的标准需求，换算日历之前的整数微秒。"""

    op_id: int
    batch_id: Optional[str]
    piece_id: Optional[str]
    source: str
    target_quantity: Optional[int]
    remaining_quantity: Optional[int]
    execution_target_quantity: Optional[int]
    execution_quantity_basis: str
    setup_standard_us: Optional[int]
    processing_standard_us: Optional[int]
    required_standard_us: Optional[int]
    setup_state: str = OperationSetupState.UNKNOWN.value
    requirement_role: str = OperationRequirementRole.NEW_SCHEDULE.value
    quantity_basis: str = OperationQuantityBasis.UNKNOWN.value
    external_cycle_us: Optional[int] = None
    external_group_id: Optional[str] = None
    external_merge_mode: Optional[str] = None
    effort_basis: str = OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value
    data_gaps: Tuple[Dict[str, str], ...] = ()
    slot_quantity: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "op_id": self.op_id,
            "batch_id": self.batch_id,
            "piece_id": self.piece_id,
            "source": self.source,
            "target_quantity": self.target_quantity,
            "remaining_quantity": self.remaining_quantity,
            "execution_target_quantity": self.execution_target_quantity,
            "execution_quantity_basis": self.execution_quantity_basis,
            "setup_standard_us": self.setup_standard_us,
            "processing_standard_us": self.processing_standard_us,
            "required_standard_us": self.required_standard_us,
            "setup_state": self.setup_state,
            "requirement_role": self.requirement_role,
            "quantity_basis": self.quantity_basis,
            "external_cycle_us": self.external_cycle_us,
            "external_group_id": self.external_group_id,
            "external_merge_mode": self.external_merge_mode,
            "effort_basis": self.effort_basis,
            "data_gaps": [dict(gap) for gap in self.data_gaps],
            "slot_quantity": self.slot_quantity,
        }


#: 运行需求项与归档工序标准各自的工时键：存储是 ``<名>_us``，公开是 ``<名>_hours``。
_RUNTIME_HOURS = ("setup_standard", "processing_standard", "required_standard")
_STANDARD_HOURS = ("setup_standard", "unit_standard", "standard_total")
#: 运行需求项的存储键到公开键：值与缺口（``data_gaps[*].field``）同用这一张表换名；整项需求缺口这类不是字段的名字原样。
_RUNTIME_PUBLIC_KEYS = {
    **{name + "_us": name + "_hours" for name in _RUNTIME_HOURS},
    "external_cycle_us": "external_cycle_days",
}
_STANDARD_STORED = frozenset(name + "_us" for name in _STANDARD_HOURS)
#: 一条保存的运行需求项的全部键：``OperationEffort.to_dict`` 的字段加写入时补上的工序永久编号（``result_preparation``）。
#: 归档读取按这张表核对一次键集（``saved_operation_efforts``），之后按键直接读。
RUNTIME_EFFORT_ITEM_KEYS = frozenset(
    (
        "op_id",
        "batch_id",
        "piece_id",
        "source",
        "target_quantity",
        "remaining_quantity",
        "setup_standard_us",
        "processing_standard_us",
        "required_standard_us",
        "setup_state",
        "requirement_role",
        "quantity_basis",
        "execution_target_quantity",
        "execution_quantity_basis",
        "external_cycle_us",
        "external_group_id",
        "external_merge_mode",
        "effort_basis",
        "data_gaps",
        "slot_quantity",
        "operation_ref",
    )
)


def hours_or_none(us: Optional[int]) -> Optional[float]:
    """可空工时的公开小时数：没有记录（None）仍是 None。"""
    return None if us is None else us_to_hours(us)


def days_or_none(us: Optional[int]) -> Optional[float]:
    """可空周期的公开天数：没有记录（None）仍是 None。"""
    return None if us is None else us_to_days(us)


def public_standard_effort(standard: Mapping[str, Any]) -> Dict[str, Any]:
    """一份归档工序标准的公开形状：准备、单件与总标准工时换成小时，其余字段原样。"""
    result = {key: value for key, value in standard.items() if key not in _STANDARD_STORED}
    for name in _STANDARD_HOURS:
        result[name + "_hours"] = hours_or_none(standard[name + "_us"])
    return result


def public_effort_item(item: Mapping[str, Any]) -> Dict[str, Any]:
    """一条运行需求项（``OperationEffort.to_dict`` 及其标注）的公开形状：三项标准工时换成小时、外协周期换成天，缺口按公开键
    命名，其余原样。"""
    result = {key: value for key, value in item.items() if key not in _RUNTIME_PUBLIC_KEYS}
    for name in _RUNTIME_HOURS:
        result[name + "_hours"] = hours_or_none(item[name + "_us"])
    result["external_cycle_days"] = days_or_none(item["external_cycle_us"])
    result["data_gaps"] = [
        dict(gap, field=_RUNTIME_PUBLIC_KEYS.get(gap["field"], gap["field"])) for gap in item["data_gaps"]
    ]
    return result


def public_operation_effort(row: Mapping[str, Any]) -> Dict[str, Any]:
    """一道工序的工时账本行（``project_operation_effort``：运行需求项加它的归档工序标准）的公开形状。"""
    return {**public_effort_item(row), "standard": public_standard_effort(row["standard"])}


def public_effort_ledger(ledger: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """一份运行需求账本（``{"effort_basis", "items"}``；没有新排工序时为 None）的公开形状。"""
    if ledger is None:
        return None
    return {**ledger, "items": [public_effort_item(item) for item in ledger["items"]]}
