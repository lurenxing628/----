"""批次文件导入：覆盖、替换与追加导入的批号保真与未改判定，公式与非法数量单元格只报一次错，
混合行、表头与上标数量的解析。"""

from datetime import date

from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    confirm,
    list_data,
    post,
    ref_for,
)

_batch_fixture = batch_database


def test_batch_import_preserves_internal_spaced_codes_in_overwrite_and_replace_and_rejects_padded_new_codes(batch_client):
    from core.infrastructure.transaction import TransactionManager
    from core.models.part import Part
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope
    from data.repositories.part_repo import PartRepository

    client, conn = batch_client, batch_client.batch_conn
    with TransactionManager(conn).transaction():
        spaced_part_ref = PartRepository(conn).create(Part(part_no="P 1", part_name="spaced-part"))

    base_create_fields = {
        "quantity": 7,
        "due_date": "2026-10-20",
        "priority": "normal",
        "ready_status": "yes",
        "ready_date": None,
        "remark": "spaced-batch",
    }
    for idx, padded_code in enumerate((" B-NEW ", "\u00a0B-NEW", "\u3000B-NEW\u3000", "\x85B-NEW")):
        bad_create = post(
            client,
            "create",
            {"business_code": padded_code, "part_ref": spaced_part_ref, "fields": base_create_fields},
            key=f"batch-create-padded-{idx:02d}",
        )
        err = assert_error(bad_create, "invalid_input", 422)["error"]
        assert err["fields"] == [{"path": "business_code", "message": "批次号不能有首尾空格，请重新输入。"}]

    overlong_create = post(
        client,
        "create",
        {"business_code": "B" * 201, "part_ref": spaced_part_ref, "fields": base_create_fields},
        key="batch-create-overlong-01",
    )
    assert assert_error(overlong_create, "invalid_input", 422)["error"]["fields"][0]["path"] == "business_code"

    created_spaced = post(
        client,
        "create",
        {"business_code": "B 1", "part_ref": spaced_part_ref, "fields": base_create_fields},
        key="batch-create-spaced-ok-01",
    )
    assert created_spaced.status_code == 200, created_spaced.get_json()
    service = WorkbenchBatchFileService(conn)
    facts_reader = BatchFacts(conn, material_day=date.today().isoformat())

    # 1) 不存在的带首尾空格批次号或图号必须被拒绝，不串改近似兄弟
    bad_xlsx = write_batch_file(
        [
            ["B 1", None, "P 1", 12, "2026-10-20", "普通", "齐套", "", "updated-spaced", "未开工", "齐套"],
            [" B-NEW ", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
            ["B-GOOD", None, " P-NONE ", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
        ]
    )
    bad_parsed = service.read(bad_xlsx, "overwrite")
    bad_preview = service.preview(
        BatchFactScope(
            facts_reader,
            mode="import_preview",
            query_filter=service.import_preview_filter(bad_parsed, "overwrite"),
        ),
        "overwrite",
        bad_parsed,
    )
    assert bad_preview["can_confirm"] is False
    assert bad_preview["rows"][0]["business_code"] == "B 1"
    assert bad_preview["rows"][0]["action"] == "update"
    assert bad_preview["rows"][0]["errors"] == []
    assert bad_preview["rows"][1]["errors"] == ["批次号不能有首尾空格，请修正后重新导入。"]
    assert bad_preview["rows"][2]["errors"] == ["图号“ P-NONE ”不存在，请先在「基础资料 → 工艺」中维护零件。"]

    # 2) overwrite 模式下更新 "B 1"，保持无空格兄弟 "B1" 不动
    overwrite_xlsx = write_batch_file(
        [["B 1", None, "P 1", 12, "2026-10-20", "普通", "齐套", "", "updated-spaced", "未开工", "齐套"]]
    )
    overwrite_parsed = service.read(overwrite_xlsx, "overwrite")
    overwrite_doc = service.preview(
        BatchFactScope(
            facts_reader,
            mode="import_preview",
            query_filter=service.import_preview_filter(overwrite_parsed, "overwrite"),
        ),
        "overwrite",
        overwrite_parsed,
    )
    assert overwrite_doc["can_confirm"] is True, overwrite_doc
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(facts_reader, command=True)
        try:
            outcome = service.apply(scope, overwrite_doc)
        finally:
            scope.clear()
    assert outcome.result == "committed"
    quantities = dict(
        conn.execute("SELECT batch_id, quantity FROM Batches WHERE batch_id IN ('B1', 'B 1')").fetchall()
    )
    assert quantities == {"B1": 17, "B 1": 12}

    # 3) replace 模式下重导 "B 1" 与 "B1"，各自精确保留原编号；B1 在当前正式计划里，先撤出才能被清除重导。
    withdrawn = post(client, "withdraw", {"declared_operator": "调度员", "reason": "清除重导"},
                     key="import-replace-withdraw-01", ref=ref_for(client, key="B1"))
    assert withdrawn.status_code == 200, withdrawn.get_json()
    replace_xlsx = write_batch_file(
        [
            ["B1", None, "P1", 8, "2026-10-20", "普通", "齐套", "", "trimmed-replaced", "未开工", "齐套"],
            ["B 1", None, "P 1", 15, "2026-10-20", "急件", "齐套", "", "spaced-replaced", "未开工", "齐套"],
        ]
    )
    replace_doc = service.preview(
        BatchFactScope(facts_reader), "replace", service.read(replace_xlsx, "replace")
    )
    assert replace_doc["can_confirm"] is True, replace_doc
    assert [row["input"]["business_code"] for row in replace_doc["rows"]] == ["B1", "B 1"]
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(facts_reader, command=True)
        try:
            replace_outcome = service.apply(scope, replace_doc)
        finally:
            scope.clear()
    assert replace_outcome.result == "committed"
    replaced = {
        row["batch_id"]: (row["part_no"], row["quantity"], row["remark"])
        for row in conn.execute("SELECT batch_id, part_no, quantity, remark FROM Batches").fetchall()
    }
    assert replaced == {
        "B1": ("P1", 8, "trimmed-replaced"),
        "B 1": ("P 1", 15, "spaced-replaced"),
    }


def test_import_preview_reports_formula_cell_error_once_without_duplicate_code_prefix(batch_client):
    from io import BytesIO

    import openpyxl

    from core.models.workbench_batch_file import FILE_HEADERS

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(FILE_HEADERS))
    sheet.append(["FORMULA-B1", None, "P1", "=1+1", "2026-10-20", "普通", "齐套", "", ""])
    payload = BytesIO()
    book.save(payload)

    ticket = list_data(batch_client)["meta"]["snapshot_ref"]
    response = batch_client.post(
        BASE + "/import-preview",
        data={
            "mode": "append",
            "scope": "{}",
            "snapshot_ref": ticket,
            "file": (BytesIO(payload.getvalue()), "batches.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    (row,) = data["rows"]
    assert row["action"] == "rejected" and row["business_code"] == "FORMULA-B1"
    assert len(row["errors"]) == 1
    assert not row["errors"][0].startswith("[1001]")


def test_batch_overwrite_import_treats_equal_text_quantity_as_unchanged(batch_client):
    """XLSX 覆盖导入中合法等值文本数量（如 "5" 对存量整数 5）经归一化后归为 unchanged，不阻断也不误触改量。"""
    from datetime import date

    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    free_ref = ref_for(client, "batch", "FREE-001")
    # 挂接一条已核对物料需求，同时验证有物料批次也不会因文本 "5" 误判改量。
    assert (
        post(
            client,
            "materials_update",
            {
                "removed_keys": [],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": ref_for(client, "material", "MAT1"),
                        "required_quantity": 5,
                        "available_quantity": 5,
                        "operation_ref": None,
                    }
                ],
            },
            key="text-qty-unchanged-mat-001",
            ref=free_ref,
        ).status_code
        == 200
    )

    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())

    # 1) 稀疏覆盖：只填批次号、图号和文本数量 "5"（其余列留空，kept 为空）。
    sparse_raw = write_batch_file([["FREE-001", None, "P1", "5", "", "", "", "", ""]])
    sparse_parsed = file_svc.read(sparse_raw, "overwrite")
    sparse_doc = file_svc.preview(
        BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(sparse_parsed, "overwrite")),
        "overwrite",
        sparse_parsed,
    )
    assert sparse_doc["can_confirm"] is True, sparse_doc
    assert sparse_doc["rows"][0]["action"] == "unchanged"
    assert sparse_doc["rows"][0]["errors"] == []

    # 2) 全列回导但数量为文本 "5"、维护齐套标记为「齐套」：同样归为 unchanged。
    full_raw = write_batch_file([["FREE-001", None, "P1", "5", "", "普通", "齐套", "", "keep-hidden", "未开工", "齐套"]])
    full_parsed = file_svc.read(full_raw, "overwrite")
    full_doc = file_svc.preview(
        BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(full_parsed, "overwrite")),
        "overwrite",
        full_parsed,
    )
    assert full_doc["can_confirm"] is True, full_doc
    assert full_doc["rows"][0]["action"] == "unchanged"
    assert full_doc["rows"][0]["errors"] == []


