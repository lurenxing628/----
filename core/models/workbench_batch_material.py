"""Batch-scoped material edits; row keys require the matching write snapshot."""

from decimal import Decimal

from core.errors import ValidationError

from .workbench_batch import number, object_fields, public_ref
from .workbench_preflight import local_date

_MAX_MATERIAL_QUANTITY_PLACES = 6
_MATERIAL_QUANTITY_LIMIT = Decimal("1000000000")
MAX_MATERIAL_ARRIVALS = 200
# 批次拆卡树最多 1 张主批 + 3 张分卡 + 3 张子卡 = 7 张卡，撤销拆批逐笔追加归并后的存量行最多 1400 笔。
_MAX_STORED_ARRIVALS = 1400
ARRIVALS_LIMIT_MESSAGE = f"每条需求最多登记 {MAX_MATERIAL_ARRIVALS} 次到料。"


def _material_quantity(value, field, *, positive=False):
    value = number(value, field, positive=positive)
    amount = Decimal(str(value))
    if -int(amount.as_tuple().exponent) > _MAX_MATERIAL_QUANTITY_PLACES or amount >= _MATERIAL_QUANTITY_LIMIT:
        raise ValidationError("物料数量最多保留 6 位小数，且单笔小于 10 亿。", field=field)
    return value


def normalize_arrivals(value, path, *, max_entries):
    """Arrivals are stored in date order; a rejection points at the submitted position ``<path>.<j>``."""
    if type(value) is not list or len(value) > max_entries:
        raise ValidationError(ARRIVALS_LIMIT_MESSAGE, field=path)
    rows = []
    for index, row in enumerate(value):
        item = path + "." + str(index)
        object_fields(row, ("arrival_date", "quantity"), ("arrival_date", "quantity"))
        rows.append(
            {
                "arrival_date": local_date(row["arrival_date"], item + ".arrival_date").isoformat(),
                "quantity": _material_quantity(row["quantity"], item + ".quantity", positive=True),
            }
        )
    return sorted(rows, key=lambda row: (row["arrival_date"], row["quantity"]))


def material_row_key(batch_ref, requirement_id):
    return f"{batch_ref}{int(requirement_id):016x}"


def _key(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValidationError("物料需求已变化，请刷新批次后重新核对。", field="row_key")
    return value


def _unit(value, path):
    if value is None:
        return None
    if type(value) is not str or "\x00" in value:
        raise ValidationError("物料计量单位必须是有效文字。", field=path)
    return value.strip() or None


def normalize_material_changes(payload):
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
            ("row_key", "material_ref", "required_quantity", "available_quantity", "operation_ref"),
        )
        item = {
            "row_key": _key(row["row_key"]) if row["row_key"] is not None else None,
            "material_ref": public_ref(row["material_ref"]),
            "required_quantity": _material_quantity(
                row["required_quantity"], path + ".required_quantity", positive=True
            ),
            "available_quantity": _material_quantity(row["available_quantity"], path + ".available_quantity"),
            "operation_ref": public_ref(row["operation_ref"]) if row["operation_ref"] is not None else None,
        }
        if "arrivals" in row:
            max_entries = MAX_MATERIAL_ARRIVALS if item["row_key"] is None else _MAX_STORED_ARRIVALS
            item["arrivals"] = normalize_arrivals(row["arrivals"], path + ".arrivals", max_entries=max_entries)
        if "unit" in row:
            item["unit"] = _unit(row["unit"], path + ".unit")
        result.append(item)
    removed_keys = [_key(key) for key in removed]
    keys = [row["row_key"] for row in result if row["row_key"] is not None] + removed_keys
    if len(keys) != len(set(keys)):
        raise ValidationError("同一条物料需求不能重复修改或同时移除。", field="rows")
    return {"rows": result, "removed_keys": removed_keys}
