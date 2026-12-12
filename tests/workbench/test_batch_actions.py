"""批次批量动作：批量修改、复制与删除的预览与确认，预览后漂移与注入第二次写入的回滚，批量与导入先备齐全部改动再写，
删除只经批量入口，坏写票不跑领域查询。"""

from datetime import date

from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    confirm,
    detail,
    list_data,
    post,
    preview,
    ref_for,
    state,
)

_batch_fixture = batch_database


def test_bulk_modify_copy_delete_actual_records_atomic(batch_client):
    client = batch_client
    before = state(client)
    p = preview(client, patch={"priority": "urgent", "remark": "bulk"})
    assert state(client) == before and p["count"] == 1
    assert confirm(client, p).status_code == 200
    assert detail(client)["data"]["fields"]["remark"] == "bulk"
    p = preview(client, "copy")
    assert p["rows"][0]["after"]["business_code"] == "FREE-002"
    response = confirm(client, p, key="batch-copy-confirm-0001")
    assert response.status_code == 200, response.get_json()
    created = response.get_json()["data"]["items"][0]["entity_ref"]
    p_skip_occupied = preview(client, "copy", [ref_for(client)])
    assert p_skip_occupied["rows"][0]["after"]["business_code"] == "FREE-003"
    row = detail(client, created)["data"]
    assert row["status"] == "pending" and not row["all_operations_complete"]
    assert row["operations"][0]["setup_hours"] is None and row["operations"][0]["unit_hours"] == 0
    assert row["operations"][0]["ref"] != detail(client)["data"]["operations"][0]["ref"]
    p = preview(client, "delete", [created])
    assert confirm(client, p, key="batch-delete-confirm-01").status_code == 200
    assert_error(client.get(BASE + "/" + created), "entity_not_found")


