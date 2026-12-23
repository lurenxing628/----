"""Preserve physical row/cell boundaries before openpyxl normalizes the sheet."""

import posixpath
import re
import zlib
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Dict, NoReturn, Set, Tuple, Union
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.process_file_xml import lacks_saved_result

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_MAX_EXCEL_ROW = 1048576
_MAX_EXCEL_COL = 16384
_CELL_REF_RE = re.compile(r"([A-Z]+)([1-9][0-9]*)")
_CELL_STRUCTURE_MESSAGE = "文件存在重复、倒序或错位的单元格，请按模板修正。"


def _column_index(letters: str) -> int:
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index - 1


def invalid(message: str) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 422)


def _sheet(archive, names):
    book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    sheets_nodes = [node for node in book if node.tag.endswith("}sheets") or node.tag == "sheets"]
    if (
        book.tag != NS + "workbook"
        or len(sheets_nodes) != 1
        or sheets_nodes[0].tag != NS + "sheets"
        or not len(sheets_nodes[0])
    ):
        invalid("工作簿缺少首张工作表。")
    sheets = sheets_nodes[0]
    if any(child.tag != NS + "sheet" for child in sheets):
        invalid("第一张工作表损坏，请重新保存文件后导入。")
    target_id = sheets[0].get(REL + "id")
    if not target_id:
        invalid("第一张工作表损坏，请重新保存文件后导入。")
    relationships = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    if relationships.tag != PKG_REL + "Relationships" or any(
        node.tag != PKG_REL + "Relationship" for node in relationships
    ):
        invalid("第一张工作表损坏，请重新保存文件后导入。")
    links = [node for node in relationships if node.get("Id") == target_id]
    if (
        len(links) != 1
        or links[0].get("TargetMode") == "External"
        or links[0].get("Type") != "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
    ):
        invalid("第一张工作表损坏，请重新保存文件后导入。")
    target = links[0].get("Target", "")
    sheet_path = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
    if (
        not target
        or sheet_path != posixpath.normpath(sheet_path)
        or sheet_path.startswith("/")
        or sheet_path not in names
    ):
        invalid("第一张工作表损坏，请重新保存文件后导入。")
    return sheet_path


def check_package(content):
    """整份工作簿的结构检查，交出报工记录表的原始数字与原生日期格 {(行号, 从 0 起的列序): 原文}、没保存计算结果的
    公式格按行索引 {行号: {从 0 起的列序}}，以及最后一个含原始值/内联文字/公式的物理行号。报工记录表只读一遍（``_rows``）。"""
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            names = {item.filename for item in entries}
            if len(entries) != len(names) or any(item.flag_bits & 1 for item in entries):
                invalid("不接受加密或含重复文件项的工作簿。")
            if sum(item.file_size for item in entries) > 64 * 1024 * 1024:
                invalid("工作簿解压后超过读取上限。")
            types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
            workbook_parts = [
                node
                for node in types
                if "spreadsheetml" in node.get("ContentType", "")
                and "main+xml" in node.get("ContentType", "")
                or "macroEnabled.main+xml" in node.get("ContentType", "")
            ]
            if (
                len(workbook_parts) != 1
                or not workbook_parts[0].tag.endswith("Override")
                or workbook_parts[0].get("ContentType")
                != "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
                or workbook_parts[0].get("PartName") != "/xl/workbook.xml"
            ):
                invalid("这不是标准的 XLSX 文件，只把扩展名改成 .xlsx 不行。")
            sheet_path = _sheet(archive, names)
            with archive.open(sheet_path) as xml_stream:
                rows, uncached, last_payload_row = _rows(xml_stream)
            # 上面已经整份读过的四个部件不再重读；其余 XML 部件逐个流式读一遍，损坏的文件在这里就被拒绝。
            parsed = {"[Content_Types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels", sheet_path}
            for name in sorted(names - parsed):
                if name.endswith((".xml", ".rels")):
                    with archive.open(name) as xml_stream:
                        for _event, node in ElementTree.iterparse(xml_stream, events=("end",)):
                            node.clear()
            return rows, uncached, last_payload_row
    except WorkbenchCommandRejected:
        raise
    except (BadZipFile, OSError, ElementTree.ParseError, KeyError, ValueError, zlib.error) as exc:
        raise WorkbenchCommandRejected(
            "invalid_input", "这个 XLSX 的内部结构不对，系统没有跳过文件内容。请重新下载模板再填。", 422
        ) from exc


def _rows(stream):
    """一遍读完报工记录表：只做物理行号、单元格坐标与合并单元格的结构检查（不按纯格式尾列或纯格式尾行拒绝），
    交出原始数值/原生日期、按行索引的无缓存公式列，以及最后一行带内容或公式元素的物理行号；行列业务边界由解码层按实际内容判定。"""
    previous = 0
    last_payload_row = 1
    raw_cells: Dict[Tuple[int, int], Union[Decimal, str]] = {}
    uncached_by_row: Dict[int, Set[int]] = {}
    for _event, node in ElementTree.iterparse(stream, events=("end",)):
        if node.tag == NS + "mergeCell":
            invalid("第一张报工记录表里不能有合并单元格。")
        if node.tag != NS + "row":
            continue
        number = int(node.get("r", "0"))
        if not previous < number <= _MAX_EXCEL_ROW:
            invalid("这个 XLSX 的行号有重复、倒序或不合法，请重新保存文件后导入。")
        previous, column_index = number, -1
        row_has_payload = False
        for cell in node:
            if cell.tag != NS + "c":
                invalid(_CELL_STRUCTURE_MESSAGE)
            match = _CELL_REF_RE.fullmatch(cell.get("r", ""))
            if match is None or int(match[2]) != number:
                invalid(_CELL_STRUCTURE_MESSAGE)
            col_index = _column_index(match[1])
            if col_index <= column_index or col_index >= _MAX_EXCEL_COL:
                invalid(_CELL_STRUCTURE_MESSAGE)
            column_index = col_index
            if lacks_saved_result(cell):
                uncached_by_row.setdefault(number, set()).add(col_index)
                row_has_payload = True
                continue
            v_node = cell.find(NS + "v")
            if v_node is not None:
                row_has_payload = True
                cell_type = cell.get("t", "n")
                if cell_type in ("", "n"):
                    raw_text = (v_node.text or "").strip()
                    try:
                        parsed_decimal = Decimal(raw_text)
                    except InvalidOperation:
                        invalid("这个 XLSX 文件里的数字格损坏，请重新保存文件后导入。")
                    if not parsed_decimal.is_finite():
                        invalid("这个 XLSX 文件里的数字格损坏，请重新保存文件后导入。")
                    raw_cells[(number, col_index)] = parsed_decimal
                elif cell_type == "d":
                    # openpyxl 读 <c t="d"> 只按前缀匹配，会把 Z、+08:00 这类时区后缀悄悄丢掉；留下原文交给时间列核对。
                    raw_cells[(number, col_index)] = v_node.text or ""
            elif cell.find(NS + "is") is not None:
                row_has_payload = True
        if row_has_payload:
            last_payload_row = number
        node.clear()
    return raw_cells, uncached_by_row, last_payload_row
