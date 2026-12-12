"""Real Flask/SQLite entity commands; every database is the isolated app fixture."""

from __future__ import annotations

from io import BytesIO

import pytest

from core.models.workbench_material_query import MaterialPageRequest
from core.services.workbench.material.file_codec import write_material_file
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.material_file_support import codec_rows, file_bytes

BASE = "/api/workbench/v1/entities/material"


def _database(client):
    return open_test_connection(client.application.config["DATABASE_PATH"])


def _list(client, **query):
    response = client.get(BASE, query_string=query)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _create(client, *, code="M / %001", request_key="api-create-request-00001"):
    context = _list(client)["data"]["create_context"]
    body = {"request_key": request_key, "write_token": context["write_token"],
            "input": {"business_code": code, "label": "Original", "fields": {
                "spec": "round", "stock_qty": 12.5, "unit": "kg", "remark": "keep-me"}}}
    response = client.post(BASE + "/create", json=body)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json(), body


def _detail(client, ref):
    response = client.get(BASE + "/" + ref)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def _write(client, ref, action, context, payload, key):
    body = {"request_key": key, "write_token": context["write_token"], "input": payload}
    return client.post(BASE + "/" + ref + "/" + action, json=body)


def test_real_create_read_update_clear_delete_and_replay_keep_hidden_fields(app_client):
    saved, create_body = _create(app_client)
    assert saved["result"] == "committed" and saved["replayed"] is False
    assert set(saved["data"]) == {"entity_ref", "business_code"}
    ref = saved["data"]["entity_ref"]
    assert len(ref) == 48 and ref != "M / %001"
    detail = _detail(app_client, ref)
    assert detail["fields"] == {"spec": "round", "unit": "kg", "stock_qty": 12.5, "remark": "keep-me"}
    for fmt in ("csv", "xlsx"):
        response = app_client.post("/api/workbench/v1/imports/material/preview", data={
            "file": (BytesIO(file_bytes([("M / %001", "   ", "   ", "   ")], fmt,
                                       ("物料编号", "规格", "单位", "备注"))), "input." + fmt),
            "format": fmt, "mode": "upsert"}, content_type="multipart/form-data")
        assert response.status_code == 200, response.get_data(as_text=True)
        preview = response.get_json()["data"]
        assert not preview["can_confirm"]
        assert {error["field"] for error in preview["rows"][0]["errors"]} == {"spec", "unit", "remark"}
        assert _detail(app_client, ref)["fields"] == detail["fields"]
    response = app_client.post("/api/workbench/v1/imports/material/preview", data={
        "file": (BytesIO(file_bytes([("M / %001", "'", "'", "'")], "csv",
                                   ("物料编号", "规格", "单位", "备注"))), "input.csv"),
        "format": "csv", "mode": "upsert"}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    preview = response.get_json()["data"]
    assert preview["rows"][0]["errors"] == [] and preview["rows"][0]["result"] == "unchanged"
    assert preview["rows"][0]["changes"] == {} and _detail(app_client, ref)["fields"] == detail["fields"]
    with _database(app_client) as conn:
        # 历史资料允许存空字符串，原样导出的 CSV 回导也必须保持这份原值。
        conn.execute("UPDATE Materials SET unit='' WHERE material_id=?", ("M / %001",))
        original = dict(conn.execute("SELECT * FROM Materials").fetchone())
    for flag, numeric in ((True, 1), (False, 0)):
        with _database(app_client) as conn:
            conn.execute("UPDATE Materials SET stock_qty=? WHERE material_id=?", (numeric, "M / %001"))
        response = app_client.post("/api/workbench/v1/imports/material/preview", data={
            "file": (BytesIO(file_bytes([("M / %001", flag)], "xlsx", ("物料编号", "库存数量"))), "input.xlsx"),
            "format": "xlsx", "mode": "upsert"}, content_type="multipart/form-data")
        assert response.status_code == 200, response.get_data(as_text=True)
        bool_preview = response.get_json()["data"]
        assert bool_preview["can_confirm"] is False and bool_preview["rows"][0]["result"] == "rejected"
        assert [error["field"] for error in bool_preview["rows"][0]["errors"]] == ["stock_qty"]
    with _database(app_client) as conn:
        conn.execute("UPDATE Materials SET stock_qty=? WHERE material_id=?", (original["stock_qty"], "M / %001"))
    detail = _detail(app_client, ref)
    response = app_client.post("/api/workbench/v1/imports/material/preview", data={
        "file": (BytesIO(write_material_file(codec_rows([original]), "csv").content), "input.csv"),
        "format": "csv", "mode": "upsert"}, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_data(as_text=True)
    preview = response.get_json()["data"]
    assert preview["rows"][0]["errors"] == [] and preview["rows"][0]["result"] == "unchanged"
    assert preview["rows"][0]["changes"] == {} and _detail(app_client, ref)["fields"]["unit"] == ""
    changed = _write(app_client, ref, "update", detail["write_context"], {"label": "Changed", "fields": {"spec": None}}, "api-update-request-00001")
    assert changed.status_code == 200 and changed.get_json()["result"] == "committed"
    fresh = _detail(app_client, ref)
    assert fresh["label"] == "Changed" and fresh["fields"]["spec"] is None
    with _database(app_client) as conn:
        actual = dict(conn.execute("SELECT * FROM Materials").fetchone())
        assert actual == {**original, "name": "Changed", "spec": None}
    replay = app_client.post(BASE + "/create", json=create_body).get_json()
    assert replay == {**saved, "replayed": True}
    deleted = _write(app_client, ref, "delete", fresh["write_context"], {}, "api-delete-request-00001")
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed"
    assert app_client.get(BASE + "/" + ref).status_code == 404
    repeated = _write(app_client, ref, "delete", fresh["write_context"], {}, "api-delete-request-00001").get_json()
    assert repeated == {**deleted.get_json(), "replayed": True}
    with _database(app_client) as conn:
        assert conn.execute("SELECT COUNT(*) FROM Materials").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 3


def test_material_file_holds_one_batch_preparation_and_export_skips_write_snapshot(app_client, monkeypatch):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.material.bulk import WorkbenchMaterialBulkService
    from core.services.workbench.material.files import WorkbenchMaterialFileService
    from core.services.workbench.material.queries import WorkbenchMaterialQueryService
    from data.repositories.material_repo import MaterialRepository
    from data.repositories.workbench_material_file_repo import WorkbenchMaterialFileRepository
    from tests.workbench.material_file_support import confirm_delete, confirm_import

    calls, writes = [], []
    capture_codes = WorkbenchMaterialFileRepository.capture_by_codes
    capture_refs = WorkbenchMaterialFileRepository.capture_by_refs
    update = MaterialRepository.update

    def captured_codes(repo, codes):
        calls.append(("codes", tuple(sorted(codes))))
        return capture_codes(repo, codes)

    def captured_refs(repo, refs):
        calls.append(("refs", tuple(refs)))
        return capture_refs(repo, refs)

    def fail_second(repo, code, fields):
        writes.append(code)
        if len(writes) == 2:
            raise OSError("injected second material write failure")
        return update(repo, code, fields)

    with _database(app_client) as conn:
        conn.executemany("INSERT INTO Materials(material_id,name,stock_qty) VALUES (?, ?, ?)",
                         [("M1", "first", 1), ("M2", "second", 2)])
        conn.commit()
        content = file_bytes([("M1", 10), ("M2", 20)], "csv", ("物料编号", "库存数量"))
        service = WorkbenchMaterialFileService(conn)
        preview = service.preview_import(content, file_format="csv", mode="upsert")
        monkeypatch.setattr(WorkbenchMaterialFileRepository, "capture_by_codes", captured_codes)
        monkeypatch.setattr(WorkbenchMaterialFileRepository, "capture_by_refs", captured_refs)
        with monkeypatch.context() as patch:
            patch.setattr(MaterialRepository, "update", fail_second)
            with pytest.raises(WorkbenchCommandRejected) as not_saved:
                confirm_import(conn, preview, key="material-prepared-rollback")
        assert not_saved.value.code == "storage_failure"
        assert len(calls) == 1 and writes == ["M1", "M2"]
        assert [row[0] for row in conn.execute("SELECT stock_qty FROM Materials ORDER BY material_id")] == [1, 2]
        calls.clear()
        result = confirm_import(conn, preview, key="material-prepared-rollback")
        assert len(calls) == 1 and result["result"] == "committed"
        reader = WorkbenchMaterialQueryService(conn)
        with reader.read_snapshot() as scope:
            exported = service.export_rows(scope, request=MaterialPageRequest())
        assert [row["stock_qty"] for row in exported] == [10, 20]
        refs = [row[0] for row in conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='material' AND active=1 ORDER BY entity_key")]
        with reader.read_snapshot():
            delete = WorkbenchMaterialBulkService(conn).preview_delete(refs, scope=MaterialPageRequest())
        calls.clear()
        assert confirm_delete(conn, delete, key="material-prepared-delete")["data"]["deleted_count"] == 2
        assert len(calls) == 1 and conn.execute("SELECT COUNT(*) FROM Materials").fetchone()[0] == 0


@pytest.mark.parametrize("xml_backend", ("default", "et_xmlfile"))
def test_material_xlsx_export_import_preserves_cr_and_crlf(app_client, monkeypatch, xml_backend):
    import openpyxl

    from tests.workbench.material_actions_api_support import confirm, download, export_preview, upload

    if xml_backend == "et_xmlfile":
        from xml.etree import ElementTree

        import openpyxl.cell._writer as cell_writer
        import openpyxl.worksheet._writer as worksheet_writer
        from et_xmlfile import xmlfile

        # 离线包使用 et_xmlfile；宿主安装的 lxml 不能掩盖其字面 CR 归一化行为。
        monkeypatch.setattr(cell_writer, "Element", ElementTree.Element)
        monkeypatch.setattr(cell_writer, "SubElement", ElementTree.SubElement)
        monkeypatch.setattr(worksheet_writer, "write_cell", cell_writer.etree_write_cell)
        monkeypatch.setattr(worksheet_writer, "xmlfile", xmlfile)

    saved, _ = _create(app_client)
    ref = saved["data"]["entity_ref"]
    expected = {"spec": "规格一\r规格二", "unit": "kg", "stock_qty": 12.5,
                "remark": "第一行\r\n第二行"}
    response = _write(app_client, ref, "update", _detail(app_client, ref)["write_context"],
                      {"fields": expected}, "material-cr-source-update")
    assert response.status_code == 200, response.get_data(as_text=True)
    exported = download(app_client, export_preview(app_client, "all"), "xlsx")
    assert exported.status_code == 200, exported.get_data(as_text=True)
    wb = openpyxl.load_workbook(BytesIO(exported.data), read_only=True, data_only=False)
    try:
        values = next(wb.worksheets[0].iter_rows(min_row=2, max_row=2, values_only=True))
        assert values[2] == expected["spec"] and values[6] == expected["remark"]
    finally:
        wb.close()

    response = _write(app_client, ref, "update", _detail(app_client, ref)["write_context"],
                      {"fields": {"spec": "changed", "remark": None}}, "material-cr-before-import")
    assert response.status_code == 200, response.get_data(as_text=True)
    response = upload(app_client, exported.data, "xlsx")
    assert response.status_code == 200, response.get_data(as_text=True)
    preview = response.get_json()["data"]
    assert preview["can_confirm"] and preview["rows"][0]["errors"] == []
    assert {key: preview["rows"][0][key] for key in ("entity_ref", "notes", "reference_fields")} == {
        "entity_ref": ref, "notes": [], "reference_fields": ["created_at"]}
    response = confirm(app_client, preview, key="material-cr-import-confirm")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert _detail(app_client, ref)["fields"] == expected


def test_material_update_delete_and_bulk_delete_by_ref_reuse_the_read_snapshot(app_client):
    from core.services.workbench.material.bulk import WorkbenchMaterialBulkService
    from core.services.workbench.material.queries import WorkbenchMaterialQueryService
    from tests.workbench.material_file_support import confirm_delete

    with _database(app_client) as conn:
        conn.executemany(
            "INSERT INTO Materials(material_id,name,stock_qty) VALUES (?, ?, ?)",
            [("MAT1", "first", 7), ("MAT2", "bulk", 5), ("MAT3", "kept", 11)],
        )
        conn.commit()
        refs = dict(
            conn.execute(
                "SELECT entity_key, ref FROM WorkbenchEntityRefs WHERE kind='material' AND active=1"
            ).fetchall()
        )

    detail = _detail(app_client, refs["MAT1"])
    assert detail["business_code"] == "MAT1" and detail["label"] == "first"
    updated = _write(
        app_client,
        refs["MAT1"],
        "update",
        detail["write_context"],
        {"label": "first-updated", "fields": {"stock_qty": 8}},
        "material-ref-update-00001",
    )
    assert updated.status_code == 200 and updated.get_json()["result"] == "committed"
    fresh = _detail(app_client, refs["MAT1"])
    assert fresh["label"] == "first-updated" and fresh["fields"]["stock_qty"] == 8

    deleted = _write(
        app_client,
        refs["MAT1"],
        "delete",
        fresh["write_context"],
        {},
        "material-ref-delete-00001",
    )
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed"
    assert app_client.get(BASE + "/" + refs["MAT1"]).status_code == 404

    with _database(app_client) as conn:
        with pytest.raises(RuntimeError):
            WorkbenchMaterialBulkService(conn).preview_delete([refs["MAT2"]], scope=MaterialPageRequest())
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            # 与批量预检路由相同：预检复用调用方的读快照事务，不再嵌套保存点。
            with WorkbenchMaterialQueryService(conn).read_snapshot():
                preview = WorkbenchMaterialBulkService(conn).preview_delete([refs["MAT2"]], scope=MaterialPageRequest())
        finally:
            conn.set_trace_callback(None)
        assert any(sql.upper().startswith("BEGIN") for sql in statements)
        assert not any("SAVEPOINT" in sql.upper() for sql in statements)
        assert sum("WorkbenchEntityRefs" in sql for sql in statements) == 1, statements
        with app_client.application.app_context():
            from web.routes.workbench.material_actions_context import issue_preview

            issued = issue_preview(preview)
            assert issued["can_confirm"] is True and issued["rows"][0]["result"] == "delete"
            assert {key: issued["rows"][0][key] for key in ("entity_ref", "notes", "reference_fields")} == {
                "entity_ref": refs["MAT2"], "notes": [], "reference_fields": []}
        outcome = confirm_delete(conn, preview, key="material-ref-bulk-delete-00001")
        assert outcome["result"] == "committed" and outcome["data"]["deleted_count"] == 1
        remaining = dict(conn.execute("SELECT material_id, stock_qty FROM Materials").fetchall())
        assert remaining == {"MAT3": 11}
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-MAT3', 'Part MAT3')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date) VALUES ('B-MAT3', 'P-MAT3', 'Part MAT3', 1, '2026-12-01')")
        conn.execute("INSERT INTO BatchMaterials(batch_id, material_id, required_qty) VALUES ('B-MAT3', 'MAT3', 1.0)")
        conn.commit()
        from core.models.workbench_command import WorkbenchCommandRejected
        from core.services.workbench.material.service import WorkbenchMaterialService

        referenced_record = WorkbenchMaterialQueryService(conn).detail(refs["MAT3"])
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            WorkbenchMaterialService(conn).prepare_checked("delete", {}, referenced_record.state)
        assert exc_info.value.code == "constraint_conflict"
        assert str(exc_info.value) == "这条物料已经被批次的物料需求用到，不能删除。请先处理相关批次的物料需求，再删除物料。"
    referenced_ctx = _detail(app_client, refs["MAT3"])["write_context"]
    assert referenced_ctx["capabilities"] == {"material.update": True, "material.delete": False}
    assert referenced_ctx["blocked_reasons"] == [{
        "action": "material.delete",
        "code": "constraint_conflict",
        "message": "这条物料已经被批次的物料需求用到，不能删除。请先处理相关批次的物料需求，再删除物料。",
    }]


def test_resource_and_material_input_rejects_nul_character_before_diff_filtering(app_client):
    from core.errors import ValidationError
    from core.models.workbench_resource_input import resource_text
    from core.services.workbench.facts.file_codec import read_resource_file
    from core.services.workbench.material.file_codec import read_material_file

    with pytest.raises(ValidationError):
        resource_text("valid\x00nul", "remark", nullable=True)

    # Legal multiline remarks without NUL remain accepted.
    assert resource_text("line1\r\nline2\tvalue", "remark", nullable=True) == "line1\r\nline2\tvalue"

    with pytest.raises(ValidationError):
        read_resource_file("operator", file_bytes([("O1", "bad\x00name")], "csv", ("人员编号", "人员姓名")), "csv")

    with pytest.raises(ValidationError):
        read_material_file(file_bytes([("M1", "bad\x00mat")], "csv", ("物料编号", "物料名称")), "csv")

    saved, _ = _create(app_client, code="M-NUL-1", request_key="api-nul-create-00001")
    ref = saved["data"]["entity_ref"]
    detail = _detail(app_client, ref)
    rejected_update = _write(
        app_client,
        ref,
        "update",
        detail["write_context"],
        {"label": "bad\x00label", "fields": {"remark": "keep-me"}},
        "api-nul-update-00001",
    )
    assert rejected_update.status_code == 422


@pytest.mark.parametrize("extra", ({"format": "txt"}, {"mode": "replace"}))
def test_material_upload_admission_rejects_format_and_mode(app_client, extra):
    response = app_client.post("/api/workbench/v1/imports/material/preview", data={
        "file": (BytesIO(file_bytes([("MAT-ADM", "round")], "csv", ("物料编号", "规格"))), "input.csv"),
        "format": "csv", "mode": "upsert", **extra}, content_type="multipart/form-data")
    error = response.get_json()["error"]
    assert (response.status_code, error["code"], error["fields"]) == (400, "invalid_input", [])


_BAD_TOKEN_CONFIRM = {"request_key": "wording-check-00001", "write_token": "stale", "input": {"preview_ref": "r" * 32}}
_RESOURCE_INCOMPLETE = "提交的内容不完整或有多余项，数据没有改动。请刷新页面后重新填写。"
_RESOURCE_STALE_REF = "这次操作的编号已失效，数据没有改动。请关掉弹窗后重新打开。"


@pytest.mark.parametrize(("method", "path", "body", "message"), [
    ("POST", "/imports/material/confirm", {"input": {}}, "提交的内容不完整或有多余项，物料没有改动。请刷新页面后重新填写。"),
    ("POST", "/imports/material/confirm", _BAD_TOKEN_CONFIRM, "这次操作的编号已失效，物料没有改动。请关掉弹窗后重新打开。"),
    ("POST", "/imports/material/confirm", {**_BAD_TOKEN_CONFIRM, "write_token": "t" * 32, "input": {}},
     "只能确认刚才预检过的那一批，物料没有改动。请点「重新预检」。"),
    ("POST", "/imports/machine/confirm", _BAD_TOKEN_CONFIRM, _RESOURCE_STALE_REF),
    ("POST", "/relation-files/operator_machine/confirm", {"input": {}}, _RESOURCE_INCOMPLETE),
    ("POST", "/entities/machine/bulk-preview", {"action": "delete"}, _RESOURCE_INCOMPLETE),
    ("POST", "/entities/machine/M1/downtimes/create", {"input": {}}, _RESOURCE_INCOMPLETE),
    ("POST", "/calendar/defaults", {"input": {}}, _RESOURCE_INCOMPLETE),
    ("GET", "/exports/machine?format=csv&export_ref=stale", None, _RESOURCE_STALE_REF),
    ("GET", "/process-files/route/export?export_ref=stale", None, "这次操作的编号已失效，工艺资料没有改动。请关掉弹窗后重新打开。"),
])
def test_request_rejections_keep_their_own_domain_wording(app_client, method, path, body, message):
    response = app_client.open("/api/workbench/v1" + path, method=method, json=body)
    error = response.get_json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (400, "invalid_input", message)


def test_material_import_preserves_internal_spaced_code_without_touching_sibling_and_rejects_spaced_new_code(app_client):
    from core.errors import ValidationError
    from core.models.workbench_material import normalize_material_input
    from tests.workbench.material_actions_api_support import confirm, upload

    seed_resp = upload(
        app_client,
        file_bytes(
            [("M-PAD", "Trimmed Material", 10.0), ("M PAD", "Spaced Material", 20.0)],
            "csv",
            ("物料编号", "名称", "库存数量"),
        ),
        "csv",
    )
    assert seed_resp.status_code == 200, seed_resp.get_data(as_text=True)
    seed_confirmed = confirm(app_client, seed_resp.get_json()["data"], key="material-spaced-seed")
    assert seed_confirmed.status_code == 200, seed_confirmed.get_data(as_text=True)

    for padded in (" M-NEW ", "\u00a0M-NEW", "\u3000M-NEW\u3000", "\x85M-NEW"):
        with pytest.raises(ValidationError, match="首尾空格"):
            normalize_material_input("create", {"business_code": padded, "label": "M", "fields": {}})

    bad_resp = upload(
        app_client,
        file_bytes(
            [
                ("M PAD", "Spaced Material Updated", 25),
                (" M-NEW ", "New Spaced Material", 5),
                ("\u3000M-WIDE\u3000", "Wide Spaced Material", 5),
            ],
            "csv",
            ("物料编号", "名称", "库存数量"),
        ),
        "csv",
    )
    assert bad_resp.status_code == 200, bad_resp.get_data(as_text=True)
    bad_preview = bad_resp.get_json()["data"]
    assert bad_preview["can_confirm"] is False
    assert bad_preview["rows"][0]["business_code"] == "M PAD"
    assert bad_preview["rows"][0]["action"] == "update"
    assert bad_preview["rows"][0]["errors"] == []
    for idx, expected_code, row_no in ((1, " M-NEW ", 3), (2, "\u3000M-WIDE\u3000", 4)):
        assert bad_preview["rows"][idx]["business_code"] == expected_code
        assert bad_preview["rows"][idx]["errors"] == [
            {
                "row": row_no,
                "field": "business_code",
                "code": "invalid_input",
                "message": "物料编号不能有首尾空格，请重新输入。",
            }
        ]

    good_resp = upload(
        app_client,
        file_bytes([("M PAD", "Spaced Material Updated", 25)], "csv", ("物料编号", "名称", "库存数量")),
        "csv",
    )
    assert good_resp.status_code == 200, good_resp.get_data(as_text=True)
    good_preview = good_resp.get_json()["data"]
    assert good_preview["can_confirm"] is True
    confirmed = confirm(app_client, good_preview, key="material-spaced-sibling-update")
    assert confirmed.status_code == 200, confirmed.get_data(as_text=True)

    with _database(app_client) as conn:
        rows = {
            row["material_id"]: (row["name"], row["stock_qty"])
            for row in conn.execute(
                "SELECT material_id, name, stock_qty FROM Materials WHERE material_id IN ('M-PAD', 'M PAD')"
            ).fetchall()
        }
    assert rows == {
        "M-PAD": ("Trimmed Material", 10.0),
        "M PAD": ("Spaced Material Updated", 25.0),
    }


def test_cancelled_downtime_rejects_with_downtime_cancelled_before_stale_write(app_client):
    """已取消停机记录属于不可逆终态：锁内层 ② 返回 downtime_cancelled，优先于层 ③ 核票。"""
    with _database(app_client) as conn:
        conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('MDT-1', 'Downtime Machine', 'active')")
        conn.commit()
        machine_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='MDT-1' AND active=1"
        ).fetchone()[0]

    base = f"/api/workbench/v1/entities/machine/{machine_ref}/downtimes"
    initial = app_client.get(base).get_json()["data"]
    created = app_client.post(
        base + "/create",
        json={
            "request_key": "downtime-create-0001",
            "write_token": initial["write_context"]["write_token"],
            "input": {
                "start_time": "2026-10-10T08:00:00",
                "end_time": "2026-10-10T10:00:00",
                "reason_code": "maintenance",
                "reason_detail": "保养",
            },
        },
    )
    assert created.status_code == 200, created.get_json()
    downtime_ref = created.get_json()["data"]["downtime_ref"]

    # 取消前先持有一份当时合法的写票。
    before_cancel = app_client.get(base).get_json()["data"]
    stale_token = before_cancel["write_context"]["write_token"]
    cancelled = app_client.post(
        base + "/cancel",
        json={
            "request_key": "downtime-cancel-0001",
            "write_token": stale_token,
            "input": {"downtime_ref": downtime_ref},
        },
    )
    assert cancelled.status_code == 200, cancelled.get_json()

    # 取消后拿旧写票再次修改或取消：层 ② 终态优先于层 ③ 核票，精确返回 downtime_cancelled。
    retry_update = app_client.post(
        base + "/update",
        json={
            "request_key": "downtime-update-after-cancel-0001",
            "write_token": stale_token,
            "input": {
                "downtime_ref": downtime_ref,
                "start_time": "2026-10-10T09:00:00",
                "end_time": "2026-10-10T11:00:00",
                "reason_code": "breakdown",
                "reason_detail": "复改",
            },
        },
    )
    assert retry_update.status_code == 409 and retry_update.get_json()["error"]["code"] == "downtime_cancelled"

    retry_cancel = app_client.post(
        base + "/cancel",
        json={
            "request_key": "downtime-cancel-after-cancel-0001",
            "write_token": stale_token,
            "input": {"downtime_ref": downtime_ref},
        },
    )
    assert retry_cancel.status_code == 409 and retry_cancel.get_json()["error"]["code"] == "downtime_cancelled"


def test_referenced_material_blocks_unit_change_across_form_and_file_import(app_client):
    """C1 后端：被批次物料需求引用的物料在表单更新与 CSV/XLSX 导入双入口均禁止修改/清空计量单位，其余字段正常放行。"""
    from core.services.workbench.material.service import REFERENCED_UNIT_CHANGE_MESSAGE
    from tests.workbench.material_actions_api_support import confirm, upload

    saved, _ = _create(app_client, code="MAT-UNIT-1", request_key="mat-unit-create-00001")
    ref = saved["data"]["entity_ref"]
    saved_free, _ = _create(app_client, code="MAT-UNIT-FREE", request_key="mat-unit-create-00002")
    free_ref = saved_free["data"]["entity_ref"]

    with _database(app_client) as conn:
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-UNIT', 'Part Unit')")
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date) "
            "VALUES ('B-UNIT', 'P-UNIT', 'Part Unit', 2, '2026-12-01')"
        )
        conn.execute("INSERT INTO BatchMaterials(batch_id, material_id, required_qty) VALUES ('B-UNIT', 'MAT-UNIT-1', 5.0)")
        conn.commit()

    # 1. 表单入口：改单位与清空单位均返回 409 constraint_conflict 且落库不变；改其他字段正常放行。
    detail = _detail(app_client, ref)
    for bad_unit, key in (("g", "mat-unit-change-00001"), (None, "mat-unit-clear-00001")):
        resp = _write(app_client, ref, "update", detail["write_context"], {"fields": {"unit": bad_unit}}, key)
        assert resp.status_code == 409, resp.get_data(as_text=True)
        err = resp.get_json()["error"]
        assert err["code"] == "constraint_conflict"
        assert err["message"] == REFERENCED_UNIT_CHANGE_MESSAGE
        assert [item["path"] for item in err["fields"]] == ["fields.unit"]
    assert _detail(app_client, ref)["fields"]["unit"] == "kg"

    allowed = _write(
        app_client,
        ref,
        "update",
        detail["write_context"],
        {"label": "Renamed", "fields": {"spec": "square", "unit": "kg", "stock_qty": 20, "remark": "updated"}},
        "mat-unit-other-fields-00001",
    )
    assert allowed.status_code == 200 and allowed.get_json()["result"] == "committed"
    fresh = _detail(app_client, ref)
    assert fresh["label"] == "Renamed" and fresh["fields"] == {
        "spec": "square", "unit": "kg", "stock_qty": 20.0, "remark": "updated"
    }

    # 2. CSV / XLSX 导入预检：已引用物料修改或清空单位在预检即拦截并置 can_confirm=False；不改单位的更新正常确认。
    for fmt in ("csv", "xlsx"):
        for new_unit in ("g", r"\N"):
            resp = upload(
                app_client,
                file_bytes([("MAT-UNIT-1", new_unit, 30)], fmt, ("物料编号", "单位", "库存数量")),
                fmt,
            )
            assert resp.status_code == 200, resp.get_data(as_text=True)
            preview = resp.get_json()["data"]
            assert preview["can_confirm"] is False
            row = preview["rows"][0]
            assert row["result"] == "rejected"
            assert row["errors"] == [{
                "row": 2,
                "field": "unit",
                "code": "constraint_conflict",
                "message": REFERENCED_UNIT_CHANGE_MESSAGE,
            }]

        ok_resp = upload(
            app_client,
            file_bytes([("MAT-UNIT-1", "kg", 25 if fmt == "csv" else 28)], fmt, ("物料编号", "单位", "库存数量")),
            fmt,
        )
        assert ok_resp.status_code == 200, ok_resp.get_data(as_text=True)
        ok_preview = ok_resp.get_json()["data"]
        assert ok_preview["can_confirm"] is True
        assert ok_preview["rows"][0]["requires_confirmation"] is True
        confirmed = confirm(app_client, ok_preview, key=f"mat-unit-same-{fmt}-00001")
        assert confirmed.status_code == 200, confirmed.get_data(as_text=True)

    assert _detail(app_client, ref)["fields"]["stock_qty"] == 28.0
    assert _detail(app_client, ref)["fields"]["unit"] == "kg"

    # 3. 未引用物料预检改单位通过后、确认前被批次引用：确认阶段锁内复核拦截且原单位不变。
    free_preview_resp = upload(
        app_client,
        file_bytes([("MAT-UNIT-FREE", "g")], "csv", ("物料编号", "单位")),
        "csv",
    )
    assert free_preview_resp.status_code == 200
    free_preview = free_preview_resp.get_json()["data"]
    assert free_preview["can_confirm"] is True
    with _database(app_client) as conn:
        conn.execute(
            "INSERT INTO BatchMaterials(batch_id, material_id, required_qty) VALUES ('B-UNIT', 'MAT-UNIT-FREE', 3.0)"
        )
        conn.commit()
    stale_confirm = confirm(app_client, free_preview, key="mat-unit-became-referenced-00001")
    assert stale_confirm.status_code == 409
    assert _detail(app_client, free_ref)["fields"]["unit"] == "kg"