def test_preview_drift_and_injected_second_write_rollback(batch_client, monkeypatch):
    from data.repositories.batch_repo import BatchRepository

    client = batch_client
    p = preview(client, patch={"remark": "x"})
    client.batch_conn.execute("UPDATE Parts SET remark='concurrent'")
    client.batch_conn.commit()
    before = state(client)
    assert_error(confirm(client, p), "stale_write")
    assert state(client) == before
    p = preview(client, refs=[ref_for(client), ref_for(client, key="B1")], patch={"remark": "x"})
    original, calls = BatchRepository.update, []

    def fail_second(svc, *args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("fixture second-row failure")
        return original(svc, *args, **kwargs)

    monkeypatch.setattr(BatchRepository, "update", fail_second)
    before = state(client)
    not_saved = confirm(client, p).get_json()
    assert not_saved["committed"] is False and not_saved["error"]["code"] == "storage_failure"
    assert len(calls) == 2 and state(client) == before

    # 到料日也会改变有效齐套筛选；午夜前后的 60 秒仍在 900 秒口令有效期内。
    from datetime import datetime

    from core.services.workbench.batch.queries import WorkbenchBatchQueryService
    from web import public_token_registry
    from web.runtime_host import install_wall_clock

    monkeypatch.setattr(BatchRepository, "update", original)
    clock = [datetime(2026, 10, 7, 23, 59, 30)]
    install_wall_clock(client.application, lambda: clock[0])
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0].timestamp())
    client.batch_conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    client.batch_conn.commit()
    response = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "required_quantity": 10,
        "available_quantity": 0, "operation_ref": None, "arrivals": [{"arrival_date": "2026-10-08", "quantity": 10}]}]},
        key="batch-midnight-material-001")
    assert response.status_code == 200, response.get_json()
    listed = list_data(client, query="FREE-001", ready_status="no")
    scope = {"query": "FREE-001", "ready_status": "no", "snapshot_ref": listed["meta"]["snapshot_ref"]}
    assert listed["data"]["page"]["total"] == 1 and listed["meta"]["as_of"] == "2026-10-07T23:59:30"
    exported = client.post(BASE + "/export-preview", json={"selection": "filtered", "scope": scope}).get_json()
    assert exported["data"]["count"] == 1
    before = state(client)
    changes = client.batch_conn.total_changes
    reader = WorkbenchBatchQueryService(client.batch_conn, as_of=clock[0])
    target_ref = ref_for(client)
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=target_ref) as old_scope:
        old_fingerprint = old_scope.fingerprint()
        old = reader.detail(old_scope, target_ref)
        clock[0] = datetime(2026, 10, 8, 0, 0, 30)
        pinned = reader.detail(old_scope, target_ref)
        assert old_scope.fingerprint() == old_fingerprint
        assert old["display_ready_status"] == pinned["display_ready_status"] == pinned["materials"]["display_status"] == "no"
    # A read after midnight is a new request: its reader counts arrivals up to the new day.
    reader = WorkbenchBatchQueryService(client.batch_conn, as_of=clock[0])
    with reader.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=target_ref) as new_scope:
        new_fingerprint = new_scope.fingerprint()
        current = reader.detail(new_scope, target_ref)
        assert new_fingerprint != old_fingerprint
        assert current["display_ready_status"] == current["materials"]["display_status"] == "yes"
    from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
    from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository
    from data.repositories.workbench_batch_single_repo import WorkbenchSingleBatchRepository
    stale_table_reads = []
    with monkeypatch.context() as stale_patch:
        stale_patch.setattr(WorkbenchBatchClosureRepository, "whole_tables", lambda _repo: stale_table_reads.append("whole"))
        stale_patch.setattr(WorkbenchSingleBatchRepository, "single_batch_tables", lambda *_a, **_kw: stale_table_reads.append("single"))
        stale_patch.setattr(WorkbenchBatchClosureRepository, "closure_batch_tables", lambda *_a, **_kw: stale_table_reads.append("closure"))
        stale_patch.setattr(WorkbenchBatchListRepository, "export_tables", lambda *_a, **_kw: stale_table_reads.append("export"))
        stale_patch.setattr(WorkbenchBatchListRepository, "query_page_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_page"))
        stale_patch.setattr(WorkbenchBatchListRepository, "query_candidates_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_candidates"))
        stale_patch.setattr(WorkbenchBatchListRepository, "count_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_count"))
        stale_patch.setattr(WorkbenchBatchListRepository, "query_export_refs_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_export_refs"))
        assert_error(client.get(BASE, query_string=scope), "snapshot_stale", 409)
        assert_error(client.post(BASE + "/selection", json=scope), "snapshot_stale", 409)
        assert_error(client.post(BASE + "/export-preview", json={"selection": "filtered", "scope": scope}), "snapshot_stale", 409)
        assert_error(client.get(BASE + "/export", query_string={"export_ref": exported["data"]["export_ref"]}), "snapshot_stale", 409)
    assert stale_table_reads == []
    fresh = list_data(client, query="FREE-001", ready_status="yes")
    assert fresh["data"]["page"]["total"] == 1 and fresh["meta"]["as_of"] == "2026-10-08T00:00:30"
    assert state(client) == before and client.batch_conn.total_changes == changes