def test_batch_overwrite_import_treats_blank_existing_row_as_unchanged(batch_client):
    """覆盖导入时一行改量、另一行仅填已有批次号其余留空：can_confirm=True，第二行归为 unchanged 且不装载重投影。"""
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    before_b1_qty = conn.execute("SELECT quantity FROM Batches WHERE batch_id='B1'").fetchone()[0]
    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())

    raw = write_batch_file(
        [
            ["FREE-001", None, "P1", 8, "", "", "", "", ""],
            ["B1", None, "", "", "", "", "", "", ""],
        ]
    )
    parsed = file_svc.read(raw, "overwrite")
    doc = file_svc.preview(
        BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, "overwrite")),
        "overwrite",
        parsed,
    )
    assert doc["can_confirm"] is True, doc
    row_update, row_blank = doc["rows"]
    assert row_update["action"] == "update"
    assert row_update["before"]["fields"]["quantity"] == 5
    assert "operations" not in row_update["before"]
    assert row_blank["action"] == "unchanged"
    assert row_blank["errors"] == []
    assert row_blank["before"] is None
    assert row_blank["entity_ref"] == ref_for(client, "batch", "B1")

    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(reader, command=True)
        try:
            outcome = file_svc.apply(scope, doc)
        finally:
            scope.clear()
    assert outcome.result == "committed"
    assert conn.execute("SELECT quantity FROM Batches WHERE batch_id='FREE-001'").fetchone()[0] == 8
    assert conn.execute("SELECT quantity FROM Batches WHERE batch_id='B1'").fetchone()[0] == before_b1_qty