def test_rejected_in_use_material_rows_stop_asking_for_review_and_counts_follow_the_recognized_code(app_client):
    """在用物料同编号两行改库存：按重复拒绝、不会写入，也就不再要求额外核对，错格仍指向编号；单独一行时照旧要核对。
    关联数按认出的编号读：没写编号的行认不出是哪一条，关联数未知；新编号没有任何需求，是真实的 0。"""
    from tests.workbench.material_actions_api_support import upload

    _create(app_client, code="MAT-R3", request_key="mat-r3-create-000001")
    with _database(app_client) as conn:
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-R3', 'Part R3')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date) "
                     "VALUES ('B-R3', 'P-R3', 'Part R3', 2, '2026-12-01')")
        conn.execute("INSERT INTO BatchMaterials(batch_id, material_id, required_qty) VALUES ('B-R3', 'MAT-R3', 5.0)")
        conn.commit()
    headers = ("物料编号", "名称", "库存数量")
    twice = upload(app_client, file_bytes([("MAT-R3", "", 30), ("MAT-R3", "", 31)], "csv", headers)).get_json()["data"]
    assert (twice["summary"]["update"], twice["summary"]["rejected"], twice["can_confirm"]) == (0, 2, False)
    assert [(row["result"], row["requires_confirmation"], row["errors"][-1]["field"], row["errors"][-1]["code"])
            for row in twice["rows"]] == [("rejected", False, "business_code", "duplicate_entry")] * 2
    mixed = upload(app_client, file_bytes([("MAT-R3", "", 30), ("", "只有名称", 1), ("MAT-NEW", "新料", 2)], "csv", headers))
    assert [(row["business_code"], row["result"], row["requires_confirmation"], row["reference_count"])
            for row in mixed.get_json()["data"]["rows"]] == [
        ("MAT-R3", "update", True, 1), (None, "rejected", False, None), ("MAT-NEW", "new", False, 0)]


