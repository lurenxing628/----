"""人员与设备授权的唯一差异原语。

人员侧、设备侧和关系文件三个写入方各自把输入解释成同一种请求：每一对“人员 × 设备”给一个补丁（要设的属性，
没给的属性保留原值，新关系取普通、非主操），或 ``None`` 表示删除这条关系。这里按现有授权一次算出每一对的
修改前后：预检行的结果、改动明细和最终写入都取自同一份差异。
"""

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence, Tuple

from core.models.enums import SkillLevel, YesNo

LinkKey = Tuple[str, str]
#: 一条关系自己的两个属性：技能等级和是否主操。主操是每条关系的属性，一个人可以有多台主操设备。
LINK_FIELDS = ("skill_level", "is_primary")
#: 新关系没指定的属性取这里。
NEW_LINK = {"skill_level": SkillLevel.NORMAL.value, "is_primary": YesNo.NO.value}


@dataclass
class OperatorMachine:
    operator_id: str
    machine_id: str
    skill_level: str  # beginner/normal/expert
    is_primary: str  # yes/no（预留）


@dataclass(frozen=True)
class OperatorMachineDiff:
    """一对人员与设备的修改前后；``before``/``after`` 是这条关系的两个属性，``None`` 表示没有这条关系。"""

    key: LinkKey
    before: Optional[Dict[str, str]]
    after: Optional[Dict[str, str]]

    @property
    def result(self) -> str:
        if self.before == self.after:
            return "unchanged"
        if self.before is None:
            return "new"
        return "delete" if self.after is None else "update"

    @property
    def changes(self) -> Dict[str, Dict[str, str]]:
        """修改已有关系时变了的属性；新增与删除看整条关系的前后。"""
        if self.before is None or self.after is None:
            return {}
        return {
            key: {"before": self.before[key], "after": self.after[key]}
            for key in LINK_FIELDS
            if self.before[key] != self.after[key]
        }


@dataclass(frozen=True)
class OperatorMachineChanges:
    """按请求顺序排列的每一对差异，以及据此要写的删除、更新和新增；没变的关系一行都不写。"""

    diffs: Mapping[LinkKey, OperatorMachineDiff]

    @property
    def removed(self) -> Tuple[LinkKey, ...]:
        return tuple(diff.key for diff in self.diffs.values() if diff.result == "delete")

    @property
    def updated(self) -> Tuple[OperatorMachine, ...]:
        return tuple(
            OperatorMachine(diff.key[0], diff.key[1], diff.after["skill_level"], diff.after["is_primary"])
            for diff in self.diffs.values()
            if diff.after is not None and diff.result == "update"
        )

    @property
    def added(self) -> Tuple[OperatorMachine, ...]:
        return tuple(
            OperatorMachine(diff.key[0], diff.key[1], diff.after["skill_level"], diff.after["is_primary"])
            for diff in self.diffs.values()
            if diff.after is not None and diff.result == "new"
        )


def prepare_operator_machine_changes(
    current_rows: Sequence[Mapping[str, str]],
    requested: Mapping[LinkKey, Optional[Mapping[str, str]]],
) -> OperatorMachineChanges:
    """``current_rows`` 是请求涉及的人员或设备现有的授权行；``requested`` 以 ``(工号, 设备编号)`` 为键。"""
    current = {(row["operator_id"], row["machine_id"]): {key: row[key] for key in LINK_FIELDS} for row in current_rows}
    diffs = {}
    for key, patch in requested.items():
        before = current.get(key)
        after = None if patch is None else {**(NEW_LINK if before is None else before), **patch}
        diffs[key] = OperatorMachineDiff(key, before, after)
    return OperatorMachineChanges(diffs)
