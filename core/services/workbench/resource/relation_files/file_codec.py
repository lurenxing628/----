"""严格解析 CSV/XLSX。空格子表示不修改，转义空值表示明确清除。规则与资源文件家族逐条对齐。

每行先认出操作和两端编号，再决定解码哪些属性格：“操作”填“删除”的行只认工号和设备编号，
技能等级、主操设备格填了什么都不解码、不报错。"""

from core.errors import ValidationError
from core.models.workbench_relation_file import (
    CODE_FIELDS,
    DELETE_ACTION,
    IMPORT_ROW_LIMIT,
    LABELS,
    READONLY,
    REQUIRED,
    public_columns,
)
from core.models.workbench_table_descriptor import extra_sheet_notice
from core.services.workbench.facts.file_codec import decode_clear_or_text
from core.services.workbench.facts.file_headers import match_headers
from core.services.workbench.facts.file_source import cell_filled, code_text, has_extra_columns, source_rows

ACTION_INVALID_MESSAGE = "操作列留空表示新增或更新关联，要解除关联请填“删除”。"


def file_error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def _decode(kind, value, field, fmt):
    if field in CODE_FIELDS:
        value = code_text(value, field)
    if type(value) is str:
        return decode_clear_or_text(
            value,
            field,
            fmt,
            label=LABELS[field],
            clearable=False,
            required=field in REQUIRED[kind],
            reject_message=ACTION_INVALID_MESSAGE if field == "action" else None,
        )
    return value


def _decode_cell(kind, number, field, value, error, fmt, parsed, issues):
    """一个可写格：读文件时这一格已出错或只填了空格就记进 ``issues``，留空不进 ``parsed``。"""
    try:
        if error is not None:
            raise ValidationError(error, field=field)
        if value is not None and value != "":
            decoded = _decode(kind, value, field, fmt)
            if decoded != "":
                parsed[field] = decoded
    except ValidationError as exc:
        issues.append({"row": number, "field": field, "code": "invalid_input", "message": exc.message})


def _parse(number, values, errors, fields, fmt, kind):
    parsed, issues = {}, []
    if has_extra_columns(values, errors, len(fields)):
        issues.append(
            {
                "row": number,
                "field": "columns",
                "code": "invalid_input",
                "message": "这一行的列数比表头多，多出来的内容没有导入。请删掉多余的列。",
            }
        )
    attributes = []
    for index, field in enumerate(fields):
        value = values[index] if index < len(values) else None
        if field in READONLY[kind]:
            if cell_filled(values, errors, index):
                parsed[field] = None if index in errors else value
        elif field in REQUIRED[kind] or field == "action":
            _decode_cell(kind, number, field, value, errors.get(index), fmt, parsed, issues)
        else:
            attributes.append((field, value, errors.get(index)))
    if parsed.get("action") != DELETE_ACTION:
        for field, value, error in attributes:
            _decode_cell(kind, number, field, value, error, fmt, parsed, issues)
    return {"row": number, "values": parsed, "errors": issues}


def read_relation_file(kind, content, fmt):
    state = {"sheets": 1}
    source = source_rows(content, fmt, state, error=file_error)
    try:
        header = next(source, None)
        if header is None or header[2]:
            raise file_error("文件第一行不是表头，没有导入。请照模板补上表头行。", field="headers")
        fields = match_headers(
            header[1],
            {column["label"]: column["key"] for column in public_columns(kind)},
            {key: LABELS[key] for key in REQUIRED[kind]},
            error=file_error,
        )
        rows = []
        for number, values, errors in source:
            if not errors and all(value is None or value == "" for value in values):
                continue
            if len(rows) == IMPORT_ROW_LIMIT:
                raise file_error("一次最多导入 2000 行，请拆成多个文件分批上传。", number)
            rows.append(_parse(number, values, errors, fields, fmt, kind))
        return rows, extra_sheet_notice(state["sheets"])
    finally:
        source.close()
