"""导入问题清单 CSV 编码器：带 BOM 的 UTF-8、防公式与数字样式的文字加一撇、行号可以留空、一个问题按定位展开多行。"""

import codecs
import csv
from io import StringIO

from core.services.workbench.facts.file_issues_csv import ImportIssue, import_issues_csv


def _rows(download):
    assert download.content.startswith(codecs.BOM_UTF8)
    return list(csv.reader(StringIO(download.content[len(codecs.BOM_UTF8):].decode("utf-8"))))


def test_issue_list_is_a_bom_csv_with_the_standard_columns_and_escaped_cells():
    download = import_issues_csv("设备", [
        ImportIssue(3, "M1", "这一行没有导入", "=cmd|' /C calc'!A0", ()),
        ImportIssue(4, "0012", "这一行没有导入", "@SUM(1)", ()),
        ImportIssue(5, None, "这一行没有导入", "编号请填文字或整数。", ()),
    ], locators=())
    assert (download.filename, download.mime_type, download.row_count) == ("设备导入问题.csv", "text/csv; charset=utf-8", 3)
    assert _rows(download) == [
        ["Excel 行号", "编号", "处理结果", "问题说明"],
        ["3", "M1", "这一行没有导入", "'=cmd|' /C calc'!A0"],
        ["4", "'0012", "这一行没有导入", "'@SUM(1)"],
        ["5", "", "这一行没有导入", "编号请填文字或整数。"],
    ]


def test_issue_without_a_file_row_leaves_the_row_number_blank():
    """批次整批替换时，库里待删的批次删不了：这个问题不来自文件某一行，行号格留空，编号写批次号。"""
    download = import_issues_csv("批次", [ImportIssue(None, "B9", "整份没有导入", "这个批次已经开工，不能删除。", ())],
                                 locators=())
    assert _rows(download)[1] == ["", "B9", "整份没有导入", "这个批次已经开工，不能删除。"]


def test_one_issue_expands_into_one_line_per_location():
    """报工一条冲突关联几道工序就写几行；没有定位的问题写一行、定位列留空。"""
    download = import_issues_csv("报工", [
        ImportIssue(7, "R1", "这一行没有导入", "和已有报工时间重叠。", (("B1 / 10 车削", "P1", 3), ("B1 / 20 铣削", None, 3))),
        ImportIssue(8, "R2", "这一行没有导入", "本次完成数量要填数字。", ()),
    ], locators=("关联工序", "分件", "正式版本"))
    assert download.row_count == 3
    assert _rows(download) == [
        ["Excel 行号", "编号", "处理结果", "问题说明", "关联工序", "分件", "正式版本"],
        ["7", "R1", "这一行没有导入", "和已有报工时间重叠。", "B1 / 10 车削", "P1", "3"],
        ["7", "R1", "这一行没有导入", "和已有报工时间重叠。", "B1 / 20 铣削", "", "3"],
        ["8", "R2", "这一行没有导入", "本次完成数量要填数字。", "", "", ""],
    ]