def test_material_import_new_row_collects_padded_code_and_other_field_errors_once(app_client, monkeypatch):
    """R3-MIN-5：物料 CSV/XLSX 导入预检在同一新建行同时报告首尾空白编号与非法状态/空名称/非法库存错误，且合法新号仅执行一次 business_code_text。"""
    from core.models import workbench_material
    from core.services.workbench.material import files as material_files
    from tests.workbench.material_actions_api_support import upload

    for fmt in ("csv", "xlsx"):
        resp = upload(
            app_client,
            file_bytes(
                [
                    (" MAT-PAD-1 ", "新物料一", 5, "错误状态"),
                    (" MAT-PAD-2 ", "", -3, "启用"),
                ],
                fmt,
                ("物料编号", "名称", "库存数量", "状态"),
            ),
            fmt,
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        preview = resp.get_json()["data"]
        assert preview["can_confirm"] is False
        row_bad_status, row_bad_label = preview["rows"]
        assert {err["field"] for err in row_bad_status["errors"]} == {"business_code", "status"}
        assert any("物料编号不能有首尾空格" in err["message"] for err in row_bad_status["errors"])
        assert {err["field"] for err in row_bad_label["errors"]} == {"business_code", "label"}
        assert any("物料编号不能有首尾空格" in err["message"] for err in row_bad_label["errors"])

    text_calls = []
    decoded_calls = []
    from core.models import workbench_resource_input
    real_admit_decoded = material_files.admit_decoded_business_code

    def spy_code_text(value, *, label="编号"):
        text_calls.append((value, label))
        raise AssertionError("已解码物料导入不应再调用 business_code_text 重查类型与 NUL")

    def spy_admit_decoded(code, *, label="编号"):
        decoded_calls.append((code, label))
        return real_admit_decoded(code, label=label)

    monkeypatch.setattr(workbench_material, "business_code_text", spy_code_text)
    monkeypatch.setattr(workbench_resource_input, "business_code_text", spy_code_text)
    monkeypatch.setattr(material_files, "admit_decoded_business_code", spy_admit_decoded)
    ok_resp = upload(
        app_client,
        file_bytes([("MAT-ONCE-1", "单次验号物料", 10, "启用")], "csv", ("物料编号", "名称", "库存数量", "状态")),
        "csv",
    )
    assert ok_resp.status_code == 200 and ok_resp.get_json()["data"]["can_confirm"] is True
    assert text_calls == []
    assert decoded_calls == [("MAT-ONCE-1", "物料编号")]


def test_material_detail_404_zero_orphan_tokens_and_filtered_export_preview_skips_sorting(app_client, monkeypatch):
    """R4-MIN-6 + R4-OD-4d + R4-OD-7：物料详情无票 404 零孤儿票、旧票保 409；批删 capture_by_refs 只返活跃物料无冗余 identities；列筛选预检不跑排序。"""
    from core.services.workbench.facts.table_cells import text_cell
    from core.services.workbench.facts.table_index import ResourceTableIndex
    from data.repositories.workbench_material_file_repo import WorkbenchMaterialFileRepository

    saved, _ = _create(app_client, code="MAT-DEL-404", request_key="mat-del-404-create-00001")
    mat_ref = saved["data"]["entity_ref"]

    det_ok = app_client.get(f"/api/workbench/v1/entities/material/{mat_ref}")
    assert det_ok.status_code == 200
    old_snap = det_ok.get_json()["meta"]["snapshot_ref"]

    with _database(app_client) as conn:
        captured = WorkbenchMaterialFileRepository(conn).capture_by_refs([mat_ref, "f" * 48])
        assert set(captured) == {"materials", "requirements"}
        assert list(captured["materials"]) == ["MAT-DEL-404"]
        conn.execute("DELETE FROM Materials WHERE material_id='MAT-DEL-404'")
        conn.commit()
        after_del = WorkbenchMaterialFileRepository(conn).capture_by_refs([mat_ref])
        assert after_del == {"materials": {}, "requirements": {}}

    stale_det = app_client.get(f"/api/workbench/v1/entities/material/{mat_ref}", query_string={"snapshot_ref": old_snap})
    assert stale_det.status_code == 409 and stale_det.get_json()["error"]["code"] == "snapshot_stale"

    read_tokens = app_client.application.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    missing_det = app_client.get(f"/api/workbench/v1/entities/material/{mat_ref}")
    assert missing_det.status_code == 404 and missing_det.get_json()["error"]["code"] == "entity_not_found"
    assert set(read_tokens) == before_tokens

    with _database(app_client) as conn:
        conn.executemany(
            "INSERT INTO Materials(material_id, name, stock_qty, status) VALUES (?, ?, ?, 'active')",
            [("MAT-FLT-1", "筛选甲", 1), ("MAT-FLT-2", "筛选乙", 2)],
        )
        conn.commit()

    col_filters = {"label": {"mode": "include", "values": [text_cell("筛选甲").key]}}
    q_resp = app_client.post(
        "/api/workbench/v1/entities/material/query",
        json={"column_filters": col_filters, "page": 1, "size": 20},
    )
    assert q_resp.status_code == 200
    q_snap = q_resp.get_json()["meta"]["snapshot_ref"]

    with monkeypatch.context() as mp_ord:
        mp_ord.setattr(
            ResourceTableIndex,
            "order_keys",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("物料导出预检不应执行排序")),
        )
        exp_prev = app_client.post(
            "/api/workbench/v1/exports/material/preview",
            json={"selection": "filtered", "scope": {"column_filters": col_filters}, "page_size": 20, "snapshot_ref": q_snap},
        )
    assert exp_prev.status_code == 200 and exp_prev.get_json()["data"]["row_count"] == 1


