"""计划号建批：手填的正式批号优先，留空按“计划号-图号”生成；同一计划号同一图号只许一个主批，表单、文件导入与清除重导
共用同一张登记表；导入全部按列名和解析后的批号工作；复制按新规则编号，复制出的新批不带计划号。"""

from io import BytesIO

import openpyxl
import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.part import Part
from core.services.workbench.batch.file_codec import read_batch_file, write_batch_file
from data.repositories.part_repo import PartRepository
from tests.workbench.batch_split_support import copy_template_operations, split
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    delete_batch,
    detail,
    list_data,
    post,
    ref_for,
    withdraw_batch,
)

_batch_fixture = batch_database
_FIELDS = {"quantity": 5, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes",
           "ready_date": None, "remark": None}
_PLAN_PART_TAKEN = "计划号“{plan}”下的图号“{part}”已经有主批“{code}”，同一计划号下，同一图号只能建一个主批。再投一批请用新的计划号。"


def _create(client, key, **codes):
    return post(client, "create", {"part_ref": codes.pop("part_ref", None) or ref_for(client, "part", "P1"),
                                   "fields": _FIELDS, **codes}, key=key)


def _created(client, key, **codes):
    response = _create(client, key, **codes)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def _stored(conn, code):
    row = conn.execute("SELECT plan_code, part_no FROM Batches WHERE batch_id=?", (code,)).fetchone()
    return None if row is None else tuple(row)


def _row(code, plan, part, quantity=5, remark=""):
    """一行新版九列（批次号、计划号、图号在前）加两列只读参考。"""
    return [code, plan, part, quantity, "2026-10-20", "普通", "齐套", "", remark, "未开工", "齐套"]


