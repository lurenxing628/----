"""日历文件测试的独立取值口径：直接读 WorkCalendar 表，不调生产读取来验证生产写入。"""

import csv
from io import BytesIO, StringIO

import openpyxl

HEADERS = ("日期", "类型", "班次开始", "班次结束", "效率（%）", "允许普通件", "允许急件", "备注")


def file_bytes(rows, fmt="csv", headers=HEADERS, number_formats=()):
    """``number_formats`` 是 (列名, 数字格式) 对，只用于 XLSX：给这一列的每个数据格设上这个数字格式。"""
    if fmt == "csv":
        target = StringIO(newline="")
        writer = csv.writer(target)
        writer.writerow(headers)
        writer.writerows(rows)
        return target.getvalue().encode("utf-8-sig")
    wb = openpyxl.Workbook()
    ws = wb.worksheets[0]
    ws.append(list(headers))
    for row in rows:
        ws.append(list(row))
    for label, number_format in number_formats:
        column = headers.index(label) + 1
        for (cell,) in ws.iter_rows(min_row=2, min_col=column, max_col=column):
            cell.number_format = number_format
    output = BytesIO()
    wb.save(output)
    wb.close()
    return output.getvalue()
