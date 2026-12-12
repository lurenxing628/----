"""Strict input and preview contracts for bulk process supplier reassignment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Tuple

from core.errors import ValidationError
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_process_actions import process_part_refs
from core.shared.refs import is_ref

REASSIGN_OPERATION = "part.bulk_reassign_supplier"
REASSIGN_ACTION = "process_bulk.reassign_supplier"


@dataclass(frozen=True)
class ReassignSupplierInput:
    """Admitted supplier reassignment target parts and supplier identity refs."""

    refs: Tuple[str, ...]
    from_supplier_ref: str
    to_supplier_ref: str


def normalize_reassign_supplier_input(
    refs: Any, from_supplier_ref: Any, to_supplier_ref: Any
) -> ReassignSupplierInput:
    part_refs = tuple(process_part_refs(refs))
    if not is_ref(from_supplier_ref):
        raise ValidationError("请选择有效的原供应商。", field="from_supplier_ref")
    if not is_ref(to_supplier_ref):
        raise ValidationError("请选择有效的新供应商。", field="to_supplier_ref")
    if from_supplier_ref == to_supplier_ref:
        raise ValidationError("原供应商和新供应商不能是同一家，请重新选择。", field="to_supplier_ref")
    return ReassignSupplierInput(part_refs, from_supplier_ref, to_supplier_ref)


@dataclass(frozen=True)
class SupplierReassignPreview(AtomicActionPreview):
    """改派预检沿用原子预检的整单比对与摘要键：可改派的行是 ``update``，新供应商不承接、照原样不改派的行是
    ``unchanged``，所选零件已不存在的行是 ``rejected``。"""

    stale_message: ClassVar[str] = "零件资料、供应商状态或改派选择已变化，本次没有改派任何工序。请重新预检。"
    rejected_message: ClassVar[str] = "预检里有不能改派的行，本次未改派任何工序，请先核对预检结果。"