def test_material_capture_without_order_by_unfiltered_export_count_sql_and_downtime_single_ref_lookup(
    app_client, monkeypatch
):
    """R6-OD-8 + R6-OD-9 + R6-OD-21：capture_by_codes 不带 ORDER BY；无列筛选物料导出预检走纯 SELECT COUNT(*) 免拉行与状态分组；
    停机创建直接由 MachineDowntimeRepository.create 返回新 downtime_ref，清理 WorkbenchDowntimeRepository.ref_for_id。"""
    from data.repositories.workbench_downtime_repo import WorkbenchDowntimeRepository
    from data.repositories.workbench_material_file_repo import WorkbenchMaterialFileRepository
    from data.repositories.workbench_material_query_repo import WorkbenchMaterialQueryRepository

    assert "ref_for_id" not in WorkbenchDowntimeRepository.__dict__

    with _database(app_client) as conn:
        conn.executemany(
            "INSERT INTO Materials(material_id, name, stock_qty, status) VALUES (?, ?, ?, 'active')",
            [("MAT-R6-1", "物料一", 5), ("MAT-R6-2", "物料二", 8)],
        )
        conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('MDT-R6', 'R6 Machine', 'active')")
        conn.commit()
        machine_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='MDT-R6' AND active=1"
        ).fetchone()[0]
        cap_sql = []
        conn.set_trace_callback(cap_sql.append)
        try:
            captured = WorkbenchMaterialFileRepository(conn).capture_by_codes(["MAT-R6-2", "MAT-R6-1"])
        finally:
            conn.set_trace_callback(None)
    assert set(captured["materials"]) == {"MAT-R6-1", "MAT-R6-2"}
    mat_cap_sqls = [sql for sql in cap_sql if "FROM Materials AS m" in sql]
    assert len(mat_cap_sqls) == 1 and "ORDER BY" not in mat_cap_sqls[0].upper(), mat_cap_sqls

    # R6-OD-9：无 column_filters 的物料导出预检（all 与 filtered）走 count_rows，不执行 toolbar_rows 或 status_counts。
    mat_snap = app_client.post(
        "/api/workbench/v1/entities/material/query",
        json={"page": 1, "size": 20},
    ).get_json()["meta"]["snapshot_ref"]
    flt_snap = app_client.post(
        "/api/workbench/v1/entities/material/query",
        json={"query": "MAT-R6-", "page": 1, "size": 20},
    ).get_json()["meta"]["snapshot_ref"]
    with monkeypatch.context() as mp_cnt:
        mp_cnt.setattr(
            WorkbenchMaterialQueryRepository,
            "toolbar_rows",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("无列筛选导出预检不应拉取全量物料索引行")),
        )
        mp_cnt.setattr(
            WorkbenchMaterialQueryRepository,
            "status_counts",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("无列筛选导出预检不应执行 GROUP BY status")),
        )
        all_prev = app_client.post(
            "/api/workbench/v1/exports/material/preview",
            json={"selection": "all", "scope": {}, "page_size": 20, "snapshot_ref": mat_snap},
        )
        assert all_prev.status_code == 200 and all_prev.get_json()["data"]["row_count"] >= 2
        flt_prev = app_client.post(
            "/api/workbench/v1/exports/material/preview",
            json={"selection": "filtered", "scope": {"query": "MAT-R6-"}, "page_size": 20, "snapshot_ref": flt_snap},
        )
        assert flt_prev.status_code == 200 and flt_prev.get_json()["data"]["row_count"] == 2

    # R6-OD-21：创建停机时只由 MachineDowntimeRepository.create 查一次新建的 machine_downtime 实体引用并直接返回。
    from data.repositories.machine_downtime_repo import MachineDowntimeRepository

    dt_base = f"/api/workbench/v1/entities/machine/{machine_ref}/downtimes"
    dt_init = app_client.get(dt_base).get_json()["data"]
    create_returns = []
    orig_dt_create = MachineDowntimeRepository.create

    def spy_dt_create(repo, *args, **kwargs):
        ref_val = orig_dt_create(repo, *args, **kwargs)
        create_returns.append(ref_val)
        return ref_val

    with monkeypatch.context() as mp_dt:
        mp_dt.setattr(MachineDowntimeRepository, "create", spy_dt_create)
        dt_created = app_client.post(
            dt_base + "/create",
            json={
                "request_key": "r6-od-21-dt-create-0001",
                "write_token": dt_init["write_context"]["write_token"],
                "input": {
                    "start_time": "2026-10-18T08:00:00",
                    "end_time": "2026-10-18T10:00:00",
                    "reason_code": "maintenance",
                    "reason_detail": "单次返参",
                },
            },
        )
    assert dt_created.status_code == 200, dt_created.get_json()
    new_dt_ref = dt_created.get_json()["data"]["downtime_ref"]
    assert create_returns == [new_dt_ref]
    listed_dt = app_client.get(dt_base).get_json()["data"]["rows"]
    assert [row["ref"] for row in listed_dt] == [new_dt_ref]



