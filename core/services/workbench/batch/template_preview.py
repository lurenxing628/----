"""Explain template replacement from the exact before/after rows."""

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Tuple


def _group_key(dto: Mapping[str, Any]) -> Optional[Tuple[Any, ...]]:
    group = dto["external_group"]
    if group is None:
        return None
    return (
        group["ref"],
        dto["piece_id"],
        group["start_sequence"],
        group["end_sequence"],
        group["merge_mode"],
        group["total_days"],
    )


def before_preview_operations(rows, batch, projection) -> List[Dict[str, Any]]:
    """Ordered raw ``BatchOperations`` rows as public DTOs."""
    protected = projection.relations[batch["batch_id"]]["protected"]
    return [
        projection.operation(batch, raw, protected)
        for raw in sorted(rows, key=lambda op: (op["seq"], op["id"]))
    ]


def template_after(rows, groups, projection) -> List[Dict[str, Any]]:
    dtos: List[Dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: (item["seq"], item["id"])):
        group = None if row["ext_group_id"] is None else groups[row["ext_group_id"]]
        # 模板行没有设备、人员：替换后的工序不带指定，资源与 *_ref 和批次工序同形；
        # 合并外协组的有效周期由 external_group.total_days 表达，与批次工序投影保持同一口径（成员旧逐序周期置空）。
        external_days = None if group and group["merge_mode"] == "merged" else row["ext_days"]
        if group is None:
            group_dto = None
        else:
            group_dto = {
                "ref": projection.ref("template_external_group", group["group_id"]),
                "merge_mode": group["merge_mode"],
                "total_days": group["total_days"],
                "start_sequence": group["start_seq"],
                "end_sequence": group["end_seq"],
            }
        dtos.append(
            {
                "sequence": row["seq"],
                "piece_id": None,
                "label": row["op_type_name"],
                "source": row["source"],
                "setup_hours": row["setup_hours"],
                "unit_hours": row["unit_hours"],
                "external_days": external_days,
                "external_group": group_dto,
                **projection.operation_resources(
                    machine=None,
                    operator=None,
                    supplier=row["supplier_id"],
                    op_type=row["op_type_id"],
                ),
            }
        )
    return dtos


def _compared_fields(current):
    """Internal rows compare hour quotas; external rows compare days and supplier."""
    quota_fields = ("setup_hours", "unit_hours") if current["source"] == "internal" else ("external_days", "supplier_ref")
    return ("label", "source", "op_type_ref") + quota_fields


def _group_structures(dtos: List[Dict[str, Any]]):
    """One member collection per frozen/template group; ``dtos`` are already in ascending sequence order."""
    members = defaultdict(list)
    for dto in dtos:
        key = _group_key(dto)
        if key is not None:
            members[key].append(dto["sequence"])
    return {
        key: (key[1], key[2], key[3], key[4], key[5], tuple(sequences))
        for key, sequences in members.items()
    }


def _public_groups(structures):
    ordered = sorted(structures.values(), key=lambda item: (item[1], item[2], item[0] or ""))
    return [
        {
            "piece_id": item[0],
            "start_sequence": item[1],
            "end_sequence": item[2],
            "merge_mode": item[3],
            "total_days": item[4],
            "member_sequences": list(item[5]),
        }
        for item in ordered
    ]


def _row_updated(previous: Dict[str, Any], current: Dict[str, Any], group_changed: bool) -> bool:
    """A matched before/after pair is updated when any compared field or its external group differs."""
    return group_changed or any(previous[field] != current[field] for field in _compared_fields(current))


def _change_state(previous: Optional[Dict[str, Any]], current: Optional[Dict[str, Any]], group_changed: bool) -> str:
    if previous is None:
        return "added"
    if current is None:
        return "removed"
    return "updated" if _row_updated(previous, current, group_changed) else "unchanged"


def _change_counts(changes):
    return {state: sum(row["change"] == state for row in changes) for state in ("added", "removed", "updated", "unchanged")}


def _cleared_resources(before_ops: List[Dict[str, Any]]):
    """Manual machine/operator picks on the old rows are dropped together with the piece instances."""
    return [
        {
            "operation_ref": dto["ref"],
            "sequence": dto["sequence"],
            "business_code": dto["business_code"],
            "machine": dto["resources"]["machine"],
            "operator": dto["resources"]["operator"],
        }
        for dto in before_ops
        if dto["machine_ref"] is not None or dto["operator_ref"] is not None
    ]


def template_changes(before_ops: List[Dict[str, Any]], after_ops: List[Dict[str, Any]]):
    """Piece instances are removed; the template creates one unsplit operation."""
    old = {(dto["sequence"], dto["piece_id"]): dto for dto in before_ops}
    new = {(dto["sequence"], dto["piece_id"]): dto for dto in after_ops}
    old_group_keys = {key: _group_key(dto) for key, dto in old.items()}
    new_group_keys = {key: _group_key(dto) for key, dto in new.items()}
    old_groups, new_groups = _group_structures(before_ops), _group_structures(after_ops)
    pairs = {(old_group_keys[key], new_group_keys[key]) for key in old.keys() & new.keys()}
    group_changes = {pair: old_groups.get(pair[0]) != new_groups.get(pair[1]) for pair in pairs}
    changes = []
    for key in sorted(set(old) | set(new), key=lambda value: (value[0], value[1] or "")):
        previous, current = old.get(key), new.get(key)
        group_changed = (
            group_changes[(old_group_keys[key], new_group_keys[key])]
            if previous is not None and current is not None
            else False
        )
        changes.append({
            "sequence": key[0],
            "piece_id": key[1],
            "change": _change_state(previous, current, group_changed),
            "before": previous,
            "after": current,
        })
    return {
        "changes": changes,
        "change_counts": _change_counts(changes),
        "cleared_resources": _cleared_resources(before_ops),
        "external_groups": {"before": _public_groups(old_groups), "after": _public_groups(new_groups)},
    }