def test_bulk_and_import_prepare_all_changes_before_writing(batch_client, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.bulk import WorkbenchBatchBulkService
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope
    from data.repositories.batch_repo import BatchRepository
    from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
    from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository

    client, conn = batch_client, batch_client.batch_conn
    assert not hasattr(WorkbenchBatchEntryRepository, 'entity_tables')
    original_read, original_update = WorkbenchBatchClosureRepository.whole_tables, BatchRepository.update
    original_scoped_entity_read = WorkbenchBatchEntryRepository.scoped_entity_tables
    reads, scoped_entity_reads, writes = [], [], []

    def capture(repo):
        assert not writes
        reads.append(True)
        return original_read(repo)

    def capture_scoped_entities(repo, target_refs):
        assert not writes
        scoped_entity_reads.append(tuple(target_refs))
        return original_scoped_entity_read(repo, target_refs)

    def update(repo, code, changes):
        writes.append(code)
        return original_update(repo, code, changes)

    monkeypatch.setattr(WorkbenchBatchClosureRepository, 'whole_tables', capture)
    monkeypatch.setattr(WorkbenchBatchEntryRepository, 'scoped_entity_tables', capture_scoped_entities)
    monkeypatch.setattr(BatchRepository, 'update', update)
    refs = [ref_for(client), ref_for(client, key='B1')]
    reader = BatchFacts(conn, material_day=date.today().isoformat())
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(reader, command=True, mode='batch_closure', target_refs=tuple(sorted(refs)))
        try:
            result = WorkbenchBatchBulkService(conn).apply_normalized(
                scope, {'action': 'update', 'refs': sorted(refs), 'patch': {'remark': 'prepared-bulk'}})
        finally:
            scope.clear()
    assert (
        result.result == 'committed'
        and len(reads) == 0
        and len(scoped_entity_reads) == 1
        and set(writes) == {'FREE-001', 'B1'}
    )
    reads.clear()
    scoped_entity_reads.clear()
    writes.clear()
    document = {'operation': 'batch.import_confirm', 'can_confirm': True, 'deleted': [], 'mode': 'overwrite', 'warnings': [],
                'rows': [{'action': 'update', 'entity_ref': ref, 'input': {'fields': {'remark': 'prepared-import'}}} for ref in refs]}
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(reader, command=True, mode='import_apply')
        try:
            result = WorkbenchBatchFileService(conn).apply(scope, document)
        finally:
            scope.clear()
    assert result.result == 'committed' and len(reads) == 0 and set(writes) == {'FREE-001', 'B1'}
    reads.clear()
    scoped_entity_reads.clear()
    writes.clear()
    single_resp = post(client, 'update', {'fields': {'remark': 'single-instance-direct'}}, key='single-no-entity-tables-01')
    assert single_resp.status_code == 200 and single_resp.get_json()['result'] == 'committed'
    assert reads == [] and scoped_entity_reads == [] and writes == ['FREE-001']
    listed_ctx = list_data(client)['data']['create_context']
    create_resp = client.post(BASE + '/create', json=body(listed_ctx, {
        'business_code': 'DIRECT-CREATE-01',
        'part_ref': ref_for(client, 'part', 'P1'),
        'fields': {'quantity': 3, 'due_date': '2026-10-20', 'priority': 'normal',
                   'ready_status': 'yes', 'ready_date': None, 'remark': None},
    }, 'single-create-no-entity-tables-01'))
    assert create_resp.status_code == 200 and create_resp.get_json()['result'] == 'committed'
    assert reads == [] and scoped_entity_reads == []


#: 只有详情发布的动作：列表行判不出工艺模板是否齐全，也读不到“父批也是子批”。
_DETAIL_ONLY_ACTIONS = ("batch.sync_confirm", "batch.split_confirm", "batch.unsplit_confirm")


def assert_row_policy(client, detail_entity):
    """列表行不发布只有详情判得出的动作（能力与阻断原因都不带），其余各项与详情同一份。"""
    detail_context = detail_entity["write_context"]
    row = next(item for item in list_data(client, query=detail_entity["business_code"])["data"]["entities"]
               if item["ref"] == detail_entity["ref"])
    context = row["write_context"]
    assert set(context) == {"capabilities", "blocked_reasons"}
    assert context["capabilities"] == {action: allowed for action, allowed in detail_context["capabilities"].items()
                                       if action not in _DETAIL_ONLY_ACTIONS}
    assert context["blocked_reasons"] == [item for item in detail_context["blocked_reasons"]
                                          if item["action"] not in _DETAIL_ONLY_ACTIONS]


def test_delete_only_through_bulk_with_minimal_closure_isolation_replay_and_protection_priority(
    batch_client, monkeypatch
):
    import time

    from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
    from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository
    from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository
    from tests.workbench.identity_metadata_support import insert_row
    from web import public_token_registry

    client, conn = batch_client, batch_client.batch_conn
    for code in ("DEL-BULK", "UNRELATED-HEAVY"):
        insert_row(
            conn,
            "Batches",
            dict(
                batch_id=code,
                part_no="P1",
                part_name="part",
                quantity=4,
                due_date="2026-10-20",
                priority="normal",
                ready_status="yes",
                ready_date=None,
                remark=None,
            ),
        )
    conn.commit()
    bulk_ref = ref_for(client, key="DEL-BULK")

    # 1) 删除只走批量预览与确认：单删路由已退役，详情仍发布删除能力。
    bulk_det = detail(client, bulk_ref)["data"]
    assert bulk_det["write_context"]["capabilities"]["batch.delete"] is True
    retired = client.post(BASE + "/" + bulk_ref + "/delete", json=body(bulk_det["write_context"], {}, "single-delete-route-0001"))
    assert retired.status_code == 404
    assert detail(client, bulk_ref)["data"]["business_code"] == "DEL-BULK"

    # 2) Selected export + bulk-preview(delete) + bulk-confirm(delete) use scoped queries without scanning unrelated batches.
    snap_ref = list_data(client, query="DEL-BULK")["meta"]["snapshot_ref"]
    batch_ref_calls = []
    scoped_calls = []
    export_calls = []
    original_scoped_batch_refs = WorkbenchBatchListRepository.scoped_batch_refs
    original_closure = WorkbenchBatchClosureRepository.closure_batch_tables
    original_export = WorkbenchBatchListRepository.export_tables

    def record_scoped_batch_refs(repo, target_refs):
        tables = original_scoped_batch_refs(repo, target_refs)
        batch_ref_calls.append([row["entity_key"] for row in tables["WorkbenchEntityRefs"] if row["active"]])
        return tables

    def record_closure(repo, target_refs, *, include_batch_codes=False):
        tables = original_closure(repo, target_refs, include_batch_codes=include_batch_codes)
        scoped_calls.append([row["batch_id"] for row in tables["Batches"]])
        return tables

    def record_export(repo, target_refs):
        tables = original_export(repo, target_refs)
        export_calls.append([row["batch_id"] for row in tables["Batches"]])
        return tables

    now = [time.time()]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: now[0])
    with monkeypatch.context() as closure_guard:
        closure_guard.setattr(
            WorkbenchBatchClosureRepository,
            "whole_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("whole_tables forbidden on scoped delete/export")),
        )
        closure_guard.setattr(
            WorkbenchBatchEntryRepository,
            "scoped_entity_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("scoped_entity_tables forbidden on scoped delete/export")),
        )
        closure_guard.setattr(
            WorkbenchBatchListRepository,
            "query_page_stage1",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("query_page_stage1 forbidden on scoped delete/export")),
        )
        closure_guard.setattr(WorkbenchBatchListRepository, "scoped_batch_refs", record_scoped_batch_refs)
        closure_guard.setattr(WorkbenchBatchClosureRepository, "closure_batch_tables", record_closure)
        closure_guard.setattr(WorkbenchBatchListRepository, "export_tables", record_export)

        exp_prev = client.post(
            BASE + "/export-preview",
            json={
                "selection": "selected",
                "scope": {"query": "DEL-BULK", "snapshot_ref": snap_ref},
                "refs": [bulk_ref],
            },
        )
        assert exp_prev.status_code == 200, exp_prev.get_json()
        exp_dl = client.get(BASE + "/export", query_string={"export_ref": exp_prev.get_json()["data"]["export_ref"]})
        assert exp_dl.status_code == 200 and exp_dl.headers["X-Workbench-Row-Count"] == "1"

        bulk_del_prev_resp = client.post(
            BASE + "/bulk-preview",
            json={
                "scope": {"query": "DEL-BULK"},
                "snapshot_ref": snap_ref,
                "input": {"action": "delete", "refs": [bulk_ref], "patch": {}},
            },
        )
        assert bulk_del_prev_resp.status_code == 200, bulk_del_prev_resp.get_json()
        bulk_del_prev = bulk_del_prev_resp.get_json()["data"]
        bulk_del_confirm = confirm(client, bulk_del_prev, key="bulk-delete-closure-replay-01")
        assert bulk_del_confirm.status_code == 200, bulk_del_confirm.get_json()
    # 导出预检只读 WorkbenchEntityRefs（不读 Batches/Parts）；下载按导出自己的读取范围；批量删除预检与确认读完整闭包。
    assert batch_ref_calls == [["DEL-BULK"]]
    assert export_calls == [["DEL-BULK"]]
    assert scoped_calls == [["DEL-BULK"], ["DEL-BULK"]]
    assert all("UNRELATED-HEAVY" not in batch_ids for batch_ids in batch_ref_calls + scoped_calls + export_calls)

    # 3) Idempotent replay in batch_confirm runs BEFORE load_preview expiry check.
    now[0] += 1200
    replayed = confirm(client, bulk_del_prev, key="bulk-delete-closure-replay-01")
    assert replayed.status_code == 200 and replayed.get_json()["replayed"] is True
    expired_new = confirm(client, bulk_del_prev, key="bulk-delete-expired-fresh-01")
    assert_error(expired_new, "stale_write", 409)

    # 4) 删除原因先后（自下而上逐层叠加，上层原因压过下层）：物料需求不拦删除 -> 拆批关系 -> 在当前计划 -> 外协登记；
    #    能力与批量删除预检用同一份文案。每一层都经真实入口造出：物料需求经物料保存，拆批关系经拆批预检与确认，
    #    外协登记登在 FREE-001 补上的第 2 道外协工序上。
    from core.services.workbench.batch.facts import BLOCKER_MESSAGES
    from tests.workbench.batch_split_support import add_external_operation, register_outsourcing, save_materials, split

    target_ref = ref_for(client)
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    external_ref = add_external_operation(conn)

    def assert_delete_blocked(blocker):
        det = detail(client, target_ref)["data"]
        wc = det["write_context"]
        assert wc["capabilities"]["batch.delete"] is False
        assert [r["message"] for r in wc["blocked_reasons"] if r["action"] == "batch.delete"] == [BLOCKER_MESSAGES[blocker]]
        assert_row_policy(client, det)
        snap = list_data(client)["meta"]["snapshot_ref"]
        bulk_rej = client.post(
            BASE + "/bulk-preview",
            json={"scope": {}, "snapshot_ref": snap, "input": {"action": "delete", "refs": [target_ref], "patch": {}}},
        )
        assert assert_error(bulk_rej, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES[blocker]

    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    save_materials(client, target_ref, [{"row_key": None, "material_ref": ref_for(client, "material", "MAT1"),
                                         "required_quantity": 5, "available_quantity": 5, "operation_ref": None,
                                         "arrivals": []}], "delete-layer-material-0001")
    assert detail(client, target_ref)["data"]["write_context"]["capabilities"]["batch.delete"] is True
    assert [item["code"] for item in preview(client, "delete", [target_ref])["warnings"]] == ["deleted_materials_purged"]

    split(client, target_ref, "delete-layer-split-000001", quantity=1)
    assert_delete_blocked("split_source")

    from tests.workbench.plan_catalog_support import insert_schedule_row

    conn.execute("UPDATE BatchOperations SET setup_hours = 0 WHERE id = ?", (op_id,))
    insert_schedule_row(conn, 9, op_id, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    conn.commit()
    assert_delete_blocked("in_plan")

    register_outsourcing(client, "FREE-001", external_ref)
    assert_delete_blocked("outsourcing")


def test_batch_bad_ticket_step0_runs_no_domain_sql_and_in_plan_batch_beats_stale_write(batch_client):
    """第 0 步错票不碰任何批次领域表；批次进了当前正式计划后拿旧版本写票改量时，层 ② 结构门先于层 ③ 核票。"""
    client, conn = batch_client, batch_client.batch_conn
    free_ref = ref_for(client, "batch", "FREE-001")
    det = detail(client, free_ref)["data"]
    stale_ctx = det["write_context"]

    # 1. 第 0 步错票：0 次批次表 SELECT。
    bad_trace = []
    conn.set_trace_callback(bad_trace.append)
    try:
        bad_resp = post(
            client,
            "update",
            {"fields": {"remark": "bad"}},
            context={"write_token": "not-a-valid-write-token"},
            key="batch-step0-bad-ticket-01",
            ref=free_ref,
        )
    finally:
        conn.set_trace_callback(None)
    assert_error(bad_resp, "stale_write", 409)
    assert not any("Batches" in s or "WorkbenchSourceRevisions" in s for s in bad_trace), bad_trace

    # 2. 在 FREE-001 已拿合法写票之后，将其工序排入当前正式计划使其在计划中且事实版本漂移：
    #    锁内层 ② 结构门（require_structure_editable）先于层 ③ 核票（stale_write）拒绝 constraint_conflict。
    from tests.workbench.plan_catalog_support import insert_schedule_row

    free_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001' ORDER BY seq LIMIT 1").fetchone()[0]
    conn.execute("UPDATE BatchOperations SET setup_hours=0.0, unit_hours=0.5 WHERE id=?", (free_op_id,))
    insert_schedule_row(
        conn, 7, free_op_id, "2026-09-10T08:00:00", "2026-09-10T10:00:00", machine_id="M1", operator_id="O1"
    )
    conn.commit()
    qty_resp = post(
        client,
        "update",
        {"fields": {"quantity": 99}},
        context=stale_ctx,
        key="batch-protected-qty-stale-01",
        ref=free_ref,
    )
    assert_error(qty_resp, "constraint_conflict", 409)
