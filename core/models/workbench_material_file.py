"""Private material batch contracts; no HTTP tokens or database connections.

MaterialPreview.document is canonical JSON retained with the original file source.
as_dict() returns the read-only body dictionary built at construction time. The API
binds its opaque preview reference to that source and the short-lived write context.
Confirmation routes pass {"preview_ref": ref} as CommandService.normalized_input and
replay that original intent before resolving an expired preview.

Document shape: {operation, request, rows, summary, notices}. Rows contain
{row, business_code, action, input, expected, result, changes, errors,
requires_confirmation}; expected holds identity and the active material row
(including requirement_count), or identity/material None with identity_history
for a new material, or None when unresolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict

from core.errors import ValidationError
from core.models.enums import MATERIAL_STATUS_VALUES
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_material_query import MaterialPageRequest
from core.models.workbench_resource_status import table_status_label
from core.models.workbench_table_descriptor import DEFAULT_IMPORT_BYTE_LIMIT, UPSERT_ONLY, carry_over_by_code
from core.shared.refs import is_ref

IMPORT_ROW_LIMIT = 2000
HEADERS = ("物料编号", "名称", "规格", "单位", "库存数量", "状态", "备注", "创建时间")
COLUMNS = ("business_code", "label", "spec", "unit", "stock_qty", "status", "remark", "created_at")
HEADER_FIELDS: Dict[str, str] = dict(zip(HEADERS, COLUMNS))
MATERIAL_COLUMNS = ("material_id", "name", "spec", "unit", "stock_qty", "status", "remark", "created_at")
READONLY = ("created_at",)
REQUIRED = ("business_code",)
NULLABLE = ("spec", "unit", "remark")
#: 物料文件与物料页面同一叫法（启用、停用）。
STATUS_LABELS = {status: table_status_label("material", status) for status in MATERIAL_STATUS_VALUES}
STATUS_VALUES = {label: key for key, label in STATUS_LABELS.items()}
ENUMS = {"status": tuple(STATUS_LABELS.values())}
_VALUE_HINTS = {
    "business_code": "物料编号，例如 MAT-001；不填就不知道改哪一条",
    "label": "名称；新增时必须填，已有的留空保持原样",
    "spec": "规格；要清除请填“清除”",
    "unit": "单位，例如 kg；要清除请填“清除”；已被批次物料需求使用的物料，单位不可修改或清除",
    "stock_qty": "库存数量，填数字，不要带单位或千分位逗号",
    "status": "填写启用或停用",
    "remark": "选填备注；要清除请填“清除”（文字本身就是“清除”时写 \\清除）",
    "created_at": "导出时带出的创建时间，导入时不看这一列",
}
_ERROR_HINTS = {
    "business_code": "留空、有首尾空格、填了小数或日期、或同一份文件里出现了两次",
    "label": "新增时留空",
    "spec": "只填了空格",
    "unit": "尝试修改或清除已被批次物料需求使用的物料单位",
    "stock_qty": "不是数字，或者带了单位、「是/否」、千分位逗号",
    "status": "填了启用、停用以外的词",
    "remark": "只填了空格",
    "created_at": "这一列不校验",
}
_GENERAL_RULES = (
    "一次最多导入 " + str(IMPORT_ROW_LIMIT) + " 行。",
    "按编号增量更新：编号已有的更新，没有的新增，文件里没写的物料完全不动，不会被删除。",
    "空格子表示这一项保持原样，不是清除；要清除规格、单位或备注请填“清除”（文字本身就是“清除”时写 \\清除）。",
    "已被批次物料需求使用的物料，其计量单位不可修改或清除。",
    "状态只填与页面相同的启用或停用。",
    "只读列仅供参考，不导入。",
)
_SAMPLE_ROWS = (
    ("MAT-001", "45# 圆钢", "D25", "kg", "12.375", "启用", "常备料"),
    ("MAT-002", "铝板", "3mm", "张", "40", "停用", ""),
)


def table_descriptor():
    """模板与填写说明生成器的唯一入口，12 张表统一形状。物料只有一张表，不分 kind。"""
    columns = []
    for index, key in enumerate(COLUMNS):
        readonly = key in READONLY
        columns.append(
            {
                "key": key,
                # 标签就是文件里真正的表头，读取器按它认列，不能在这里加后缀。
                "label": HEADERS[index],
                "required": key in REQUIRED,
                "readonly": readonly,
                "value_hint": _VALUE_HINTS[key],
                "error_hint": _ERROR_HINTS[key],
                "enum": ENUMS.get(key) if not readonly else None,
                "nullable": key in NULLABLE,
            }
        )
    return {
        "table_id": "material",
        "display_name": "物料",
        "sheet_name": "物料",
        "file_stem": "物料",
        "columns": columns,
        "general_rules": _GENERAL_RULES,
        "carry_over": carry_over_by_code(),
        "sample_rows": _SAMPLE_ROWS,
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": UPSERT_ONLY,
    }


def scope_request(scope: Any, *, size: Any = 20) -> MaterialPageRequest:
    """Filter identity without a page number; ``size`` is the viewed list's page size. {} means the full collection."""
    allowed = {"query", "status", "sort", "direction", "column_filters"}
    if type(scope) is not dict or any(type(key) is not str or key not in allowed for key in scope):
        raise ValidationError("物料范围只能包含搜索、状态、排序和列筛选，不接受页码。", field="scope")
    return MaterialPageRequest(**scope, size=size)


def wire_scope(request: MaterialPageRequest) -> Dict[str, Any]:
    """A validated request's scope as its wire dictionary, without kind or page size."""
    return {key: value for key, value in request.scope().items() if key not in ("kind", "size")}


def normalize_refs(refs: Any, *, allow_empty: bool = False):
    if type(refs) is not list or (not refs and not allow_empty):
        raise ValidationError("请先选择要操作的物料。", field="refs")
    if any(not is_ref(ref) for ref in refs):
        raise ValidationError("物料选择已失效，请刷新后重新选择。", field="refs")
    if len(set(refs)) != len(refs):
        raise ValidationError("物料选择里有重复，请重新选择。", field="refs")
    return refs


@dataclass(frozen=True)
class MaterialPreview(AtomicActionPreview):
    stale_message = "物料数据已更新，没有写入数据。请点「重新预检」并核对整批内容。"


def preview_row(number, *, action=None, normalized=None):
    return {
        "row": number,
        "business_code": None,
        "entity_ref": None,
        "action": action,
        "input": normalized,
        "expected": None,
        "result": "rejected",
        "changes": {},
        "errors": [],
        "notes": [],
        "requires_confirmation": False,
        "reference_fields": [],
    }
