"""Strict CSV/XLSX decoding; blank cells omit, escaped nulls remain explicit."""

import re

from core.errors import ValidationError
from core.models.workbench_resource_file import (
    CODE_FIELDS,
    ENUM_CODES,
    ENUM_LABELS,
    IMPORT_ROW_LIMIT,
    MULTI_CODES,
    NUMERIC_FIELDS,
    PAGE_STATUS_LABELS,
    READONLY,
    REQUIRED,
    column_label,
    header_fields,
    status_words,
)
from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE, extra_sheet_notice
from core.services.workbench.facts.file_source import code_text, has_extra_columns, source_rows

from .file_headers import match_headers
from .file_lists import decode_code_list

NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


def file_error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def _enum_labels(kind, field):
    """导出写出的中文标签；状态另认页面上的叫法（填写说明里写明了），不认英文代号。"""
    labels = {ENUM_LABELS[field][code]: code for code in ENUM_CODES[kind][field]}
    if field == "status":
        labels.update(PAGE_STATUS_LABELS.get(kind, {}))
    return labels


def _decode_enum(kind, value, field):
    labels = _enum_labels(kind, field)
    if type(value) is not str or value not in labels:
        words = (
            status_words(kind)
            if field == "status"
            else "或".join(ENUM_LABELS[field][code] for code in ENUM_CODES[kind][field])
        )
        raise ValidationError(
            "「" + column_label(kind, field) + "」这一列只能填" + words + "，这一行没有导入。", field=field
        )
    return labels[value]


def _decode(kind, value, field, fmt):
    if field in CODE_FIELDS:
        value = code_text(value, field)
    if type(value) is str:
        if "\x00" in value:
            raise ValidationError("这一格含有不支持的空字符，请删除后重新导入。", field=field)
        if fmt == "csv" and value.startswith("'"):
            value = value[1:]
            if value == "":
                return value
        if value == r"\N":
            return None
        if value.startswith("\\\\"):
            value = value[1:]
        if not value.strip():
            raise ValidationError(WHITESPACE_ONLY_CELL_MESSAGE, field=field)
    if field in MULTI_CODES:
        value = decode_code_list(value, field)
    elif field in ENUM_CODES[kind]:
        value = _decode_enum(kind, value, field)
    # 导出的 XLSX 把数字写成文本格（保住全部有效数字），所以 XLSX 里的文本数字和 CSV 一样只认纯数字写法；原文不转浮点，
    # 由文件准入按十进制精确换成整数微秒。
    if field in NUMERIC_FIELDS and type(value) is str and NUMBER.fullmatch(value) is None:
        raise ValidationError(
            "这个格子只能填数字，不能带单位、是或否、千分位逗号，没有导入。请改成纯数字。", field=field
        )
    return value


def _parse(kind, number, values, errors, fields, fmt, readonly):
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
    for index, field in enumerate(fields):
        if field is None:
            continue
        value = values[index] if index < len(values) else None
        try:
            if field in readonly:
                # 只读列不参与业务校验，但要如实记录“实际填写过”（含格错）供参考列提醒与人员技能占位解释；
                # 格错记为 None（读不出文字但键保留在 parsed 中）；CSV 文本剥去导出加的单撇前缀以便与 XLSX 同口径识别“是 / 否”。
                if index in errors:
                    parsed[field] = None
                elif value is not None and value != "":
                    raw = value[1:] if fmt == "csv" and value.startswith("'") else value
                    if raw != "":
                        parsed[field] = raw
                continue
            if index in errors:
                raise ValidationError(errors[index], field=field)
            if value is not None and value != "":
                value = _decode(kind, value, field, fmt)
                # CSV 的防公式前缀剥掉后只剩空串，也按空格子省略；None 仍是显式清除。
                if value != "":
                    parsed[field] = value
        except ValidationError as exc:
            issues.append({"row": number, "field": field, "code": "invalid_input", "message": exc.message})
    return {"row": number, "values": parsed, "errors": issues}


def read_resource_file(kind, content, fmt):
    state = {"sheets": 1}
    source = source_rows(content, fmt, state, error=file_error)
    try:
        header = next(source, None)
        if header is None or header[2]:
            raise file_error("文件第一行不是表头，没有导入。请照模板补上表头行。", field="headers")
        fields = match_headers(
            header[1], header_fields(kind), {key: column_label(kind, key) for key in REQUIRED[kind]}, error=file_error
        )
        rows = []
        for number, values, errors in source:
            if not errors and all(value is None or value == "" for value in values):
                continue
            if len(rows) == IMPORT_ROW_LIMIT:
                raise file_error(
                    "一次最多导入 2000 行，这个文件超了，一行都没有导入。请拆成几个小文件分次上传。", number
                )
            rows.append(_parse(kind, number, values, errors, fields, fmt, READONLY[kind]))
        return rows, extra_sheet_notice(state["sheets"])
    finally:
        source.close()
