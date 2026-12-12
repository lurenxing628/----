"""Strict input and preview contracts for bulk process unbound op-type matching."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Tuple

from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_process_actions import process_part_refs

MATCH_OP_TYPES_OPERATION = "part.bulk_match_op_types"
MATCH_OP_TYPES_ACTION = "process_bulk.match_op_types"


@dataclass(frozen=True)
class MatchOpTypesInput:
    """Admitted target part refs (empty tuple means all matching unbound parts in current scope)."""

    refs: Tuple[str, ...]


def normalize_match_op_types_input(refs: Any) -> MatchOpTypesInput:
    return MatchOpTypesInput(tuple(process_part_refs(refs, allow_empty=True)))


@dataclass(frozen=True)
class OpTypeMatchPreview(AtomicActionPreview):
    """批量匹配已登记工种的预检沿用原子预检整单比对：命中已登记同名工种的未绑工序是 ``update``，
    尚未登记仍无法匹配的未绑工序是 ``unchanged``，所选零件已不存在的行是 ``rejected``。"""

    stale_message: ClassVar[str] = "零件工艺、工种列表或供应商状态已变化，本次没有匹配任何工序。请重新预检。"
    rejected_message: ClassVar[str] = "预检里有不能提交的行，本次未匹配任何工序，请先核对预检结果。"