def test_batch_append_import_checks_part_and_plan_code_then_skips_existing_without_validating_other_columns(batch_client):
    """只新增没有的批次（OD 08，推翻补充裁决 3 里“不核图号”的部分）：已有批次先核图号与计划号，留空或一致才跳过，
    其余业务列照旧不校验、不拉重关联；填了不一致的图号或计划号报行错；文件内重复批次号仍拒。"""
    import io
    import json

    from core.services.workbench.batch.file_codec import write_batch_file

    client, conn = batch_client, batch_client.batch_conn
    created = post(client, "create", {"plan_code": "JH-AP", "part_ref": ref_for(client, "part", "P1"), "fields": {
        "quantity": 3, "due_date": None, "priority": "normal", "ready_status": "yes", "ready_date": None, "remark": None}},
        key="append-import-planned-001")
    assert created.status_code == 200, created.get_json()
    junk = [-999, "not-a-date", "乱填优先级", "乱填齐套", "bad", "任意备注"]

    snap_ref = list_data(client)["meta"]["snapshot_ref"]

    def append_preview(rows, name):
        response = client.post(BASE + "/import-preview", data={
            "mode": "append", "scope": json.dumps({}), "snapshot_ref": snap_ref,
            "file": (io.BytesIO(write_batch_file(rows)), name)}, content_type="multipart/form-data")
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    # 1) 图号、计划号与库里一致或留空的已有批次直接跳过，数量、交期等乱填也不校验；批次号留空按计划号生成出已有批次同样跳过。
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        doc = append_preview([
            ["B1", None, "P1", *junk], ["FREE-001", None, None, *junk], [None, "JH-AP", "P1", *junk],
            ["NEW-APP-01", None, "P1", 12, "2026-10-20", "急件", "未齐套", "", "新批次"],
        ], "append.xlsx")
    finally:
        conn.set_trace_callback(None)
    assert doc["can_confirm"] is True, doc
    assert [(row["business_code"], row["action"], row["errors"]) for row in doc["rows"]] == [
        ("B1", "skipped", []), ("FREE-001", "skipped", []), ("JH-AP-P1", "skipped", []), ("NEW-APP-01", "create", [])]
    assert doc["rows"][0]["entity_ref"] == ref_for(client, "batch", "B1")
    heavy_tables = ("BatchOperations", "BatchExternalContexts", "WorkbenchOutsourcingReceipts", "OperationExecutionStates", "BatchMaterials")
    assert not any(table in sql for sql in queries for table in heavy_tables)

    # 2) 已有批次填了不一样的图号或计划号：不再悄悄跳过，逐行说明库里和文件里各是什么。
    mismatched = append_preview([
        ["B1", None, "NO-SUCH-PART", *junk], ["FREE-001", "JH-X", None, *junk], ["JH-AP-P1", "JH-OTHER", None, *junk],
    ], "append-mismatch.xlsx")
    assert mismatched["can_confirm"] is False
    assert [row["errors"] for row in mismatched["rows"]] == [
        ["批次号“B1”已存在，图号是“P1”，与文件里的“NO-SUCH-PART”不一致，没有导入。"],
        ["批次号“FREE-001”已存在，没有计划号，与文件里的“JH-X”不一致，没有导入。"],
        ["批次号“JH-AP-P1”已存在，计划号是“JH-AP”，与文件里的“JH-OTHER”不一致，没有导入。"],
    ]

    # 3) 文件内重复批次号在 append 模式下依然必须拒绝。
    dup_doc = append_preview([["B1", None, "", "", "", "", "", "", ""], ["B1", None, "", "", "", "", "", "", ""]], "dup-append.xlsx")
    assert dup_doc["can_confirm"] is False
    assert dup_doc["rows"][0]["action"] == "skipped"
    assert dup_doc["rows"][1]["action"] == "rejected"
    assert "重复批次号" in dup_doc["rows"][1]["errors"][0]


