from __future__ import annotations

from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class SupplierSuggestions:
    """What a supplier suggestion reads: the supplier each outsourced op type name defaults to, and how many suppliers
    can take each such name."""

    defaults: Dict[str, str]
    counts: Dict[str, int]


def supplier_suggestions(op_types_by_id, capability_pairs) -> SupplierSuggestions:
    """The supplier suggestions of the active suppliers' (supplier, op type) ``capability_pairs``
    (``resource_capabilities.active_capability_pairs``), read in one pass in that order against ``op_types_by_id``,
    every op type of the same snapshot, where each pair's foreign key keeps the op type it names.

    A pair names an op type that can be outsourced: the supplier writes bind no other, and an op type a supplier binds
    cannot be narrowed to in-house work. A pair of an outsourced op type makes its supplier a candidate of that op
    type's name; an op type that may also be made in house is suggested in house, so its pairs make no candidate.
    同一工种有多家供应商时按 supplier_id 字典序取最大者作为默认：单趟比较取最大者，不排序。"""
    defaults: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    for supplier_id, op_type_id in capability_pairs:
        op_type = op_types_by_id[op_type_id]
        if op_type.category == "external":
            name = op_type.name
            counts[name] = counts.get(name, 0) + 1
            current = defaults.get(name)
            if current is None or supplier_id > current:
                defaults[name] = supplier_id
    return SupplierSuggestions(defaults, counts)
