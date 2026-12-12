"""编号格在表头认出之后、按编号查库之前一次转成文字：整数格（含 Excel 存成 1001.0 的整数）写成整数文字，
文字原样不去空格；小数、超过 15 位有效数字的浮点、是否、日期时间都是格错误，各表共用同一句提示。"""

from datetime import datetime
from io import BytesIO

import openpyxl
import pytest

from core.services.workbench.batch.file_codec import read_batch_file
from core.services.workbench.facts.file_codec import read_resource_file
from core.services.workbench.material.file_codec import read_material_file
from core.services.workbench.material.files import WorkbenchMaterialFileService
from core.services.workbench.process.file_codec import decode_process_file
from core.services.workbench.resource.calendar_files.file_codec import read_calendar_file
from core.services.workbench.resource.files import WorkbenchResourceFileService
from core.services.workbench.resource.relation_files.file_codec import read_relation_file
from tests.workbench.batch_support import BASE, batch_database, list_data
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import resource_database  # noqa: F401

_batch_fixture = batch_database


def _xlsx(headers, *rows):
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def _resource(content):
    return read_resource_file("machine", content, "xlsx")[0]


#: 每张表：表头、在编号列放进 ``code`` 的一行、读法、读出的编号列（字段键或批次的中文列名）。
_TABLES = {
    "resource": (("编号", "名称", "状态"), lambda code: (code, "车床", "可用"), _resource, "business_code"),
    "material": (("物料编号", "名称"), lambda code: (code, "钢材"),
                 lambda content: read_material_file(content, "xlsx")[0], "business_code"),
    "relation": (("工号", "设备编号"), lambda code: ("O1", code),
                 lambda content: read_relation_file("operator_machine", content, "xlsx")[0], "machine_code"),
    "operator_calendar": (("工号", "日期"), lambda code: (code, "2026-10-01"),
                          lambda content: read_calendar_file("operator_calendar", content, "xlsx")[0], "operator_code"),
    "process_route": (("图号", "名称"), lambda code: (code, "法兰"),
                      lambda content: decode_process_file("route", content, "xlsx")[0], "business_code"),
    "process_hours": (("图号", "工序"), lambda code: (code, 10),
                      lambda content: decode_process_file("hours", content, "xlsx")[0], "business_code"),
    "batch": (("批次号", "图号", "数量"), lambda code: ("B1", code, 5),
              lambda content: read_batch_file(content)[0], "图号"),
    "batch_plan": (("批次号", "计划号", "图号", "数量"), lambda code: ("B1", code, "P1", 5),
                   lambda content: read_batch_file(content)[0], "计划号"),
}


def test_code_cell_text_turns_integer_cells_into_text_and_rejects_everything_else():
    from core.services.common.excel_cell_values import ExcelCellDecodeError, code_cell_text

    assert [code_cell_text(value) for value in (1001, 1001.0, -7, 999999999999999.0, " M1 ", "", "0012")] == [
        "1001", "1001", "-7", "999999999999999", " M1 ", "", "0012"]
    for value in (12.5, 1e15, 1e16, float("nan"), True, False, datetime(2026, 1, 1)):
        with pytest.raises(ExcelCellDecodeError):
            code_cell_text(value)


@pytest.mark.parametrize("table", sorted(_TABLES))
def test_every_table_reads_integer_code_cells_as_text_and_keeps_text_as_is(table):
    headers, row, read, field = _TABLES[table]
    rows = read(_xlsx(headers, row(1001), row(1002.0), row(" M1 ")))
    assert [(item["values"][field], item["errors"]) for item in rows] == [("1001", []), ("1002", []), (" M1 ", [])]


@pytest.mark.parametrize("value", (12.5, 1e16, True, datetime(2026, 1, 1)), ids=("decimal", "too-long", "bool", "date"))
@pytest.mark.parametrize("table", sorted(_TABLES))
def test_every_table_rejects_non_integer_code_cells_with_one_message(table, value):
    headers, row, read, field = _TABLES[table]
    [item] = read(_xlsx(headers, row(value)))
    messages = item["errors"] if table in ("batch", "batch_plan") else [error["message"] for error in item["errors"]
                                                        if error["field"] == field]
    assert len(messages) == 1 and "编号请填文字或整数" in messages[0], item["errors"]


def test_resource_relation_code_columns_are_text_too():
    """资源表里引用别的资料的编号列（设备组、可做工种）同样先转成文字。"""
    [row] = _resource(_xlsx(("编号", "名称", "状态", "设备组编号", "可做工种编号"), ("M9", "车床", "可用", 2001, 3001.0)))
    assert (row["values"]["group_code"], row["values"]["op_type_codes"], row["errors"]) == ("2001", ["3001"], [])


def test_numeric_code_cells_find_the_saved_records(resource_conn):
    """数字编号转成文字后能按编号找到库里已有的 "1001"，按更新处理，不当成新增、也不拒收。"""
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "1001", "name": "旧车床"})
    insert_row(conn, "Materials", {"material_id": "1001", "name": "旧钢材"})
    conn.commit()
    machine = WorkbenchResourceFileService(conn, "machine").preview_import(
        _xlsx(("编号", "名称"), (1001, "新车床")), file_format="xlsx", mode="upsert", category=None).as_dict()
    [row] = machine["rows"]
    assert (row["business_code"], row["result"], row["errors"]) == ("1001", "update", [])
    assert row["changes"] == {"label": {"before": "旧车床", "after": "新车床"}}
    material = WorkbenchMaterialFileService(conn).preview_import(
        _xlsx(("物料编号", "名称"), (1001.0, "新钢材")), file_format="xlsx", mode="upsert").as_dict()
    [row] = material["rows"]
    assert (row["business_code"], row["result"], row["errors"]) == ("1001", "update", [])


def test_batch_numeric_and_text_codes_in_one_file_preview_together(batch_client):
    """批次号整数格和文字格混在一个文件里，预取与逐行判断都按文字走，两行都能新增。"""
    content = _xlsx(("批次号", "图号", "数量"), (1001, "P1", 5), ("B-TEXT", "P1", 3))
    ticket = list_data(batch_client)["meta"]["snapshot_ref"]
    response = batch_client.post(BASE + "/import-preview", data={
        "mode": "append", "scope": "{}", "snapshot_ref": ticket, "file": (BytesIO(content), "batches.xlsx")},
        content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert [(row["business_code"], row["action"], row["errors"]) for row in data["rows"]] == [
        ("1001", "create", []), ("B-TEXT", "create", [])]
    assert data["can_confirm"] is True