def test_batch_overwrite_import_mixed_rows_material_ready_header_and_superscript_quantity(batch_client):
    """M2 + m12：混合改量行与改维护齐套标记行、有物料批次仅改齐套在预检即拒、上标数字²不500且5.0/+5等值不拉重关联。"""
    import io
    import json

    from core.services.workbench.batch.file_codec import write_batch_file
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    insert_row(conn, "Batches", dict(batch_id="NOMAT-001", part_no="P1", part_name="part", quantity=5, ready_status="no"))
    insert_row(conn, "Batches", dict(batch_id="WITHMAT-001", part_no="P1", part_name="part", quantity=5, ready_status="no"))
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    withmat_ref = ref_for(client, "batch", "WITHMAT-001")
    assert (
        post(
            client,
            "materials_update",
            {
                "removed_keys": [],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": ref_for(client, "material", "MAT1"),
                        "required_quantity": 5,
                        "available_quantity": 0,
                        "operation_ref": None,
                    }
                ],
            },
            key="mixed-import-withmat-setup-001",
            ref=withmat_ref,
        ).status_code
        == 200
    )

    def post_preview(rows, filename, *, snap_ref=None):
        token = list_data(client)["meta"]["snapshot_ref"] if snap_ref is None else snap_ref
        content = write_batch_file(rows)
        return client.post(
            BASE + "/import-preview",
            data={
                "mode": "overwrite",
                "scope": json.dumps({}),
                "snapshot_ref": token,
                "file": (io.BytesIO(content), filename),
            },
            content_type="multipart/form-data",
        )

    # 1) 混合改量行（FREE-001）+ 无物料批次仅改「维护齐套标记」（NOMAT-001）：预检与确认均 200 committed（绝不 KeyError 500）。
    mixed_preview_resp = post_preview(
        [
            ["FREE-001", None, "P1", 9, "", "", "", "", ""],
            ["NOMAT-001", None, "P1", 5, "", "", "齐套", "", ""],
        ],
        "mixed-overwrite.xlsx",
    )
    assert mixed_preview_resp.status_code == 200, mixed_preview_resp.get_json()
    mixed_doc = mixed_preview_resp.get_json()["data"]
    assert "auto_generate_operations" not in mixed_doc
    assert mixed_doc["can_confirm"] is True, mixed_doc
    assert [row["action"] for row in mixed_doc["rows"]] == ["update", "update"]
    mixed_confirm = confirm(client, mixed_doc, path="/import-confirm", key="mixed-overwrite-confirm-001")
    assert mixed_confirm.status_code == 200, mixed_confirm.get_json()
    assert mixed_confirm.get_json()["result"] == "committed"
    assert conn.execute("SELECT quantity FROM Batches WHERE batch_id='FREE-001'").fetchone()[0] == 9
    assert conn.execute("SELECT ready_status FROM Batches WHERE batch_id='NOMAT-001'").fetchone()[0] == "yes"

    # 2) 有物料批次仅改「维护齐套标记」：在预检即被拒，绝不放到确认才 409。
    mat_ready_resp = post_preview([["WITHMAT-001", None, "P1", 5, "", "", "齐套", "", ""]], "withmat-ready.xlsx")
    assert mat_ready_resp.status_code == 200, mat_ready_resp.get_json()
    mat_ready_doc = mat_ready_resp.get_json()["data"]
    assert mat_ready_doc["can_confirm"] is False
    assert mat_ready_doc["rows"][0]["action"] == "rejected"
    assert "按物料需求计算" in mat_ready_doc["rows"][0]["errors"][0]

    # 3) 数量列填上标 "²"：预检正常返回 200 行级错误（绝不 500）。
    sup_resp = post_preview([["NOMAT-001", None, "P1", "²", "", "", "", "", ""]], "superscript-qty.xlsx")
    assert sup_resp.status_code == 200, sup_resp.get_json()
    sup_doc = sup_resp.get_json()["data"]
    assert sup_doc["can_confirm"] is False
    assert sup_doc["rows"][0]["action"] == "rejected"
    assert sup_doc["rows"][0]["errors"]

    # 4) 数量列填等值文本 "5.0" / "+5"：预筛识别为未改量，不拉取重关联且判 unchanged。
    heavy_tables = ("BatchOperations", "BatchExternalContexts", "WorkbenchOutsourcingReceipts", "BatchQuantitySplits", "OperationExecutionStates")
    eq_snap_ref = list_data(client)["meta"]["snapshot_ref"]
    for text_qty in ("5.0", "+5"):
        queries = []
        conn.set_trace_callback(queries.append)
        try:
            eq_resp = post_preview([["NOMAT-001", None, "P1", text_qty, "", "", "", "", ""]], f"eq-{text_qty}.xlsx", snap_ref=eq_snap_ref)
        finally:
            conn.set_trace_callback(None)
        assert eq_resp.status_code == 200, eq_resp.get_json()
        eq_doc = eq_resp.get_json()["data"]
        assert eq_doc["can_confirm"] is True
        assert eq_doc["rows"][0]["action"] == "unchanged"
        assert not any(table in sql for sql in queries for table in heavy_tables)


