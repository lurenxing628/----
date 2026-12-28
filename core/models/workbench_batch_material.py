"""Batch-scoped material edits; row keys require the matching write snapshot."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional

from core.errors import ValidationError
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected

from .workbench_batch import number, object_fields, public_ref
from .workbench_preflight import local_date

_MAX_MATERIAL_QUANTITY_PLACES = 6
_MATERIAL_QUANTITY_LIMIT = Decimal("1000000000")
MAX_MATERIAL_ARRIVALS = 200
ARRIVALS_LIMIT_MESSAGE = f"每条需求最多登记 {MAX_MATERIAL_ARRIVALS} 次到料。"


def _material_quantity(value: Any, field: str, *, positive: bool = False) -> int:
    value = number(value, field, positive=positive)
    amount = Decimal(str(value))
    if -int(amount.as_tuple().exponent) > _MAX_MATERIAL_QUANTITY_PLACES or amount >= _MATERIAL_QUANTITY_LIMIT:
        raise ValidationError("物料数量最多保留 6 位小数，且单笔小于 10 亿。", field=field)
    return int(amount.scaleb(_MAX_MATERIAL_QUANTITY_PLACES))


def normalize_arrivals(value: Any, path: str, *, max_entries: Optional[int]) -> List[Dict[str, Any]]:
    """Normalize dated arrivals in submitted order; a rejection points at ``<path>.<j>``."""
    if type(value) is not list or (max_entries is not None and len(value) > max_entries):
        raise ValidationError(ARRIVALS_LIMIT_MESSAGE, field=path)
    rows: List[Dict[str, Any]] = []
    seen_keys = set()
    for index, row in enumerate(value):
        item = path + "." + str(index)
        object_fields(row, ("arrival_key", "arrival_date", "quantity"), ("arrival_date",))
        raw_key = row.get("arrival_key")
        arrival_key = _key(raw_key, field=item + ".arrival_key") if raw_key is not None else None
        if arrival_key is not None:
            if arrival_key in seen_keys:
                raise ValidationError("同一条分批到料记录不能重复提交。", field=item + ".arrival_key")
            seen_keys.add(arrival_key)
        if "quantity" in row:
            qty_micro: Optional[int] = _material_quantity(row["quantity"], item + ".quantity", positive=True)
        elif arrival_key is not None:
            qty_micro = None
        else:
            raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
        rows.append(
            {
                "arrival_key": arrival_key,
                "arrival_date": local_date(row["arrival_date"], item + ".arrival_date").isoformat(),
                "qty_micro": qty_micro,
            }
        )
    return rows


def material_row_key(batch_ref: str, requirement_id: int) -> str:
    return f"{batch_ref}{int(requirement_id):016x}"


def _key(value: Any, field: str = "row_key") -> str:
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValidationError("物料需求已变化，请刷新批次后重新核对。", field=field)
    return value


def _unit(value: Any, path: str) -> Optional[str]:
    if value is None:
        return None
    if type(value) is not str or "\x00" in value:
        raise ValidationError("物料计量单位必须是有效文字。", field=path)
    return value.strip() or None


def normalize_material_changes(payload: Any) -> Dict[str, Any]:
    object_fields(payload, ("rows", "removed_keys"), ("rows", "removed_keys"))
    rows, removed = payload["rows"], payload["removed_keys"]
    if type(rows) is not list or type(removed) is not list or len(rows) + len(removed) > 2000:
        raise ValidationError("一次最多维护 2000 条物料需求。", field="rows")
    result = []
    # New requirement rows have no row_key: the submitted position is the identity a quantity rejection points at.
    for index, row in enumerate(rows):
        path = "rows." + str(index)
        # operation_ref 必填：值为 null 表示开工前用料，否则是本批次的整批用料工序。
        object_fields(
            row,
            ("row_key", "material_ref", "required_quantity", "available_quantity", "operation_ref", "arrivals", "unit"),
            ("row_key", "material_ref", "operation_ref"),
        )
        row_key = _key(row["row_key"]) if row["row_key"] is not None else None
        if row_key is None and ("required_quantity" not in row or "available_quantity" not in row):
            raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
        required_micro = (
            _material_quantity(row["required_quantity"], path + ".required_quantity", positive=True)
            if "required_quantity" in row
            else None
        )
        available_micro = (
            _material_quantity(row["available_quantity"], path + ".available_quantity")
            if "available_quantity" in row
            else None
        )
        item: Dict[str, Any] = {
            "row_key": row_key,
            "material_ref": public_ref(row["material_ref"]),
            "required_micro": required_micro,
            "available_micro": available_micro,
            "operation_ref": public_ref(row["operation_ref"]) if row["operation_ref"] is not None else None,
        }
        if "arrivals" in row:
            max_entries = MAX_MATERIAL_ARRIVALS if row_key is None else None
            item["arrivals"] = normalize_arrivals(row["arrivals"], path + ".arrivals", max_entries=max_entries)
        if "unit" in row:
            item["unit"] = _unit(row["unit"], path + ".unit")
        result.append(item)
    removed_keys = [_key(key) for key in removed]
    keys = [row["row_key"] for row in result if row["row_key"] is not None] + removed_keys
    if len(keys) != len(set(keys)):
        raise ValidationError("同一条物料需求不能重复修改或同时移除。", field="rows")
    return {"rows": result, "removed_keys": removed_keys}
