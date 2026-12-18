"""批次字段与物料需求修改：改量往返不洗白物料复核，表单与导入共用同一套改量齐套规则，仅改备注照常预检与提交，
物料需求的复核投影、到货重排与单位校验。"""

from datetime import date
from io import BytesIO

from core.services.workbench.batch.file_codec import write_batch_file
from tests._support.sqlite_snapshot import stored_state
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    detail,
    list_data,
    post,
    ref_for,
)

_batch_fixture = batch_database


def test_quantity_change_roundtrip_5_8_5_never_whitewashes_material_review(batch_client):
    """5 -> 8 -> 5 改回原批量后，物料复核保持 (NULL, 1) 待复核，绝不自动洗白，直到重新保存物料需求。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    free_ref = ref_for(client)
    save = post(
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
        key="qty-585-mat-0001",
        ref=free_ref,
    )
    assert save.status_code == 200, save.get_json()
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (5, 0)

    # 5 -> 8：清空 reviewed_batch_quantity 并置 quantity_review_required=1，齐套降为 no。
    up = post(client, "update", {"fields": {"quantity": 8}}, key="qty-585-up-00001", ref=free_ref)
    assert up.status_code == 200, up.get_json()
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (None, 1)
    assert conn.execute("SELECT ready_status FROM Batches WHERE batch_id='FREE-001'").fetchone()[0] == "no"

    # 8 -> 5：改回原数 5 后仍为 (NULL, 1)，详情继续报 material_review_required，不自动洗白。
    back = post(client, "update", {"fields": {"quantity": 5}}, key="qty-585-back-001", ref=free_ref)
    assert back.status_code == 200, back.get_json()
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (None, 1)
    det = detail(client, free_ref)["data"]
    assert det["display_ready_status"] is None
    assert any(item["code"] == "material_review_required" for item in det["issues"])

    # 在物料需求页显式核对保存后才恢复 (5, 0) 与 yes。
    row_key = det["materials"]["requirements"][0]["row_key"]
    re_save = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": row_key,
                    "material_ref": ref_for(client, "material", "MAT1"),
                    "required_quantity": 5,
                    "available_quantity": 5,
                    "operation_ref": None,
                }
            ],
        },
        key="qty-585-resave-001",
        ref=free_ref,
    )
    assert re_save.status_code == 200, re_save.get_json()
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (5, 0)
    assert detail(client, free_ref)["data"]["display_ready_status"] == "yes"


def test_unified_quantity_change_readiness_rules_in_form_and_import(batch_client):
    """表单与 XLSX 导入改量齐套规则统一：省略/原样回导旧值/显式 no 放行，显式 yes/partial 一律拒绝。"""
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    free_ref = ref_for(client)
    assert post(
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
        key="unified-ready-mat-001",
        ref=free_ref,
    ).status_code == 200
    assert conn.execute("SELECT ready_status FROM Batches WHERE batch_id='FREE-001'").fetchone()[0] == "yes"

    # 1) 表单/API 改量时显式传 yes（即使旧值就是 yes）或 partial 必须在 diff 过滤前拒绝。
    for idx, bad_ready in enumerate(("yes", "partial")):
        resp = post(
            client,
            "update",
            {"fields": {"quantity": 8, "ready_status": bad_ready}},
            key=f"unified-ready-api-bad-{idx}",
            ref=free_ref,
        )
        assert_error(resp, "constraint_conflict", 409)
    assert conn.execute("SELECT quantity, ready_status FROM Batches WHERE batch_id='FREE-001'").fetchone()[:] == (5, "yes")

    # 2) XLSX 覆盖导入：改量 + 显式改为部分齐套 -> 拒绝；改量 + 原样回导旧值「齐套」-> 允许并派生 no + (NULL, 1)。
    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())

    def preview_one(qty, ready_text):
        raw = write_batch_file([["FREE-001", None, "P1", qty, "", "普通", ready_text, "", "keep-hidden", "未开工", "齐套"]])
        parsed = file_svc.read(raw, "overwrite")
        return file_svc.preview(
            BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, "overwrite")),
            "overwrite",
            parsed,
        )

    bad_import = preview_one(8, "部分齐套")
    assert bad_import["can_confirm"] is False and bad_import["rows"][0]["action"] == "rejected"

    ok_import = preview_one(8, "齐套")
    assert ok_import["can_confirm"] is True and ok_import["rows"][0]["action"] == "update"
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(reader, command=True)
        try:
            outcome = file_svc.apply(scope, ok_import)
        finally:
            scope.clear()
    assert outcome.result == "committed"
    assert conn.execute("SELECT quantity, ready_status FROM Batches WHERE batch_id='FREE-001'").fetchone()[:] == (8, "no")
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (None, 1)

    # 3) 此时库里 ready_status='no'，XLSX 改量 + 显式改为「齐套」也必须拒绝。
    bad_import_yes = preview_one(9, "齐套")
    assert bad_import_yes["can_confirm"] is False and bad_import_yes["rows"][0]["action"] == "rejected"

    # 4) 表单/API 改量 + 显式传 no 允许提交并保持 (NULL, 1)。
    ok_api = post(
        client,
        "update",
        {"fields": {"quantity": 9, "ready_status": "no"}},
        key="unified-ready-api-no-001",
        ref=free_ref,
    )
    assert ok_api.status_code == 200, ok_api.get_json()
    assert conn.execute("SELECT quantity, ready_status FROM Batches WHERE batch_id='FREE-001'").fetchone()[:] == (9, "no")
    assert conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE batch_id='FREE-001'"
    ).fetchone()[:] == (None, 1)


def test_batch_remark_only_updates_preview_and_commit_and_expired_export_ref_returns_snapshot_stale(batch_client):
    """OD 08 + R3 MINOR 4：仅改备注时覆盖导入预检判更新、单批表单提交成功；export_ref 过期统一返回 snapshot_stale。"""
    import io
    import json

    from core.services.workbench.batch.file_codec import write_batch_file

    client = batch_client
    free_ref = ref_for(client, "batch", "FREE-001")
    snap_ref = list_data(client)["meta"]["snapshot_ref"]

    # 1) 覆盖导入仅改备注：预检判更新。
    content = write_batch_file([["FREE-001", None, "", "", "", "", "", "", "仅改备注"]])
    preview_resp = client.post(
        BASE + "/import-preview",
        data={
            "mode": "overwrite",
            "scope": json.dumps({}),
            "snapshot_ref": snap_ref,
            "file": (io.BytesIO(content), "remark-only.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert preview_resp.status_code == 200, preview_resp.get_json()
    assert preview_resp.get_json()["data"]["rows"][0]["action"] == "update"

    # 2) 单批表单仅改备注：提交成功。
    token = detail(client, free_ref)["data"]["write_context"]["write_token"]
    update_resp = client.post(
        BASE + "/" + free_ref + "/update",
        json={"request_key": "remark-only-no-heavy-001", "write_token": token, "input": {"fields": {"remark": "表单只改备注"}}},
    )
    assert update_resp.status_code == 200, update_resp.get_json()

    # 3) 导出下载 export_ref 未命中/过期统一返回 409 snapshot_stale。
    assert_error(client.get(BASE + "/export", query_string={"export_ref": "expired-export-token"}), "snapshot_stale", 409)


def test_material_requirement_projection_exposes_review_required_before_and_after_review_save(batch_client):
    """批次改量后物料需求行投影带出 review_required=True，确认复核保存（数量未变）后归 False。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    batch_ref = ref_for(client)
    mat_ref = ref_for(client, "material", "MAT1")
    setup = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": mat_ref,
                    "required_quantity": 10,
                    "available_quantity": 4,
                    "operation_ref": None,
                    "arrivals": [],
                }
            ],
        },
        key="review-required-setup-001",
        ref=batch_ref,
    )
    assert setup.status_code == 200, setup.get_json()
    before_req = detail(client, batch_ref)["data"]["materials"]["requirements"][0]
    assert before_req["review_required"] is False

    # 改量后触发数量复核标记，详情投影中的需求行显式暴露 review_required=True。
    qty_changed = post(
        client,
        "update",
        {"fields": {"quantity": 12}},
        key="review-required-qty-002",
        ref=batch_ref,
    )
    assert qty_changed.status_code == 200, qty_changed.get_json()
    pending_det = detail(client, batch_ref)["data"]
    pending_req = pending_det["materials"]["requirements"][0]
    assert pending_req["review_required"] is True

    # 数量不变，按原数量确认复核保存后 review_required 恢复 False。
    reviewed = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": pending_req["row_key"],
                    "material_ref": pending_req["material_ref"],
                    "required_quantity": pending_req["required_quantity"],
                    "available_quantity": pending_req["available_quantity"],
                    "operation_ref": pending_req["operation_ref"],
                    "arrivals": pending_req["arrivals"],
                }
            ],
        },
        context=pending_det["write_context"],
        key="review-required-confirm-003",
        ref=batch_ref,
    )
    assert reviewed.status_code == 200 and reviewed.get_json()["result"] == "committed", reviewed.get_json()
    after_req = detail(client, batch_ref)["data"]["materials"]["requirements"][0]
    assert after_req["review_required"] is False