def test_batch_overwrite_import_parses_invalid_quantity_cell_once(batch_client, monkeypatch):
    """overwrite 模式非法数量单元格按物理源行在准入阶段只解析一次，不二次解析。"""
    from core.services.common import excel_validators
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    conn = batch_client.batch_conn
    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())
    raw = write_batch_file([["FREE-001", None, "P1", "not-a-number", "", "", "", "", ""]])
    parsed = file_svc.read(raw, "overwrite")

    calls = []
    orig_parse = excel_validators.parse_required_int

    def counted_parse(*args, **kwargs):
        calls.append(args[0])
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(excel_validators, "parse_required_int", counted_parse)
    doc = file_svc.preview(
        BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, "overwrite")),
        "overwrite",
        parsed,
    )
    assert doc["can_confirm"] is False and doc["rows"][0]["errors"]
    assert calls == ["not-a-number"]


def test_batch_overwrite_import_isolates_quantity_and_errors_per_physical_row_and_skips_existing_plan_anti_join(
    batch_client, monkeypatch
):
    """P3-A2：增量更新中两行同填新增批号 B-NEW，首行因计划号带首空格被拒且带数量 11 或非法文本“待核对”，
    次行合法且数量为 15：次行只认自己的 15，绝不继承首行数量或错误；首行被前置拒绝也不解析数量；
    已有批次更新与追加不跑主批反连接查询。"""
    from core.services.common import excel_validators
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())

    for first_qty in (11, "待核对"):
        calls = []
        orig_parse = excel_validators.parse_required_int

        def counted_parse(*args, **kwargs):
            calls.append(args[0])
            return orig_parse(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(excel_validators, "parse_required_int", counted_parse)
            raw = write_batch_file(
                [
                    ["B-NEW", " JH-BAD", "P1", first_qty, "2026-10-20", "普通", "齐套", "", "bad-first", "未开工", "齐套"],
                    ["B-NEW", "JH-OK", "P1", "15", "2026-10-20", "普通", "齐套", "", "good-second", "未开工", "齐套"],
                ]
            )
            parsed = file_svc.read(raw, "overwrite")
            doc = file_svc.preview(
                BatchFactScope(
                    reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, "overwrite")
                ),
                "overwrite",
                parsed,
            )
        assert doc["can_confirm"] is False
        first_row, second_row = doc["rows"]
        assert first_row["action"] == "rejected"
        assert first_row["errors"] == ["计划号不能有首尾空格，请修正后重新导入。"]
        assert second_row["action"] == "create"
        assert second_row["errors"] == []
        assert second_row["input"]["business_code"] == "B-NEW"
        assert second_row["input"]["plan_code"] == "JH-OK"
        assert second_row["input"]["fields"]["quantity"] == 15
        assert calls == ["15"]

    # 仅含已有批次的 overwrite / append 不执行主批反连接查询。
    created = post(
        client,
        "create",
        {
            "plan_code": "JH-EXIST",
            "part_ref": ref_for(client, "part", "P1"),
            "fields": {
                "quantity": 5, "due_date": "2026-10-20", "priority": "normal",
                "ready_status": "yes", "ready_date": None, "remark": None,
            },
        },
        key="existing-no-anti-join-001",
    )
    assert created.status_code == 200, created.get_json()
    existing_raw = write_batch_file(
        [["JH-EXIST-P1", "JH-EXIST", "P1", 5, "2026-10-20", "普通", "齐套", "", "touch-remark", "未开工", "齐套"]]
    )
    for mode in ("overwrite", "append"):
        parsed = file_svc.read(existing_raw, mode)
        trace = []
        conn.set_trace_callback(trace.append)
        try:
            doc = file_svc.preview(
                BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, mode)),
                mode,
                parsed,
            )
        finally:
            conn.set_trace_callback(None)
        assert doc["can_confirm"] is True
        assert not any("BatchQuantitySplits" in sql and "plan_code" in sql for sql in trace), trace