def _import(client, mode, content):
    response = client.post(BASE + "/import-preview", data={
        "mode": mode, "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(content), "batches.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def _confirm_import(client, data, key):
    response = client.post(BASE + "/import-confirm", json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _p2(conn):
    with TransactionManager(conn).transaction():
        return PartRepository(conn).create(Part(part_no="P2", part_name="part-two"))


def test_create_takes_the_typed_code_or_generates_it_from_the_plan_code_and_part(batch_client):
    """只填批号、只填计划号、两者都填、都不填与计划号带首尾空格；生成的批号不过人工录入的 200 字上限；改批次不能带计划号。"""
    client, conn = batch_client, batch_client.batch_conn
    assert _created(client, "plan-entry-typed-0001", business_code="B-TYPED")["business_code"] == "B-TYPED"
    assert _stored(conn, "B-TYPED") == (None, "P1")
    generated = _created(client, "plan-entry-plan-00001", plan_code="JH01")
    assert generated["business_code"] == "JH01-P1" and _stored(conn, "JH01-P1") == ("JH01", "P1")
    assert detail(client, generated["entity_ref"])["data"]["plan_code"] == "JH01"
    assert _created(client, "plan-entry-both-00001", business_code="B-BOTH", plan_code="JH02")["business_code"] == "B-BOTH"
    assert _stored(conn, "B-BOTH") == ("JH02", "P1")
    long_plan = "J" * 200
    assert _created(client, "plan-entry-long-00001", plan_code=long_plan)["business_code"] == long_plan + "-P1"

    neither = assert_error(_create(client, "plan-entry-none-00001"), "invalid_input", 422)["error"]
    assert neither["fields"] == [{"path": "business_code",
                                  "message": "请填写批次号，或填写计划号由系统按“计划号-图号”生成批次号。"}]
    explicit_nulls = _create(client, "plan-entry-nulls-0001", business_code=None, plan_code=None)
    assert assert_error(explicit_nulls, "invalid_input", 422)["error"]["fields"][0]["path"] == "business_code"
    for index, padded in enumerate((" JH03", "JH03　", "\x85JH03")):
        error = assert_error(_create(client, "plan-entry-pad-" + str(index).zfill(6), plan_code=padded), "invalid_input", 422)
        assert error["error"]["fields"] == [{"path": "plan_code", "message": "计划号不能有首尾空格，请重新输入。"}]
    overlong = _create(client, "plan-entry-over-00001", plan_code="J" * 201)
    assert assert_error(overlong, "invalid_input", 422)["error"]["fields"][0]["path"] == "plan_code"

    update = post(client, "update", {"fields": {"remark": "x"}, "plan_code": "JH09"}, key="plan-entry-update-0001",
                  ref=generated["entity_ref"])
    assert_error(update, "invalid_input", 400)
    assert _stored(conn, "JH01-P1") == ("JH01", "P1")


def test_one_plan_code_and_part_hold_a_single_main_batch(batch_client):
    """同计划同图号第二次建批（含留空同号与手填撞号/撞分卡号）优先报主批冲突并点名主批；
    同计划不同图号、同图号不同计划都放行；仅批号冲突不污染 plan_parts。"""
    client, conn = batch_client, batch_client.batch_conn
    p2_ref = _p2(conn)
    main = _created(client, "plan-unique-first-001", plan_code="JH01")
    with TransactionManager(conn).transaction():
        copy_template_operations(conn, main["business_code"], "P1")
    _plan, card = split(client, main["entity_ref"], "plan-unique-split-001", quantity=2)
    assert card["business_code"] == "JH01-P1-1"

    # 留空批号生成同号、手填同号、手填分卡号、手填新号：同计划同图号一律优先报已有主批 JH01-P1。
    for idx, codes in enumerate((
        {"plan_code": "JH01"},
        {"business_code": "JH01-P1", "plan_code": "JH01"},
        {"business_code": "JH01-P1-1", "plan_code": "JH01"},
        {"business_code": "B-OTHER", "plan_code": "JH01"},
    )):
        again = _create(client, f"plan-unique-again-00{idx}", **codes)
        message = assert_error(again, "constraint_conflict", 409)["error"]["message"]
        assert message == _PLAN_PART_TAKEN.format(plan="JH01", part="P1", code="JH01-P1")
    assert _stored(conn, "B-OTHER") is None
    assert _created(client, "plan-unique-part2-001", plan_code="JH01", part_ref=p2_ref)["business_code"] == "JH01-P2"
    assert _created(client, "plan-unique-plan2-001", plan_code="JH02")["business_code"] == "JH02-P1"
    # 不同计划号但撞已有批号（或分卡号）仍报批号已存在，且不会污染 (JH03, P1)。
    clash = _create(client, "plan-unique-clash-001", business_code="JH01-P2", plan_code="JH03")
    assert "批次号“JH01-P2”已存在" in assert_error(clash, "constraint_conflict", 409)["error"]["message"]
    card_clash = _create(client, "plan-unique-clash-002", business_code="JH01-P1-1", plan_code="JH03")
    assert "批次号“JH01-P1-1”已存在" in assert_error(card_clash, "constraint_conflict", 409)["error"]["message"]
    assert _created(client, "plan-unique-after-001", plan_code="JH03")["business_code"] == "JH03-P1"


def test_old_eight_column_file_still_imports(batch_client):
    """没有“计划号”列的旧文件照常导入，新批次不带计划号。"""
    client, conn = batch_client, batch_client.batch_conn
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(["批次号", "图号", "数量", "交期", "优先级", "维护齐套标记", "齐套日期", "备注"])
    sheet.append(["OLD-001", "P1", 4, "2026-10-20", "普通", "齐套", None, "旧模板"])
    buffer = BytesIO()
    book.save(buffer)
    data = _import(client, "overwrite", buffer.getvalue())
    assert data["can_confirm"] is True and [row["action"] for row in data["rows"]] == ["create"]
    _confirm_import(client, data, "plan-import-old-00001")
    assert _stored(conn, "OLD-001") == (None, "P1")


@pytest.mark.parametrize("mode", ["overwrite", "append", "replace"])
def test_blank_code_with_plan_code_and_part_creates_the_plan_part_batch_in_every_mode(batch_client, mode):
    client, conn = batch_client, batch_client.batch_conn
    if mode == "replace":
        withdraw_batch(conn, "B1")
    data = _import(client, mode, write_batch_file([_row(None, "JH-IMP", "P1")]))
    assert data["can_confirm"] is True, data
    [row] = data["rows"]
    assert (row["action"], row["business_code"], row["plan_code"]) == ("create", "JH-IMP-P1", "JH-IMP")
    assert row["input"]["business_code"] == "JH-IMP-P1" and row["input"]["plan_code"] == "JH-IMP"
    _confirm_import(client, data, "plan-import-mode-" + mode.ljust(9, "0"))
    assert _stored(conn, "JH-IMP-P1") == ("JH-IMP", "P1")


def test_import_rejects_a_second_batch_for_one_plan_code_and_part_at_preview(batch_client, monkeypatch):
    """文件里两行同计划同图号（无论批号相同还是不同）预检都优先报主批冲突，且重复批号行不二次解析数量；
    仅批号重复不污染 plan_parts；覆盖/追加命中已有分卡仍走更新/跳过。"""
    from core.services.common import excel_validators

    client, conn = batch_client, batch_client.batch_conn
    held = _created(client, "plan-import-held-0001", plan_code="JH-DB")
    with TransactionManager(conn).transaction():
        copy_template_operations(conn, held["business_code"], "P1")
    _plan, card = split(client, held["entity_ref"], "plan-import-split-001", quantity=2)
    assert card["business_code"] == "JH-DB-P1-1"

    parsed_qty_calls = []
    orig_parse = excel_validators.parse_required_int

    def counted_parse(*args, **kwargs):
        parsed_qty_calls.append(args[0])
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(excel_validators, "parse_required_int", counted_parse)

    data = _import(client, "overwrite", write_batch_file([
        _row("B-HAND", "JH-DUP", "P1", quantity="11"),
        _row(None, "JH-DUP", "P1", quantity="12"),
        _row("B-HAND", "JH-DUP", "P1", quantity="13"),
        _row("B-HAND", "JH-FREE", "P1", quantity="14"),
        _row("B-OK-FREE", "JH-FREE", "P1", quantity="15"),
        _row("B-NEW", "JH-DB", "P1", quantity="16"),
        _row("JH-DB-P1-1", "JH-DB", "P1", quantity=2, remark="update-card"),
    ]))
    assert data["can_confirm"] is False and data["write_context"] is None
    assert [(row["action"], row["errors"]) for row in data["rows"]] == [
        ("create", []),
        ("rejected", [_PLAN_PART_TAKEN.format(plan="JH-DUP", part="P1", code="B-HAND")]),
        ("rejected", [_PLAN_PART_TAKEN.format(plan="JH-DUP", part="P1", code="B-HAND")]),
        ("rejected", ["文件内有重复批次号。"]),
        ("create", []),
        ("rejected", [_PLAN_PART_TAKEN.format(plan="JH-DB", part="P1", code="JH-DB-P1")]),
        ("update", []),
    ]
    # 两个重复批号 B-HAND 的后续行（quantity="13"/"14"）未进入单元格校验，绝不二次解析数量。
    assert "13" not in parsed_qty_calls and "14" not in parsed_qty_calls

    # 追加模式命中已有分卡照常跳过；真正新增同计划同图号仍点名主批。
    appended = _import(client, "append", write_batch_file([
        _row("JH-DB-P1-1", "JH-DB", "P1"),
        _row("B-NEW-APP", "JH-DB", "P1"),
    ]))
    assert [(row["action"], row["errors"]) for row in appended["rows"]] == [
        ("skipped", []),
        ("rejected", [_PLAN_PART_TAKEN.format(plan="JH-DB", part="P1", code="JH-DB-P1")]),
    ]


def test_overwrite_import_never_changes_a_plan_code(batch_client):
    """覆盖导入：计划号格留空或与库里相同视为没动；填了别的值（含库里没有计划号）报行错。"""
    client, conn = batch_client, batch_client.batch_conn
    _created(client, "plan-import-owner-001", plan_code="JH-OW")
    data = _import(client, "overwrite", write_batch_file([
        _row(None, "JH-OW", "P1", remark="generated code"), _row("FREE-001", None, "P1", remark="blank plan"),
        _row("B1", "JH-NEW", "P1"), _row("JH-OW-P2", "JH-OW", "P1")]))
    assert [(row["action"], row["errors"]) for row in data["rows"][:2]] == [("update", []), ("update", [])]
    assert data["rows"][2]["errors"] == ["批次“B1”建好后不能修改计划号；录错请删除后重新建立。"]
    assert data["rows"][3]["errors"] == [_PLAN_PART_TAKEN.format(plan="JH-OW", part="P1", code="JH-OW-P1")]
    changed = _import(client, "overwrite", write_batch_file([_row("JH-OW-P1", "JH-OTHER", "P1")]))
    assert changed["rows"][0]["errors"] == ["批次“JH-OW-P1”建好后不能修改计划号；录错请删除后重新建立。"]
    assert _stored(conn, "JH-OW-P1") == ("JH-OW", "P1")


def test_replace_import_frees_the_plan_codes_of_the_batches_it_deletes(batch_client):
    """清除重导先删全部旧批次：按原计划号重导同一个图号成功，得到新的永久身份。"""
    client, conn = batch_client, batch_client.batch_conn
    old_ref = _created(client, "plan-import-reimp-001", plan_code="JH-RE")["entity_ref"]
    withdraw_batch(conn, "B1")
    data = _import(client, "replace", write_batch_file([_row(None, "JH-RE", "P1"), _row("FREE-001", None, "P1")]))
    assert data["can_confirm"] is True, data
    _confirm_import(client, data, "plan-import-reimp-c01")
    assert _stored(conn, "JH-RE-P1") == ("JH-RE", "P1") and ref_for(client, key="JH-RE-P1") != old_ref
    assert conn.execute("SELECT COUNT(*) FROM Batches").fetchone()[0] == 2


def test_export_carries_the_plan_code_and_reimports_unchanged(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    _created(client, "plan-export-batch-001", plan_code="JH-EX")
    scope = {"snapshot_ref": list_data(client)["meta"]["snapshot_ref"]}
    exported = client.post(BASE + "/export-preview", json={"selection": "filtered", "scope": scope})
    assert exported.status_code == 200, exported.get_json()
    content = client.get(BASE + "/export", query_string={"export_ref": exported.get_json()["data"]["export_ref"]}).get_data()
    rows, _warnings = read_batch_file(content)
    plans = {row["values"]["批次号"]: row["values"].get("计划号") for row in rows}
    assert plans == {"B1": None, "FREE-001": None, "JH-EX-P1": "JH-EX"}
    data = _import(client, "overwrite", content)
    assert data["can_confirm"] is True and {row["action"] for row in data["rows"]} == {"unchanged"}, data
    assert _stored(conn, "JH-EX-P1") == ("JH-EX", "P1")


def _copy(client, ref, key):
    preview = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
                                                       "input": {"action": "copy", "refs": [ref], "patch": {}}})
    assert preview.status_code == 200, preview.get_json()
    data = preview.get_json()["data"]
    confirmed = client.post(BASE + "/bulk-confirm", json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))
    assert confirmed.status_code == 200, confirmed.get_json()
    [item] = confirmed.get_json()["data"]["items"]
    return data["rows"][0]["after"]["business_code"], item["business_code"]


def test_copy_numbers_plain_batches_by_suffix_and_planned_or_split_batches_with_copy_serials(batch_client):
    """普通主批尾号加一；带计划号的批次与参与过拆批的母批、分卡复制成“原批号-copy-N”，复制出的新批不带计划号。"""
    client, conn = batch_client, batch_client.batch_conn
    assert _copy(client, ref_for(client), "plan-copy-plain-00001") == ("FREE-002", "FREE-002")
    planned = _created(client, "plan-copy-planned-001", plan_code="JH-CP")["entity_ref"]
    assert _copy(client, planned, "plan-copy-planned-c01") == ("JH-CP-P1-copy-1", "JH-CP-P1-copy-1")
    assert _copy(client, planned, "plan-copy-planned-c02")[1] == "JH-CP-P1-copy-2"
    assert _stored(conn, "JH-CP-P1-copy-1") == (None, "P1")

    source = _created(client, "plan-copy-split-src01", business_code="SPL-001")["entity_ref"]
    with TransactionManager(conn).transaction():
        copy_template_operations(conn, "SPL-001", "P1")
    _plan, card = split(client, source, "plan-copy-split-card01", quantity=2)
    assert card["child_ref"] == ref_for(client, key="SPL-001-1")
    assert len(detail(client, card["child_ref"])["data"]["operations"]) == len(detail(client, source)["data"]["operations"])
    assert _copy(client, source, "plan-copy-split-src-c")[1] == "SPL-001-copy-1"
    assert _copy(client, ref_for(client, key="SPL-001-1"), "plan-copy-split-card-c")[1] == "SPL-001-1-copy-1"


_BLANK_CODE = "批次号只填了空格。要按“计划号-图号”生成批次号就留空，否则请填写正式批号。"
_BLANK_PLAN = "计划号只填了空格。不带计划号就留空，否则请填写计划号。"


def test_form_rejects_blank_codes_by_name_instead_of_treating_them_as_not_filled(batch_client):
    """表单只把 null 当没填：批次号或计划号只填了空格都点名拒绝，不按计划号生成批号，也不建成没有计划号的批次。"""
    client, conn = batch_client, batch_client.batch_conn
    cases = (({"business_code": " ", "plan_code": "JH-SP"}, "business_code", _BLANK_CODE),
             ({"business_code": "B-SP", "plan_code": "　"}, "plan_code", _BLANK_PLAN),
             ({"plan_code": "\x85"}, "plan_code", _BLANK_PLAN))
    for index, (codes, path, message) in enumerate(cases):
        error = assert_error(_create(client, "plan-blank-form-" + str(index).zfill(5), **codes), "invalid_input", 422)
        assert error["error"]["fields"] == [{"path": path, "message": message}]
    assert _stored(conn, "JH-SP-P1") is None and _stored(conn, "B-SP") is None


@pytest.mark.parametrize("mode", ["overwrite", "append", "replace"])
def test_import_new_rows_admit_codes_by_the_same_rule_as_the_form(batch_client, mode):
    """新增行与表单走同一条编号准入：只填了空格的批次号、计划号点名拒绝；按“计划号-图号”生成只用过了准入的计划号；
    图号只填了空格就说是图号的问题。"""
    data = _import(batch_client, mode, write_batch_file([
        _row(" ", "JH-SP", "P1"), _row(None, " ", "P1"), _row("B-SP", "　", "P1"),
        _row(None, " JH-PAD", "P1"), _row("B-PART", None, " "), _row(None, "JH-PART", " ")]))
    assert [(row["business_code"], row["errors"]) for row in data["rows"]] == [
        (" ", [_BLANK_CODE]), (None, [_BLANK_PLAN]), ("B-SP", [_BLANK_PLAN]),
        (None, ["计划号不能有首尾空格，请修正后重新导入。"]),
        ("B-PART", ["图号只填了空格。新增批次必须填写图号。"]),
        (None, ["图号只填了空格。批次号留空时按“计划号-图号”生成，请填写图号。"])]


@pytest.mark.parametrize("mode", ["overwrite", "append"])
def test_import_existing_rows_name_blank_part_or_plan_cells_instead_of_calling_them_new(batch_client, mode):
    """命中已有批次的行：图号、计划号格真空是沿用；只填了空格不当成新增批次报错，直接说留空才是沿用。"""
    data = _import(batch_client, mode, write_batch_file([_row("FREE-001", None, " "), _row("B1", " ", "P1")]))
    assert [row["errors"] for row in data["rows"]] == [
        ["图号只填了空格。维护已有批次时图号留空就沿用原图号。"],
        ["计划号只填了空格。维护已有批次时计划号留空就沿用原计划号。"]]


def test_replace_import_preview_carries_the_bulk_delete_material_notice(batch_client):
    """清除重导删掉的批次里有物料需求时，预检带与批量删除同一条清料提醒（逐批需求数照旧在删除项里）；没有就不带；
    确认回执只给这次写入产生的提示，不重复预检提醒。"""
    client, conn = batch_client, batch_client.batch_conn
    withdraw_batch(conn, "B1")
    bulk = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
                                                    "input": {"action": "delete", "refs": [ref_for(client, key="B1")]}})
    [notice] = bulk.get_json()["data"]["warnings"]
    delete_batch(conn, "B1")
    plain = _import(client, "replace", write_batch_file([_row("FREE-001", None, "P1")]))
    assert plain["deleted"][0]["before"]["material_requirement_count"] == 0
    assert notice not in plain["warnings"]

    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    saved = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "required_quantity": 5,
        "available_quantity": 2, "operation_ref": None}]}, key="plan-replace-mat-0001")
    assert saved.status_code == 200, saved.get_json()
    data = _import(client, "replace", write_batch_file([_row("FREE-001", None, "P1")]))
    assert data["deleted"][0]["before"]["material_requirement_count"] == 1
    assert notice in data["warnings"] and data["can_confirm"] is True
    confirmed = _confirm_import(client, data, "plan-replace-mat-c001")
    assert [warning["code"] for warning in confirmed["warnings"]] == ["operations_not_generated"]
    assert conn.execute("SELECT COUNT(*) FROM BatchMaterials").fetchone()[0] == 0
