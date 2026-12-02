"""Personnel qualification shared by planning and editing, without scheduler imports.

Callers bring the facts their own read holds: the authorized operator/machine pairs and the
qualifications ``project_facts`` interprets. Nothing here reads a connection.
"""

from __future__ import annotations

from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Set, Tuple

from core.errors import ValidationError
from core.models.resource_capabilities import authorization_applies, has_work_type_qualification, skills_are_declared


class OperatorQualificationError(ValidationError):
    """Qualification failures must not fall back to an unfiltered resource pool."""

    details: Dict[str, Any]  # every raise site records the failure ``reason``


def has_machine_authorization(
    authorized_pairs: AbstractSet[Tuple[str, str]],
    operator_id: str,
    machine_id: Optional[str],
) -> bool:
    return machine_id is None or (operator_id, machine_id) in authorized_pairs


def require_machine_authorization(authorized_pairs: AbstractSet[Tuple[str, str]], operator_id: str,
                                  machine_id: Optional[str]) -> None:
    if not has_machine_authorization(authorized_pairs, operator_id, machine_id):
        raise OperatorQualificationError(
            f"人员“{operator_id}”未被配置为可操作设备“{machine_id}”。"
            "请先在【人员管理】或【设备管理】中维护人机关联后再排产。",
            field="设备/人员",
            details={"reason": "operator_machine_not_authorized", "operator_id": operator_id, "machine_id": machine_id},
        )


def require_work_type_qualification(qualifications: Mapping[str, Optional[AbstractSet[str]]], operator_id: str,
                                    op_type_id: Optional[str]) -> None:
    """``qualifications`` come from ``OperatorQualificationService.project_facts``."""
    if not has_work_type_qualification(qualifications[operator_id], op_type_id):
        raise OperatorQualificationError(
            f"人员“{operator_id}”未登记自制工种“{op_type_id or '未填写'}”的资格，不能分配；请核对技能登记。",
            field="operator_qualification",
            details={"reason": "operator_skill_not_qualified", "operator_id": operator_id, "op_type_id": op_type_id},
        )


class OperatorQualificationService:
    @staticmethod
    def project_facts(profiles: List[Dict[str, Any]],
                      skills: List[Dict[str, Any]]) -> Dict[str, Optional[Set[str]]]:
        """每个 ``profiles`` 里的人一个资格：未登记技能为 ``None``，已登记为技能工种集合（可以为空）。
        ``skills`` 只含这些人的技能行。"""
        registered: Dict[str, Set[str]] = {row["operator_id"]: set() for row in profiles}
        for row in skills:
            registered[row["operator_id"]].add(row["op_type_id"])
        qualifications: Dict[str, Optional[Set[str]]] = {}
        for row in profiles:
            types = registered[row["operator_id"]]
            qualifications[row["operator_id"]] = types if skills_are_declared(row["skills_declared"], bool(types)) else None
        return qualifications

    @staticmethod
    def eligible_links(rows: List[Dict[str, Any]], machine_capabilities: Dict[str, Set[str]], *,
                       qualifications: Dict[str, Optional[Set[str]]]) -> List[Dict[str, Any]]:
        """``rows`` 的设备都在 ``machine_capabilities``、人员都在 ``qualifications``（唯一调用方已筛到活人活机）；
        留下人员有资格做该设备某个工种的授权。"""
        return [row for row in rows
                if authorization_applies(qualifications[row["operator_id"]], machine_capabilities[row["machine_id"]])]
