"""共享表格导出容量、XLSX 单元格原生文本契约与 CSV 公式前缀转义原语。"""

from __future__ import annotations

from io import BytesIO
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_parse import ILLEGAL_XML_CHARS_RE

XLSX_MAX_ROWS = 1_048_576
XLSX_MAX_CELL_CHARS = 32767


def _is_xlsx_text_part(filename: str) -> bool:
    return filename == "xl/sharedStrings.xml" or (
        filename.startswith("xl/worksheets/") and filename.endswith(".xml")
    )


def preserve_xlsx_archive_carriage_returns(xlsx_bytes: bytes) -> bytes:
    """将普通 Workbook() 打包出的 XML 单元格裸 CR 替换为 &#13;，回读不被 XML 解析器归一为 LF。"""
    with ZipFile(BytesIO(xlsx_bytes), "r") as source:
        infos = source.infolist()
        patched = {}
        for item in infos:
            if _is_xlsx_text_part(item.filename):
                raw = source.read(item.filename)
                if b"\r" in raw:
                    patched[item.filename] = raw.replace(b"\r", b"&#13;")
        if not patched:
            return xlsx_bytes
        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as target:
            for item in infos:
                data = patched[item.filename] if item.filename in patched else source.read(item.filename)
                info = ZipInfo(filename=item.filename, date_time=item.date_time)
                info.compress_type = item.compress_type
                info.external_attr = item.external_attr
                target.writestr(info, data)
        return output.getvalue()


def has_invalid_xlsx_text(value: Any) -> bool:
    return isinstance(value, str) and (
        len(value) > XLSX_MAX_CELL_CHARS or ILLEGAL_XML_CHARS_RE.search(value) is not None
    )


def validate_xlsx_cell(value: Any) -> Any:
    if isinstance(value, str):
        if ILLEGAL_XML_CHARS_RE.search(value) is not None:
            raise WorkbenchCommandRejected(
                "invalid_export_character",
                "内容包含 Excel 文件不支持的控制字符，请改用 CSV 导出。",
                422,
            )
        if len(value) > XLSX_MAX_CELL_CHARS:
            raise WorkbenchCommandRejected(
                "export_too_large",
                "单元格内容超过 XLSX 上限，请改用 CSV 导出；系统没有截断内容。",
                413,
            )
    return value


def mark_xlsx_text_cell(cell: Any, value: Any) -> Any:
    if isinstance(value, str):
        cell.data_type = "s"
        cell.number_format = "@"
    return cell


def sanitize_export_cell(value: Any) -> Any:
    """CSV 公式注入前缀转义；不静默删除任何原文字符。"""
    if isinstance(value, str) and value and (
        value.lstrip()[:1] in ("=", "+", "-", "@") or value[0] in ("\t", "\r", "\n")
    ):
        return "'" + value
    return value