def test_batch_material_arrivals_reordered_multiset_is_unchanged(batch_client):
    """同日不同数量 [4, 1] 与 [1, 4] 仅重排时按无序多重集判定 unchanged（不重写到料表、不推进修订），改量 [3, 2] 正常 committed。"""
    from core.services.workbench.facts.source_revisions import read_source_revisions

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    batch_ref = ref_for(client, "batch", "FREE-001")
    mat_ref = ref_for(client, "material", "MAT1")
    arrivals_a = [
        {"arrival_date": "2026-09-12", "quantity": 4},
        {"arrival_date": "2026-09-12", "quantity": 1},
    ]
    arrivals_reordered = [
        {"arrival_date": "2026-09-12", "quantity": 1},
        {"arrival_date": "2026-09-12", "quantity": 4},
    ]
    setup = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": mat_ref,
                    "required_quantity": 10,
                    "available_quantity": 0,
                    "operation_ref": None,
                    "arrivals": arrivals_a,
                }
            ],
        },
        key="arrivals-multiset-setup-01",
        ref=batch_ref,
    )
    assert setup.status_code == 200, setup.get_json()
    det = detail(client, batch_ref)["data"]
    req = det["materials"]["requirements"][0]
    rev_before = read_source_revisions(conn, ("batch_material_arrivals",))["batch_material_arrivals"]

    reordered = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": req["row_key"],
                    "material_ref": req["material_ref"],
                    "required_quantity": req["required_quantity"],
                    "available_quantity": req["available_quantity"],
                    "operation_ref": req["operation_ref"],
                    "arrivals": arrivals_reordered,
                }
            ],
        },
        context=det["write_context"],
        key="arrivals-multiset-reorder-02",
        ref=batch_ref,
    )
    assert reordered.status_code == 200 and reordered.get_json()["result"] == "unchanged", reordered.get_json()
    assert read_source_revisions(conn, ("batch_material_arrivals",))["batch_material_arrivals"] == rev_before

    changed = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": req["row_key"],
                    "material_ref": req["material_ref"],
                    "required_quantity": req["required_quantity"],
                    "available_quantity": req["available_quantity"],
                    "operation_ref": req["operation_ref"],
                    "arrivals": [
                        {"arrival_date": "2026-09-12", "quantity": 3},
                        {"arrival_date": "2026-09-12", "quantity": 2},
                    ],
                }
            ],
        },
        context=det["write_context"],
        key="arrivals-multiset-changed-03",
        ref=batch_ref,
    )
    assert changed.status_code == 200 and changed.get_json()["result"] == "committed", changed.get_json()
    assert read_source_revisions(conn, ("batch_material_arrivals",))["batch_material_arrivals"] > rev_before


