"""Batch reads admit their subject first: an operation's membership before any catalog, an upload's read ticket
before its file."""

from io import BytesIO

from core.services.workbench.batch.file_codec import write_batch_file
from core.services.workbench.batch.files import WorkbenchBatchFileService
from tests.workbench.batch_support import BASE, assert_error, batch_database, delete_batches, detail, list_data, ref_for
from tests.workbench.identity_metadata_support import insert_row

_batch_fixture = batch_database

_CATALOG_TABLES = ("Parts", "Machines", "Operators", "Suppliers", "OperatorMachine", "MachineOpTypes", "OperatorSkill",
                   "WorkbenchSupplierOpTypes", "WorkbenchOperatorProfiles")


def _traced_get(client, path, query):
    trace = []
    client.batch_conn.set_trace_callback(trace.append)
    try:
        response = client.get(path, query_string=query)
    finally:
        client.batch_conn.set_trace_callback(None)
    return response, [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]


def _reads_catalog(sql):
    return any('"' + table + '"' in sql for table in _CATALOG_TABLES)


def test_operation_choices_admit_membership_by_one_point_lookup_before_any_catalog(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    insert_row(conn, "Batches", dict(batch_id="FREE-002", part_no="P1", quantity=3, part_name="other", priority="normal",
                                     ready_status="no", remark=None))
    insert_row(conn, "BatchOperations", dict(op_code="FREE-002_01", batch_id="FREE-002", seq=1, op_type_id="OT1",
                                             op_type_name="turning", source="internal", setup_hours=None, unit_hours=0))
    conn.commit()
    own_ref, other_ref = ref_for(client), ref_for(client, key="FREE-002")
    own_operation = detail(client, own_ref)["data"]["operations"][0]["ref"]
    other_operation = detail(client, other_ref)["data"]["operations"][0]["ref"]
    # 另一个批次的工序、不是批次的编号、已删除的批次：都只走一次归属点查就 404，不碰任何资源目录。
    rejected = [{"batch_ref": own_ref, "operation_ref": other_operation},
                {"batch_ref": ref_for(client, "part", "P1"), "operation_ref": own_operation}]
    for query in rejected:
        response, reads = _traced_get(client, BASE + "/choices", query)
        assert_error(response, "entity_not_found", 404)
        assert len(reads) == 1 and not _reads_catalog(reads[0]), reads
    deleted = delete_batches(client, [other_ref], key="batch-delete-request-0001")
    assert deleted.status_code == 200, deleted.get_json()
    response, reads = _traced_get(client, BASE + "/choices", {"batch_ref": other_ref, "operation_ref": other_operation})
    assert_error(response, "entity_not_found", 404)
    assert len(reads) == 1 and not _reads_catalog(reads[0]), reads
    # 归属成立时先点查、再读目录；响应仍是建批目录加逐项适用性。
    response, reads = _traced_get(client, BASE + "/choices", {"batch_ref": own_ref, "operation_ref": own_operation})
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert set(data) == {"parts", "machines", "operators", "suppliers", "authorizations"}
    assert all("eligible" in row and "unavailable_reason" in row for name in ("machines", "operators", "suppliers")
               for row in data[name])
    assert not _reads_catalog(reads[0]) and all(_reads_catalog(sql) or '"WorkbenchEntityRefs"' in sql for sql in reads[1:])
    assert not any('"OpTypes"' in sql for sql in reads), reads
    # 建批目录（无参 /choices）同样不扫 OpTypes，且 choice_tables 在 SQL 层用 active = 1 排除墓碑。
    conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-TOMB', 'Tombstone')")
    conn.execute("DELETE FROM Parts WHERE part_no = 'P-TOMB'")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchEntityRefs WHERE active = 0").fetchone()[0] >= 1
    cat_resp, cat_reads = _traced_get(client, BASE + "/choices", {})
    assert cat_resp.status_code == 200, cat_resp.get_json()
    assert not any('"OpTypes"' in sql for sql in cat_reads), cat_reads
    entity_ref_reads = [sql for sql in cat_reads if '"WorkbenchEntityRefs"' in sql]
    assert len(entity_ref_reads) == 4 and all('CROSS JOIN "WorkbenchEntityRefs"' in sql and "r.active = 1" in sql for sql in entity_ref_reads), entity_ref_reads
    from data.repositories.workbench_batch_choice_repo import WorkbenchBatchChoiceRepository
    choice_tables = WorkbenchBatchChoiceRepository(conn).choice_tables()
    assert "WorkbenchEntityRefs" not in choice_tables
    assert all("ref" in row for table in ("Parts", "Machines", "Operators", "Suppliers") for row in choice_tables[table])
    assert all(row["part_no"] != "P-TOMB" for row in choice_tables["Parts"])
    choice_plan = [
        row[3]
        for row in conn.execute(
            'EXPLAIN QUERY PLAN SELECT bo.source, bo.op_type_id '
            'FROM "WorkbenchPlanSourceRefs" o '
            'CROSS JOIN "BatchOperations" bo ON bo.id = CAST(o.source_key AS INTEGER) '
            'CROSS JOIN "WorkbenchEntityRefs" b '
            "ON b.kind = 'batch' AND b.active = 1 AND b.entity_key = bo.batch_id "
            "WHERE o.ref = ? AND o.active = 1 AND b.ref = ?",
            (own_operation, own_ref),
        ).fetchall()
    ]
    assert any("sqlite_autoindex_WorkbenchPlanSourceRefs_1 (ref=?)" in step for step in choice_plan), choice_plan
    assert any("BatchOperations AS bo USING INTEGER PRIMARY KEY (rowid=?)" in step for step in choice_plan), choice_plan
    assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in choice_plan), choice_plan
    assert not any("idx_batch_operations_batch" in step or "SCAN " in step for step in choice_plan), choice_plan


