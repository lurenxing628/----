"""导入文件表头的唯一匹配器：去首尾空白后精确认列，末尾空表头的列按多余列处理，认不出的列整份拒收并给近似建议。"""

import pytest

from core.errors import ValidationError
from core.services.workbench.batch.file_codec import read_batch_file
from core.services.workbench.facts.file_codec import read_resource_file
from core.services.workbench.material.file_codec import read_material_file
from core.services.workbench.process.file_codec import decode_process_file
from core.services.workbench.resource.calendar_files.file_codec import read_calendar_file
from core.services.workbench.resource.relation_files.file_codec import read_relation_file
from tests.workbench.resource_file_support import file_bytes


def _error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def test_match_headers_names_the_column_suggests_close_names_and_never_guesses():
    from core.services.workbench.facts.file_headers import match_headers

    names = {"编号": "business_code", "名称": "label", "设备组编号": "group_code", "旧备注": None}
    required = {"business_code": "编号"}
    assert match_headers([" 编号\u3000", "名称 ", "旧备注", None, "", "  "], names, required, error=_error) == [
        "business_code", "label", None]
    cases = {
        ("编号", "设备组编码"): "表头第 2 列“设备组编码”认不出，没有导入。是否想填：“设备组编号”？请照模板里的列名填写。",
        ("编号", "名秤"): "表头第 2 列“名秤”认不出，没有导入。是否想填：“名称”？请照模板里的列名填写。",
        ("编号", "business_code"): "表头第 2 列“business_code”认不出，没有导入。请照模板里的列名填写。",
        ("编号", "", "名称"): "表头第 2 列是空的，没有导入。请照模板填上列名，或删掉这一列。",
        ("编号", 2026): "表头第 2 列“2026”认不出，没有导入。请照模板里的列名填写。",
        ("编号", "名称", " 编号"): "表头第 1 列“编号”和第 3 列“编号”是同一列，没有导入。请删掉其中一列。",
        ("名称", "旧备注", "旧备注"): "表头缺少“编号”列，没有导入。请照模板补上后重新上传。",
    }
    for values, message in cases.items():
        with pytest.raises(ValidationError) as caught:
            match_headers(list(values), names, required, error=_error)
        assert (caught.value.message, caught.value.field, caught.value.details["row"]) == (message, "headers", 1), values


@pytest.mark.parametrize("fmt", ("csv", "xlsx"))
def test_resource_headers_with_surrounding_spaces_and_blank_trailing_columns_are_recognized(fmt):
    rows, _notices = read_resource_file("machine", file_bytes(
        [("M1", "车床", "可用", "", ""), ("M2", "铣床", "可用", "", "多出来")], fmt, (" 编号", "名称 ", "\u3000状态", "", " ")), fmt)
    assert [(row["values"], [error["field"] for error in row["errors"]]) for row in rows] == [
        ({"business_code": "M1", "label": "车床", "status": "active"}, []),
        ({"business_code": "M2", "label": "铣床", "status": "active"}, ["columns"]),
    ]


@pytest.mark.parametrize("read, headers, suggestion", (
    (lambda content: read_resource_file("machine", content, "csv"), ("编号", "设备组编码"), "设备组编号"),
    (lambda content: read_material_file(content, "csv"), ("名称", "物料编码"), "物料编号"),
    (lambda content: read_relation_file("operator_machine", content, "csv"), ("工号", "设备编码"), "设备编号"),
    (lambda content: read_calendar_file("work_calendar", content, "csv"), ("日期", "备住"), "备注"),
    (lambda content: decode_process_file("hours", content, "csv"), ("图号", "工续"), "工序"),
), ids=("resource", "material", "relation", "calendar", "process"))
def test_every_csv_table_rejects_a_misspelled_header_with_a_suggestion(read, headers, suggestion):
    with pytest.raises(ValidationError) as caught:
        read(file_bytes([], "csv", headers))
    assert caught.value.field == "headers"
    message = caught.value.message
    assert message.startswith("表头第 2 列“" + headers[1] + "”认不出") and "“" + suggestion + "”" in message.split("是否想填：")[1]


def test_batch_headers_share_the_matcher():
    rows, _warnings = read_batch_file(file_bytes([("B1", "P1", 5, None, 7)], "xlsx", ("批次号 ", " 图号", "数量", None, None)))
    assert (rows[0]["values"], rows[0]["errors"]) == ({"批次号": "B1", "图号": "P1", "数量": 5}, ["数据行里有表头之外的多余列。"])
    with pytest.raises(ValidationError) as caught:
        read_batch_file(file_bytes([], "xlsx", ("批次号", "图好")))
    assert "是否想填：“图号”" in caught.value.message


def test_process_alias_headers_naming_one_field_twice_are_one_duplicate_column():
    with pytest.raises(ValidationError) as caught:
        decode_process_file("route", file_bytes([], "csv", ("图号", "名称", "business_code")), "csv")
    assert caught.value.message == "表头第 1 列“图号”和第 3 列“business_code”是同一列，没有导入。请删掉其中一列。"