def test_batch_materials_update_rejects_stale_unit_and_invalid_unit_type(batch_client):
    """M1：materials_update 携带已过时的 unit 必须拒收 409 stale_write，非法 unit 类型拒收 422 invalid_input。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active', unit='件' WHERE material_id='MAT1'")
    conn.commit()
    batch_ref = ref_for(client, "batch", "FREE-001")
    mat_ref = ref_for(client, "material", "MAT1")

    # 1. 携带与当前一致的 unit（含首尾空白规整）正常提交。
    created = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": mat_ref,
                    "unit": " 件 ",
                    "required_quantity": 5,
                    "available_quantity": 2,
                    "operation_ref": None,
                }
            ],
        },
        key="m1-unit-create-01",
        ref=batch_ref,
    )
    assert created.status_code == 200, created.get_json()

    # 2. 物料计量单位更新后，即便写票已刷新，提交旧 unit 仍由 _material_row 拒收 409 stale_write。
    conn.execute("UPDATE Materials SET unit='千克' WHERE material_id='MAT1'")
    conn.commit()
    det = detail(client, batch_ref)["data"]
    req = det["materials"]["requirements"][0]
    assert req["unit"] == "千克"
    stale_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": req["row_key"],
                    "material_ref": req["material_ref"],
                    "unit": "件",
                    "required_quantity": 6,
                    "available_quantity": 2,
                    "operation_ref": req["operation_ref"],
                }
            ],
        },
        context=det["write_context"],
        key="m1-unit-stale-02",
        ref=batch_ref,
    )
    assert_error(stale_resp, "stale_write", 409)
    assert "物料计量单位已变化" in stale_resp.get_json()["error"]["message"]

    # 3. 非法类型的 unit 在输入归一化边界拒绝 422 并指向 rows.0.unit。
    bad_unit = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": req["row_key"],
                    "material_ref": req["material_ref"],
                    "unit": 123,
                    "required_quantity": 6,
                    "available_quantity": 2,
                    "operation_ref": req["operation_ref"],
                }
            ],
        },
        context=det["write_context"],
        key="m1-unit-bad-type-03",
        ref=batch_ref,
    )
    assert_error(bad_unit, "invalid_input", 422)
    assert bad_unit.get_json()["error"]["fields"][0]["path"] == "rows.0.unit"


def test_overwrite_import_tells_the_written_ready_mark_apart_from_what_the_page_will_show(batch_client):
    """覆盖导入改数量：预检行分开给“写入的维护齐套标记”和“确认后详情与列表显示的有效齐套”。有物料需求的批次改量后物料行
    待复核，页面显示待核对（null）；没有物料需求的批次有效齐套就是维护标记；只改备注不涉及齐套，给 null。"""
    from io import BytesIO

    from core.services.workbench.batch.file_codec import write_batch_file

    client, conn = batch_client, batch_client.batch_conn

    def overwrite(rows):
        response = client.post(BASE + "/import-preview", data={
            "mode": "overwrite", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "file": (BytesIO(write_batch_file(rows)), "batches.xlsx")}, content_type="multipart/form-data")
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]

    plain = overwrite([["FREE-001", None, None, 7, None, None, None, None, None]])
    assert plain["rows"][0]["readiness"] == {"ready_status": "no", "display_ready_status": "no",
                                             "material_review_required": False}

    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    free_ref = ref_for(client)
    saved = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "required_quantity": 5,
        "available_quantity": 5, "operation_ref": None}]}, key="import-ready-after-mat-01", ref=free_ref)
    assert saved.status_code == 200, saved.get_json()
    assert detail(client, free_ref)["data"]["display_ready_status"] == "yes"

    data = overwrite([["FREE-001", None, None, 7, None, None, "齐套", None, None],
                      ["B1", None, None, None, None, None, None, None, "only-remark"]])
    changed, remark_only = data["rows"]
    assert changed["input"]["fields"] == {"quantity": 7, "ready_status": "no"}
    assert changed["readiness"] == {"ready_status": "no", "display_ready_status": None, "material_review_required": True}
    assert remark_only["action"] == "update" and remark_only["readiness"] is None
    confirmed = client.post(BASE + "/import-confirm", json={"request_key": "import-ready-after-c0001",
        "write_token": data["write_context"]["write_token"], "input": {"preview_ref": data["preview_ref"]}})
    assert confirmed.status_code == 200, confirmed.get_json()
    after = detail(client, free_ref)["data"]
    assert (after["fields"]["ready_status"], after["display_ready_status"]) == ("no", None)


def test_material_quantity_admission_bounds_scale_and_magnitude(batch_client):
    """物料需求与到料数量在唯一录入边界定型：最多 6 位小数且单笔小于 10 亿，超位或超限一律 422 拒收。"""
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    batch_ref = ref_for(client, "batch", "FREE-001")
    mat_ref = ref_for(client, "material", "MAT1")

    ok = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": mat_ref,
                    "required_quantity": 0.833333,
                    "available_quantity": 0.123456,
                    "operation_ref": None,
                    "arrivals": [{"arrival_date": "2026-09-12", "quantity": 0.709877}],
                }
            ],
        },
        key="mat-qty-admit-ok-0001",
        ref=batch_ref,
    )
    assert ok.status_code == 200, ok.get_json()
    det = detail(client, batch_ref)["data"]
    req = det["materials"]["requirements"][0]
    assert (req["required_quantity"], req["available_quantity"], req["arrivals"][0]["quantity"]) == (
        0.833333,
        0.123456,
        0.709877,
    )

    bad_cases = (
        ({"required_quantity": 0.1234567}, "rows.0.required_quantity"),
        ({"required_quantity": 0.8333333333333334}, "rows.0.required_quantity"),
        ({"required_quantity": 1000000000}, "rows.0.required_quantity"),
        ({"available_quantity": 0.1234567}, "rows.0.available_quantity"),
        ({"available_quantity": 1000000000}, "rows.0.available_quantity"),
        ({"arrivals": [{"arrival_date": "2026-09-12", "quantity": 0.1234567}]}, "rows.0.arrivals.0.quantity"),
        ({"arrivals": [{"arrival_date": "2026-09-12", "quantity": 1000000000}]}, "rows.0.arrivals.0.quantity"),
    )
    for index, (override, expected_path) in enumerate(bad_cases):
        row = {
            "row_key": req["row_key"],
            "material_ref": mat_ref,
            "required_quantity": 1,
            "available_quantity": 0.5,
            "operation_ref": None,
            "arrivals": [{"arrival_date": "2026-09-12", "quantity": 0.5}],
            **override,
        }
        resp = post(
            client,
            "materials_update",
            {"removed_keys": [], "rows": [row]},
            context=det["write_context"],
            key=f"mat-qty-admit-bad-{index:02d}",
            ref=batch_ref,
        )
        err = assert_error(resp, "invalid_input", 422)["error"]
        assert err["fields"][0]["path"] == expected_path
        assert "物料数量最多保留 6 位小数，且单笔小于 10 亿。" in err["fields"][0]["message"]


#: 夹具批次 FREE-001（5 件）唯一一道自制工序的总工时上限：换型 0、单件 50000 小时时 5 件恰好 250000 小时。
_TURNING_OVER = "第 1 道（turning）的总工时（换型工时 + 单件工时 × 数量）超过 250000 小时，请核对工时或数量。"


def _edit_hours(client, key, **fields):
    operation_ref = detail(client)["data"]["operations"][0]["ref"]
    return post(client, "operation_update", {"operation_ref": operation_ref, "fields": fields}, key=key)


def _field_errors(response):
    return [(item["path"], item["message"]) for item in assert_error(response, "invalid_input", 422)["error"]["fields"]]


def test_operation_hours_edit_is_bounded_by_the_total_over_the_batch_quantity(batch_client):
    """FREE-001 是 5 件：换型还没填时单件填 50000 小时照存（工时不全不核总量）；换型填 1 小时总工时超出上限，按换型拒收；
    换型填 0 恰好 250000 小时可以保存；再把单件改成 50001 小时超出上限，按单件拒收，连同换型一起改时也按单件拒收。
    拒收时库里不变。"""
    client, conn = batch_client, batch_client.batch_conn
    assert _edit_hours(client, "demand-edit-unit-00001", unit_hours=50000).get_json()["result"] == "committed"
    before = stored_state(conn)
    over = "这道工序的总工时（换型工时 + 单件工时 × 数量）超过 250000 小时，请核对工时或数量。"
    assert _field_errors(_edit_hours(client, "demand-edit-setup-0001", setup_hours=1)) == [("fields.setup_hours", over)]
    assert stored_state(conn) == before
    assert _edit_hours(client, "demand-edit-setup-0002", setup_hours=0).get_json()["result"] == "committed"
    before = stored_state(conn)
    assert _field_errors(_edit_hours(client, "demand-edit-unit-00002", unit_hours=50001)) == [("fields.unit_hours", over)]
    assert _field_errors(_edit_hours(client, "demand-edit-both-00001", setup_hours=1, unit_hours=50001)) == [
        ("fields.unit_hours", over)]
    assert stored_state(conn) == before


def test_quantity_change_over_the_operation_work_limit_is_refused_in_form_and_import(batch_client):
    """FREE-001 这道工序换型 0、单件 50000 小时，5 件恰好在上限：表单改成 6 件按数量拒收；覆盖导入改成 6 件那行拒收，
    行错误点名批次号、数量与超限的工序，不签确认票；改成 4 件照常保存。"""
    client, conn = batch_client, batch_client.batch_conn
    assert _edit_hours(client, "demand-qty-hours-00001", setup_hours=0, unit_hours=50000).get_json()["result"] == "committed"
    before = stored_state(conn)
    refused = post(client, "update", {"fields": {"quantity": 6}}, key="demand-qty-form-000001")
    assert _field_errors(refused) == [("fields.quantity", _TURNING_OVER)]
    assert stored_state(conn) == before

    content = write_batch_file([["FREE-001", None, "P1", 6, "", "普通", "", "", "keep-hidden", "未开工", "齐套"]])
    preview = client.post(BASE + "/import-preview", data={
        "mode": "overwrite", "scope": "{}", "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "file": (BytesIO(content), "batches.xlsx")}, content_type="multipart/form-data").get_json()["data"]
    assert [(row["action"], row["errors"]) for row in preview["rows"]] == [
        ("rejected", ["批次“FREE-001”的数量 6 件：" + _TURNING_OVER])]
    assert preview["can_confirm"] is False

    assert post(client, "update", {"fields": {"quantity": 4}}, key="demand-qty-form-000002").get_json()["result"] == "committed"