def _upload(client, snapshot_ref, content, scope="{}"):
    return client.post(BASE + "/import-preview", data={
        "mode": "append", "scope": scope, "snapshot_ref": snapshot_ref, "file": (BytesIO(content), "batches.xlsx"),
    }, content_type="multipart/form-data")


def test_import_preview_admits_its_read_ticket_before_parsing_the_file(batch_client, monkeypatch):
    client, conn = batch_client, batch_client.batch_conn
    content = write_batch_file([["NEW-001", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"]])
    parsed, original_read = [], WorkbenchBatchFileService.read

    def read(data, mode):
        parsed.append(mode)
        return original_read(data, mode)

    monkeypatch.setattr(WorkbenchBatchFileService, "read", staticmethod(read))
    ticket = list_data(client)["meta"]["snapshot_ref"]
    filtered_ticket = list_data(client, query="FREE")["meta"]["snapshot_ref"]
    # 伪造、带空格或别的列表范围签的票：当场 409，文件没被解析。
    for bad in ("x" * 32, " " + ticket, filtered_ticket):
        assert_error(_upload(client, bad, content), "snapshot_stale", 409)
    assert parsed == []
    accepted = _upload(client, ticket, content)
    assert accepted.status_code == 200, accepted.get_json()
    assert parsed == ["append"] and accepted.get_json()["data"]["can_confirm"] is True
    # 票本身有效但资料已变：轻量来源修订指纹核对在读文件前当场 409，上传文件一字不读。
    conn.execute("UPDATE Batches SET remark='changed-after-ticket' WHERE batch_id='FREE-001'")
    conn.commit()
    assert_error(_upload(client, ticket, content), "snapshot_stale", 409)
    assert parsed == ["append"]
    # 解析期间发生并发变更：读快照内的二次核对仍以 409 拦下。
    fresh_ticket = list_data(client)["meta"]["snapshot_ref"]

    def read_with_concurrent_change(data, mode):
        parsed.append(mode)
        result = original_read(data, mode)
        conn.execute("UPDATE Batches SET remark='changed-during-parse' WHERE batch_id='FREE-001'")
        conn.commit()
        return result

    monkeypatch.setattr(WorkbenchBatchFileService, "read", staticmethod(read_with_concurrent_change))
    assert_error(_upload(client, fresh_ticket, content), "snapshot_stale", 409)
    assert parsed == ["append", "append"]


def test_batch_detail_prevalidates_ref_and_issues_zero_orphan_tokens_on_missing_first_read(batch_client):
    """R3-MIN-3：详情入口前置验 public_ref；带 snapshot_ref 续读保 409 优先；无 snapshot_ref 首读先确认活跃批次存在再签票，404 零孤儿票。"""
    client, conn = batch_client, batch_client.batch_conn
    insert_row(conn, "Batches", dict(batch_id="DEL-DET-01", part_no="P1", quantity=2, part_name="to-delete",
                                     priority="normal", ready_status="yes", remark=None))
    conn.commit()
    own_ref = ref_for(client)
    del_ref = ref_for(client, key="DEL-DET-01")

    def _read_token_count() -> int:
        reg = client.application.extensions.get("aps_public_opaque_tokens", {})
        return len(reg.get("workbench-read-v1", {}).get("tokens", ()))

    # 1) 非法 ref 在触库与签票前直接 400 invalid_input。
    before_bad = _read_token_count()
    bad_resp, bad_reads = _traced_get(client, BASE + "/not-a-valid-ref", {})
    assert_error(bad_resp, "invalid_input", 400)
    assert bad_reads == [] and _read_token_count() == before_bad

    # 2) 活跃批次无票首读签 1 张读票；持该票续读复用同一张票。
    first_resp = client.get(BASE + "/" + own_ref)
    assert first_resp.status_code == 200, first_resp.get_json()
    own_token = first_resp.get_json()["meta"]["snapshot_ref"]
    after_own = _read_token_count()
    assert after_own == before_bad + 1
    cont_resp = client.get(BASE + "/" + own_ref, query_string={"snapshot_ref": own_token})
    assert cont_resp.status_code == 200 and cont_resp.get_json()["meta"]["snapshot_ref"] == own_token
    assert _read_token_count() == after_own

    # 3) 先拿到待删批次读票再删除批次：带旧票或空串 snapshot_ref 续读在触业务表前返回 409 snapshot_stale；无票首读返回 404 且零孤儿票。
    del_first = client.get(BASE + "/" + del_ref)
    assert del_first.status_code == 200
    old_del_token = del_first.get_json()["meta"]["snapshot_ref"]
    deleted = delete_batches(client, [del_ref], key="detail-orphan-ticket-del-01")
    assert deleted.status_code == 200, deleted.get_json()

    tokens_after_delete = _read_token_count()
    for stale_arg in (old_del_token, ""):
        stale_resp, stale_reads = _traced_get(client, BASE + "/" + del_ref, {"snapshot_ref": stale_arg})
        assert_error(stale_resp, "snapshot_stale", 409)
        assert not any('"Batches"' in sql or '"BatchOperations"' in sql for sql in stale_reads), stale_reads
        assert _read_token_count() == tokens_after_delete

    for missing_ref in (del_ref, "f" * len(del_ref)):
        miss_resp, _miss_reads = _traced_get(client, BASE + "/" + missing_ref, {})
        assert_error(miss_resp, "entity_not_found", 404)
        assert _read_token_count() == tokens_after_delete


def test_filtered_export_preview_checks_count_before_fetching_or_sorting(batch_client, monkeypatch):
    """R3-MIN-4a：筛选导出预检纯一阶段先 COUNT(*) 判 > MAX_ROWS（零明细拉取、零排序，且 > MAX_WINDOW_BATCHES 仍报导出上限），二阶段过滤后排序前判超限。"""
    from core.services.workbench.batch import queries as batch_queries_mod
    from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository
    from web.routes.workbench import batch_files as batch_files_route

    client, conn = batch_client, batch_client.batch_conn
    for idx, (prio, due) in enumerate(
        (("urgent", "2026-10-12"), ("normal", "2026-10-18"), ("critical", "2026-10-14"), ("normal", "2026-10-25")),
        start=1,
    ):
        insert_row(conn, "Batches", dict(batch_id=f"EXP-0{idx}", part_no="P1", quantity=5, part_name="exp",
                                         priority=prio, due_date=due, ready_status="no", remark=None))
    conn.execute("INSERT INTO Materials(material_id, name, unit, status) VALUES ('MAT-EXP', 'Bar', '件', 'active')")
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id, material_id, required_qty, available_qty, ready_status) "
        "VALUES ('EXP-04', 'MAT-EXP', 5, 0, 'no')"
    )
    conn.commit()

    unfiltered_snap = list_data(client, sort="due_date", direction="asc")["meta"]["snapshot_ref"]
    stage2_snap = list_data(client, ready_status="no", sort="due_date", direction="asc")["meta"]["snapshot_ref"]

    # 1) 纯一阶段超过 MAX_ROWS（同时压低 MAX_WINDOW_BATCHES 验证 >20000 时仍报导出 5000 上限文案）：只跑 COUNT(*)，零候选拉取、零排序、零签导出票。
    with monkeypatch.context() as mp:
        mp.setattr(batch_files_route, "MAX_ROWS", 3)
        mp.setattr(batch_queries_mod, "MAX_WINDOW_BATCHES", 2)
        mp.setattr(
            WorkbenchBatchListRepository,
            "query_candidates_stage1",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("纯一阶段导出超限不应拉取候选行")),
        )
        mp.setattr(
            batch_queries_mod,
            "_sort_candidates",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("导出超限不应执行候选排序")),
        )
        mp.setattr(
            batch_files_route,
            "save_preview",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("导出超限不应签发导出票")),
        )
        sql_trace = []
        conn.set_trace_callback(sql_trace.append)
        try:
            over1 = client.post(
                BASE + "/export-preview",
                json={"selection": "filtered", "scope": {"sort": "due_date", "direction": "asc", "snapshot_ref": unfiltered_snap}},
            )
        finally:
            conn.set_trace_callback(None)
    assert_error(over1, "invalid_input", 422)
    assert "当前筛选有 6 批，一次最多导出 3 批" in over1.get_json()["error"]["message"]
    assert any("SELECT COUNT(*)" in sql for sql in sql_trace), sql_trace
    assert not any("ORDER BY" in sql for sql in sql_trace), sql_trace

    # 2) 二阶段齐套筛选超过 MAX_ROWS：过滤后、排序前即刻 422 拒绝。
    with monkeypatch.context() as mp2:
        mp2.setattr(batch_files_route, "MAX_ROWS", 1)
        mp2.setattr(
            batch_queries_mod,
            "_sort_candidates",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("二阶段导出超限不应进入 _sort_candidates")),
        )
        mp2.setattr(
            batch_files_route,
            "save_preview",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("二阶段导出超限不应签发导出票")),
        )
        stage2_trace = []
        conn.set_trace_callback(stage2_trace.append)
        try:
            over2 = client.post(
                BASE + "/export-preview",
                json={"selection": "filtered", "scope": {"ready_status": "no", "sort": "due_date", "direction": "asc", "snapshot_ref": stage2_snap}},
            )
        finally:
            conn.set_trace_callback(None)
    assert_error(over2, "invalid_input", 422)
    assert "一次最多导出 1 批" in over2.get_json()["error"]["message"]
    assert not any("ORDER BY bd.batch_id" in sql for sql in stage2_trace), stage2_trace

    # 3) 纯一阶段未超限时：不走 10 列 query_candidates_stage1，也不扫 BatchOperations，只拉有序 batch_ref，顺序与分页一致。
    expected_refs = [row["ref"] for row in list_data(client, sort="due_date", direction="asc", size=20)["data"]["entities"]]
    with monkeypatch.context() as mp_ok:
        mp_ok.setattr(
            WorkbenchBatchListRepository,
            "query_candidates_stage1",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("纯一阶段未超限导出只应拉取有序 batch_ref")),
        )
        ok_trace = []
        conn.set_trace_callback(ok_trace.append)
        try:
            ok_resp = client.post(
                BASE + "/export-preview",
                json={"selection": "filtered", "scope": {"sort": "due_date", "direction": "asc", "snapshot_ref": unfiltered_snap}},
            )
        finally:
            conn.set_trace_callback(None)
    assert ok_resp.status_code == 200, ok_resp.get_json()
    ok_data = ok_resp.get_json()["data"]
    assert ok_data["count"] == len(expected_refs)
    assert any(("SELECT cb.batch_ref" in sql or "SELECT bd.batch_ref" in sql) and "ORDER BY" in sql for sql in ok_trace), ok_trace
    assert not any("BatchOperations" in sql for sql in ok_trace), ok_trace
    dl = client.get(BASE + "/export", query_string={"export_ref": ok_data["export_ref"]})
    assert dl.status_code == 200 and dl.headers["X-Workbench-Row-Count"] == str(len(expected_refs))


