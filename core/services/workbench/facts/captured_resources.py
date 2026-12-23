"""Resources derived from one capture's business rows: the tables they read and the operators' qualifications."""

from functools import cached_property
from typing import Any, Dict, Mapping, Optional, Set, Tuple

from core.models.enums import MachineStatus
from core.services.personnel.operator_qualification import OperatorQualificationService

#: 资源事实按名读的表；人员目录不在其中，它是读源按人员编号的同一份索引（``operators``）。
RESOURCE_FACT_TABLES = (
    "Machines",
    "OperatorMachine",
    "WorkbenchOperatorProfiles",
    "OperatorSkill",
)


class CapturedResourceFacts:
    """Resources derived from this operation's captured rows.

    ``tables`` are the read source's ``RESOURCE_FACT_TABLES``; ``operators`` is its ``Operators`` index by operator id
    (``FactsCaptureBase.index``), the one the preflight checks' operator catalog shares. The read source holds these
    facts, so they hold its rows and index, never the source."""

    def __init__(self, tables, *, operators: Mapping[str, Mapping[str, Any]]):
        # 这些编号是库里的主键或 NOT NULL 外键，准入边界已拒绝空值与空白，读取与排产保留存量原值。
        self._machine_rows = tables["Machines"]
        self.operators = operators
        self.links = tables["OperatorMachine"]
        self._profiles = {row["operator_id"]: row["skills_declared"] for row in tables["WorkbenchOperatorProfiles"]}
        self._skill_rows = tables["OperatorSkill"]

    @cached_property
    def active_machine_ids(self) -> Tuple[str, ...]:
        """在用设备的编号，升序：求解请求编码第一次要用时取一次，只核人员资格的检查不取。"""
        return tuple(
            sorted(row["machine_id"] for row in self._machine_rows if row["status"] == MachineStatus.ACTIVE.value)
        )

    def qualifications(self) -> Dict[str, Optional[Set[str]]]:
        """目录全部人员的技能资格（未声明为 None），按人员编号取，一次投影；唯一调用方 ``PreflightChecks.qualifications``
        缓存这一份。技能行整表读入，``OperatorSkill.operator_id`` 是人员目录的外键，每行的人都在目录里；没有档案行的
        人员，档案声明交 None（``skills_are_declared``）。"""
        profiles = [{"operator_id": oid, "skills_declared": self._profiles.get(oid)} for oid in self.operators]
        return OperatorQualificationService.project_facts(profiles, self._skill_rows)
