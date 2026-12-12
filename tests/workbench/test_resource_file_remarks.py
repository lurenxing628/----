"""设备、人员、供应商三表的“备注”可以用文件导入：填了就写、填 \\N 清空、留空保持原值；
v52 导出的“备注（只读）”旧列认得但不导入，和“备注”同在时只认“备注”。"""

import pytest

from core.models.workbench_resource_file import table_descriptor
from core.models.workbench_table_descriptor import cell_notes
from core.services.workbench.facts.file_codec import read_resource_file
from core.services.workbench.facts.file_writer import write_resource_file
from core.services.workbench.resource.files import WorkbenchResourceFileService
from tests.workbench.resource_entity_support import resource_database  # noqa: F401
from tests.workbench.resource_file_support import confirm, decode, exported, file_bytes, raw

#: 种子里三表各有一条带备注的记录。
_SEEDED = {"machine": ("M1", "machine-note"), "operator": ("O1", "operator-note"), "supplier": ("S1", "supplier-note")}


def _preview(conn, kind, headers, row):
    preview = WorkbenchResourceFileService(conn, kind).preview_import(
        file_bytes([row], "csv", headers), file_format="csv", mode="upsert", category=None)
    [result] = preview.as_dict()["rows"]
    return preview, result


@pytest.mark.parametrize("kind", sorted(_SEEDED))
def test_remark_imports_clears_with_null_marker_and_blank_keeps_it(resource_conn, kind):
    conn = resource_conn
    code, note = _SEEDED[kind]
    _preview_ref, blank = _preview(conn, kind, ("编号", "备注"), (code, ""))
    assert (blank["result"], blank["errors"], blank["changes"]) == ("unchanged", [], {})

    preview, written = _preview(conn, kind, ("编号", "备注"), (code, "新备注"))
    assert (written["result"], written["errors"]) == ("update", [])
    assert written["changes"] == {"remark": {"before": note, "after": "新备注"}}
    confirm(conn, kind, preview)
    assert raw(conn, kind, code)["remark"] == "新备注"

    preview, cleared = _preview(conn, kind, ("编号", "备注"), (code, r"\N"))
    assert cleared["changes"] == {"remark": {"before": "新备注", "after": None}}
    confirm(conn, kind, preview)
    assert raw(conn, kind, code)["remark"] is None


@pytest.mark.parametrize("kind", sorted(_SEEDED))
def test_v52_read_only_remark_column_is_recognized_but_never_written(resource_conn, kind):
    conn = resource_conn
    code, note = _SEEDED[kind]
    _preview_ref, legacy = _preview(conn, kind, ("编号", "备注（只读）"), (code, "未填写"))
    assert (legacy["result"], legacy["errors"], legacy["changes"], legacy["reference_fields"]) == ("unchanged", [], {}, [])
    assert raw(conn, kind, code)["remark"] == note
    [both] = read_resource_file(kind, file_bytes([(code, "未填写", "新备注")], "csv", ("编号", "备注（只读）", "备注")), "csv")[0]
    assert (both["values"], both["errors"]) == ({"business_code": code, "remark": "新备注"}, [])


@pytest.mark.parametrize("fmt", ("csv", "xlsx"))
@pytest.mark.parametrize("kind", sorted(_SEEDED))
def test_templates_and_exports_write_remark_as_a_writable_column(resource_conn, kind, fmt):
    descriptor = table_descriptor(kind)
    remark = next(column for column in descriptor["columns"] if column["key"] == "remark")
    assert (remark["label"], remark["readonly"], remark["nullable"]) == ("备注", False, True)
    assert len(cell_notes(descriptor)) == len(descriptor["columns"])
    assert all(len(sample) == len([column for column in descriptor["columns"] if not column["readonly"]])
               for sample in descriptor["sample_rows"])
    headers, _rows = decode(write_resource_file(kind, [], fmt, template=True), fmt)
    assert "备注" in headers and "备注（只读）" not in headers
    conn = resource_conn
    code, note = _SEEDED[kind]
    conn.execute({"machine": "UPDATE Machines SET remark=NULL WHERE machine_id='M1'",
                  "operator": "UPDATE Operators SET remark=NULL WHERE operator_id='O1'",
                  "supplier": "UPDATE Suppliers SET remark=NULL WHERE supplier_id='S1'"}[kind])
    conn.commit()
    headers, rows = decode(exported(conn, kind, fmt), fmt)
    # 可写列的空值和别的可清空列同一写法 \N：原样导回就是“清空一个本来就空的备注”，不算改动；旧的“未填写”不再写出。
    assert {row[0]: row[headers.index("备注")] for row in rows}[code] == r"\N"
