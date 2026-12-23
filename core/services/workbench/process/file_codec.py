"""Pure bytes codec, with no DB, process parsing, preview or write authority.

decode_process_file(kind, content, fmt) -> list of
{row: source line (CSV physical start line / XLSX row), values: sparse canonical
mapping, errors: [{row, field, code, message}]}. File/header/limit failures raise
ValidationError with details.row. All duplicate-key occurrences are diagnosed.
Key cells (REQUIRED) are diagnosed here only: a key in values is admitted (typed,
not blank); a missing key already carries its error, so the domain reads keys
as given and never re-judges them.
Never partially apply this list: the caller must reject a batch with any errors.
kind, fmt (csv|xlsx) and the bounded content arrive admitted by the upload route;
fmt selects the CSV or XLSX reader.

encode_process_file(kind, rows, fmt) -> FileDownload. kind and fmt arrive admitted
by the export and template routes. Rows is a one-pass
iterable of canonical mappings, not decoded row envelopes; [] emits headers only.
No import cap applies to exports. Missing keys and empty strings emit blanks;
None emits \\N. Literal leading backslashes are doubled. CSV prefixes every
nonempty cell with one reversible apostrophe. XLSX explicitly types text,
including decimal numbers to preserve precision. Source exports use Chinese.
Hours/days keep their written value (plain decimal text or an XLSX number cell,
never TRUE/FALSE), unconverted, for the domain's exact decimal admission to
microseconds; sequence/group bounds decode to exact positive safe integers
1..2**53-1 (text digits or safe XLSX integers, matching positive_count_check).
Null legality, finiteness and hour/cycle value ranges (the stage-input rules)
and group/source/name assertions belong to the domain; this codec never fills
absent fields.
"""

from core.errors import ValidationError
from core.models.workbench_process_file import (
    IMPORT_ROW_LIMIT,
    LABELS,
    REQUIRED,
    file_columns,
    file_error,
)
from core.models.workbench_table_descriptor import extra_sheet_notice
from core.services.workbench.facts.file_headers import match_headers
from core.services.workbench.facts.file_source import FileReadMessages, has_extra_columns, source_rows

from .file_values import decode_value
from .file_writer import write_csv, write_xlsx

__all__ = ["decode_process_file", "encode_process_file"]

_CSV_ERROR = "这个 CSV 的文字编码认不出来，或者引号不成对，系统不替你补引号。请用 Excel 另存为 CSV 后重新上传。"
_READ_MESSAGES = FileReadMessages(
    csv_encoding=_CSV_ERROR,
    csv_format=_CSV_ERROR,
    xlsx_empty="这个 XLSX 里没有工作表。请用 Excel 另存为 xlsx 后重新上传。",
    xlsx_read="这个 XLSX 读不出来。请确认文件完整、单元格格式正常后重新上传。",
    xlsx_error="不接受显示为 Excel 错误值的单元格，请填写实际值。",
)


def _header_fields(kind):
    """工艺文件认的表头：模板中文列名、英文字段名，路线表另认“工艺路线字符串”；同义的两列一起出现算重复列。"""
    columns = file_columns(kind)
    names = {LABELS[field]: field for field in columns}
    if kind == "route":
        names["工艺路线字符串"] = "route_raw"
    names.update({field: field for field in columns})
    return names


def _issue(row, field, message, code="invalid_input"):
    row["errors"].append({"row": row["row"], "field": field, "code": code, "message": message})


def _parse_row(kind, number, values, cell_errors, fields, file_format):
    row = {"row": number, "values": {}, "errors": []}
    if has_extra_columns(values, cell_errors, len(fields)):
        _issue(row, "columns", "这一行有表头里没有的多余列。请删掉多余的列后重新导入。")
    for index, field in enumerate(fields):
        value = values[index] if index < len(values) else None
        if index in cell_errors:
            _issue(row, field, cell_errors[index])
        elif value is not None and value != "":
            try:
                parsed = decode_value(value, field, number, file_format)
                if parsed != "":
                    row["values"][field] = parsed
            except ValidationError as exc:
                _issue(row, field, exc.message)
    # 关键列只在这里判：类型不对、缺、空、只有空白各报一次，这样的值不留在 values 里。
    for field in REQUIRED[kind]:
        value = row["values"].get(field)
        if value is None or type(value) is str and not value.strip():
            row["values"].pop(field, None)
            if not any(error["field"] == field for error in row["errors"]):
                _issue(row, field, LABELS[field] + "不能留空。请补填后重新导入。")
    return row


def _duplicates(kind, rows):
    occurrences = {}
    for row in rows:
        # _parse_row has already dropped a missing or blank key cell, so only a missing one is left to skip.
        key = tuple(row["values"].get(field) for field in REQUIRED[kind])
        if None in key:
            continue
        occurrences.setdefault(key, []).append(row)
    for repeated in occurrences.values():
        if len(repeated) > 1:
            first = repeated[0]["row"]
            for row in repeated:
                _issue(
                    row,
                    REQUIRED[kind][-1],
                    "同一图号"
                    + ("和工序" if kind == "hours" else "")
                    + "在文件中重复，第一次出现在第 "
                    + str(first)
                    + " 行。请合并重复行后重新导入。",
                    "duplicate_entry",
                )


def decode_process_file(kind, content, fmt):
    state = {"sheets": 1}
    source = source_rows(content, fmt, state, error=file_error, messages=_READ_MESSAGES)
    try:
        header = next(source, None)
        if header is None or header[2]:
            raise file_error("文件没有有效表头。请下载模板对照后重新导入。", field="headers")
        fields = match_headers(
            header[1], _header_fields(kind), {field: LABELS[field] for field in REQUIRED[kind]}, error=file_error
        )
        rows = []
        for number, values, errors in source:
            if not errors and all(value is None or value == "" for value in values):
                continue
            if len(rows) == IMPORT_ROW_LIMIT:
                raise file_error("一次最多导入 2000 行。请拆分文件后重新导入。", number)
            rows.append(_parse_row(kind, number, values, errors, fields, fmt))
        _duplicates(kind, rows)
        return rows, extra_sheet_notice(state["sheets"])
    finally:
        source.close()


def encode_process_file(kind, rows, fmt, *, template=False):
    return write_csv(kind, rows) if fmt == "csv" else write_xlsx(kind, rows, template)