def test_batch_selection_and_facets_short_circuit_without_unneeded_scans_or_sorting(batch_client, monkeypatch):
    """R4-MIN-1 + R4-OD-5：全选超限先 COUNT(*) 不拉 10 列候选与排序；非齐套分面脱离 sort=='ready_status' 零物料读取且先判限再排序。"""
    from core.services.workbench.batch import queries as batch_queries_mod
    from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository

    client, conn = batch_client, batch_client.batch_conn
    snap = list_data(client, sort="ready_status", direction="asc")["meta"]["snapshot_ref"]

    # 1) sort == 'ready_status' 下的 priority 分面：严禁触碰 BatchMaterials / BatchOperations，且走 DISTINCT LIMIT 下推。
    facet_sql = []
    conn.set_trace_callback(facet_sql.append)
    try:
        facet_resp = client.post(
            BASE + "/facets",
            json={"field": "priority", "scope": {"sort": "ready_status", "direction": "asc", "snapshot_ref": snap}},
        )
    finally:
        conn.set_trace_callback(None)
    assert facet_resp.status_code == 200, facet_resp.get_json()
    assert not any("BatchMaterials" in sql or "BatchOperations" in sql for sql in facet_sql), facet_sql
    assert any("SELECT DISTINCT cb.priority AS val FROM candidate_batches cb LIMIT 5001" in sql for sql in facet_sql), facet_sql

    # 2) 纯 SQL 全选超限：仅执行 candidate_batches COUNT(*)，零候选拉取、零 BatchOperations 扫描、零排序。
    plain_snap = list_data(client, sort="due_date", direction="asc")["meta"]["snapshot_ref"]
    with monkeypatch.context() as mp_sel:
        mp_sel.setattr(batch_queries_mod, "MAX_WINDOW_BATCHES", 1)
        mp_sel.setattr(
            WorkbenchBatchListRepository,
            "query_candidates_stage1",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("纯 SQL 全选超限不应拉取 10 列候选")),
        )
        mp_sel.setattr(
            batch_queries_mod,
            "_sort_candidates",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("全选超限不应排序")),
        )
        sel_sql = []
        conn.set_trace_callback(sel_sql.append)
        try:
            sel_over = client.post(
                BASE + "/selection",
                json={"sort": "due_date", "direction": "asc", "snapshot_ref": plain_snap},
            )
        finally:
            conn.set_trace_callback(None)
    assert_error(sel_over, "invalid_input", 422)
    assert not any("BatchOperations" in sql or "ORDER BY" in sql for sql in sel_sql), sel_sql


