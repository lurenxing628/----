"""导入问题清单 CSV 的唯一编码器：12 张表的问题单都按这里写，各表只交自己的问题项和真实定位列。

文件是带 BOM 的 UTF-8 CSV（中文版 Excel 双击就能打开），每格走 ``export_cells.csv_cell`` 同一套写法：
数字样式与公式前缀的文字加一撇，空值写空格子。前四列固定是“Excel 行号、编号、处理结果、问题说明”，后面接调用方
给的定位列（例如报工冲突关联的工序、分件、版本）。
"""

import codecs
import csv
from dataclasses import dataclass
from io import StringIO
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Tuple

from core.models.workbench_action_values import FileDownload

from .export_cells import csv_cell

STANDARD_COLUMNS = ("Excel 行号", "编号", "处理结果", "问题说明")


@dataclass(frozen=True)
class ImportIssue:
    """问题单里的一个问题。

    ``row`` 是文件里的 Excel 行号；不来自文件某一行的问题（例如批次整批替换时库里待删的批次删不了）写 None，行号格留空。
    ``code`` 是这个问题对应的编号（资料编号、批次号、报工单号），认不出编号时写 None。``result`` 是处理结果，
    ``message`` 是给用户看的问题说明。``locations`` 是这个问题涉及的每一处定位，按调用方的定位列顺序给值，
    每一处展开成一行（报工一条冲突关联几道工序就写几行）；没有定位的问题给空元组，写一行、定位列留空。
    """

    row: Optional[int]
    code: Optional[str]
    result: str
    message: str
    locations: Tuple[Sequence[Any], ...]


def _lines(issue: ImportIssue, blank: Sequence[None]) -> Iterator[List[str]]:
    standard: Tuple[Any, ...] = (issue.row, issue.code, issue.result, issue.message)
    for location in issue.locations or (blank,):
        yield [csv_cell(value) for value in standard + tuple(location)]


def import_issues_csv(stem: str, issues: Iterable[ImportIssue], *, locators: Sequence[str]) -> FileDownload:
    """把问题项写成“{stem}导入问题.csv”。``locators`` 是定位列的列名，没有定位列的表传空元组。"""
    blank = (None,) * len(locators)
    text = StringIO()
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(STANDARD_COLUMNS + tuple(locators))
    count = 0
    for issue in issues:
        for line in _lines(issue, blank):
            writer.writerow(line)
            count += 1
    return FileDownload(stem + "导入问题.csv", "text/csv; charset=utf-8", codecs.BOM_UTF8 + text.getvalue().encode("utf-8"),
                        count)
