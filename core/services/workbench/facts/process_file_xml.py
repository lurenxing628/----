"""Worksheet XML invariants that openpyxl otherwise normalizes or hides."""

import re
from shutil import copyfileobj
from tempfile import SpooledTemporaryFile
from xml.etree import ElementTree

from core.services.common.excel_templates import escaped_worksheet_blocks

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_COORDINATE = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)\Z")


def _sheet_cells(stream, error):
    """Yield (row number, 1-based column, cell element) in physical order, rejecting duplicate/out-of-order records."""
    from openpyxl.utils import column_index_from_string

    previous, data = 0, None
    for event, node in ElementTree.iterparse(stream, events=("start", "end")):
        if event == "start" and node.tag == _NS + "sheetData":
            data = node
        if event != "end" or node.tag != _NS + "row":
            continue
        number = int(node.attrib.get("r", "0"))
        if not previous < number <= 1048576:
            raise error("这个 XLSX 的行号有重复、倒序或不合法。请用 Excel 另存一份后重新上传。", max(1, number))
        previous = number
        column = 0
        for cell in node:
            if cell.tag != _NS + "c":
                continue
            match = _COORDINATE.fullmatch(cell.attrib.get("r", ""))
            if match is None:
                raise error("这个 XLSX 有单元格缺少坐标，系统不猜它原来在哪。请用 Excel 另存一份后重新上传。", number)
            current = column_index_from_string(match[1])
            if int(match[2]) != number or not column < current <= 16384:
                raise error("这个 XLSX 有重复、倒序或错位的单元格。请用 Excel 另存一份后重新上传。", number)
            column = current
            yield number, current, cell
        node.clear()
        if data is not None:
            data.clear()


def check_sheet_order(stream, *, error):
    """Reject duplicate/out-of-order physical records before read-only iteration."""
    for _cell in _sheet_cells(stream, error):
        pass


def lacks_saved_result(cell):
    """公式格没保存计算结果：没有 <v>，或 <v> 是空的而结果不是文字（t="str" 的空 <v> 是公式算出的空文字）。

    各导入表认“没缓存结果的公式格”只用这一个判定：``uncached_formula_cells`` 逐格调用它，自己逐格读表的
    读者（报工文件的 ``field_report_files_xml``）在那一遍里直接调用它。"""
    if cell.find(_NS + "f") is None:
        return False
    value = cell.find(_NS + "v")
    return value is None or (not value.text and cell.get("t") != "str")


def uncached_formula_cells(stream, *, error):
    """导入的那张表：做与 check_sheet_order 相同的结构检查，同一遍交出没保存计算结果的公式格 {(行号, 从 0 起的列序)}。

    openpyxl 按保存的结果读公式格，没保存结果的读出来和空格子一样，只能在这里按坐标认出来。"""
    return {(number, column - 1) for number, column, cell in _sheet_cells(stream, error) if lacks_saved_result(cell)}


def preserve_carriage_returns(ws):
    """XML character references preserve CR; literal CR is normalized on read."""
    ws.close()
    with open(ws._writer.out, "rb") as source:
        if not any(b"\r" in block for block in iter(lambda: source.read(64 * 1024), b"")):
            return
    with SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b") as escaped:
        with open(ws._writer.out, "rb") as source:
            for block in escaped_worksheet_blocks(iter(lambda: source.read(64 * 1024), b"")):
                escaped.write(block)
        escaped.seek(0)
        with open(ws._writer.out, "wb") as target:
            copyfileobj(escaped, target)
