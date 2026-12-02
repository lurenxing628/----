"""Batch atomic previews, template copies and actual resource constraints."""

import json
import logging
from datetime import date, datetime

from core.models import workbench_batch as _wb_batch_model
from core.services.workbench.batch.facts import BatchFacts as _BatchFacts
from core.services.workbench.batch.file_codec import write_batch_file as _write_batch_file
from core.services.workbench.batch.files import WorkbenchBatchFileService as _WorkbenchBatchFileService
from core.services.workbench.batch.scope import BatchFactScope as _BatchFactScope
from data.repositories.workbench_batch_facts_repo import (
    WorkbenchBatchFactsRepository as _WorkbenchBatchFactsRepository,
)
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    body,
    detail,
    list_data,
    post,
    ref_for,
    state,
)
from tests.workbench.identity_metadata_support import insert_row as _insert_row

_batch_fixture = batch_database


def preview(client, action="update", refs=None, patch=None):
    response = client.post(BASE + "/bulk-preview", json={"scope": {}, "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "input": {"action": action, "refs": refs or [ref_for(client)], "patch": patch or {}}})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def confirm(client, data, path="/bulk-confirm", key="batch-preview-confirm-001"):
    return client.post(BASE + path, json=body(data["write_context"], {"preview_ref": data["preview_ref"]}, key))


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
        "available_quantity": 0, "arrivals": [{"arrival_date": "2026-10-08", "quantity": 10}]}]},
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
    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository
    stale_table_reads = []
    with monkeypatch.context() as stale_patch:
        stale_patch.setattr(WorkbenchBatchFactsRepository, "whole_tables", lambda _repo: stale_table_reads.append("whole"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "single_batch_tables", lambda *_a, **_kw: stale_table_reads.append("single"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "closure_batch_tables", lambda *_a, **_kw: stale_table_reads.append("closure"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "export_tables", lambda *_a, **_kw: stale_table_reads.append("export"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "query_page_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_page"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "query_candidates_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_candidates"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "count_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_count"))
        stale_patch.setattr(WorkbenchBatchFactsRepository, "query_export_refs_stage1", lambda *_a, **_kw: stale_table_reads.append("stage1_export_refs"))
        assert_error(client.get(BASE, query_string=scope), "snapshot_stale", 409)
        assert_error(client.post(BASE + "/selection", json=scope), "snapshot_stale", 409)
        assert_error(client.post(BASE + "/export-preview", json={"selection": "filtered", "scope": scope}), "snapshot_stale", 409)
        assert_error(client.get(BASE + "/export", query_string={"export_ref": exported["data"]["export_ref"]}), "snapshot_stale", 409)
    assert stale_table_reads == []
    fresh = list_data(client, query="FREE-001", ready_status="yes")
    assert fresh["data"]["page"]["total"] == 1 and fresh["meta"]["as_of"] == "2026-10-08T00:00:30"
    assert state(client) == before and client.batch_conn.total_changes == changes


def test_command_facts_reuse_without_version_probe_and_reload_after_write(batch_client, record_property):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.scope import BatchFactScope

    conn = batch_client.batch_conn
    reader, trace = BatchFacts(conn, material_day=date.today().isoformat()), []
    ref = ref_for(batch_client)
    conn.set_trace_callback(trace.append)
    try:
        with TransactionManager(conn).transaction(begin_immediate=True):
            scope = BatchFactScope(reader, command=True)
            try:
                first, second = scope.load(), scope.load()
                assert first["Batches"] is second["Batches"]
                assert scope.batch(ref)["remark"] == "keep-hidden"
                old_index = scope.lookups["Batches"]
                conn.execute("UPDATE Batches SET remark='command-current' WHERE batch_id='FREE-001'")
                changed = scope.load()
                assert changed["Batches"] is not first["Batches"]
                assert scope.batch(ref)["remark"] == "command-current"
                assert scope.lookups["Batches"] is not old_index
            finally:
                scope.clear()
            assert not hasattr(reader, "active_scope") and scope.current_facts() is None and not scope.lookups
    finally:
        conn.set_trace_callback(None)
    probes = sum("PRAGMA DATA_VERSION" in sql.upper() for sql in trace)
    record_property("batch_command_data_version", probes)
    assert probes == 0


def test_plan_counts_protect_batches_without_binding_plan_contents(batch_client):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.batch.facts import BatchFacts, index_relations, require_unreferenced
    from core.services.workbench.batch.projection import BatchProjection
    from core.services.workbench.batch.scope import BatchFactScope
    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository
    from tests.workbench.plan_catalog_support import insert_schedule_row, update_schedule_rows

    conn = batch_client.batch_conn
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    conn.execute("UPDATE BatchOperations SET setup_hours = 0 WHERE id = ?", (op_id,))
    insert_schedule_row(conn, 6, op_id, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    insert_schedule_row(conn, 7, op_id, "2026-09-09T09:00:00", "2026-09-09T10:00:00")
    conn.commit()
    reader, trace = BatchFacts(conn, material_day=date.today().isoformat()), []
    conn.set_trace_callback(trace.append)
    try:
        facts = BatchFactScope(reader).load()
    finally:
        conn.set_trace_callback(None)
    assert facts['plan_reference_counts'][op_id] == 2
    assert not {'Schedule', 'WorkbenchPlanSourceRefs'} & facts.keys()
    batch = next(row for row in facts['Batches'] if row['batch_id'] == 'FREE-001')
    relations = index_relations(facts)['FREE-001']
    entity = BatchProjection(facts).entity(batch)
    assert relations['protected'] and entity['relationships']['plan_reference_count'] == 2
    with pytest.raises(WorkbenchCommandRejected, match='已经进了正式计划'):
        require_unreferenced(relations)
    assert not any('SELECT * FROM "Schedule"' in sql or
                   'SELECT * FROM WorkbenchPlanSourceRefs' in sql for sql in trace)
    before = BatchFactScope(reader).fingerprint()
    update_schedule_rows(conn, 6, where="op_id = ?", params=(op_id,), start_time="2026-09-09T08:30:00", sync_history=False)
    conn.commit()
    assert BatchFactScope(reader).fingerprint() == before
    insert_schedule_row(conn, 8, op_id, "2026-09-09T10:00:00", "2026-09-09T11:00:00")
    conn.commit()
    assert BatchFactScope(reader).fingerprint() != before
    assert WorkbenchBatchFactsRepository(conn).plan_reference_counts()[op_id] == 3


def test_import_preview_of_new_batches_reads_no_operation_identity(batch_client):
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.scope import BatchFactScope

    conn = batch_client.batch_conn
    reader, trace = BatchFacts(conn, material_day=date.today().isoformat()), []
    scope = BatchFactScope(
        reader,
        mode="import_preview",
        query_filter={
            "batch_codes": ["NEW-001"],
            "part_nos": ["P1"],
            "import_mode": "overwrite",
            "quantity_values_by_code": {},
            "ready_values_by_code": {},
        },
    )
    conn.set_trace_callback(trace.append)
    try:
        facts = scope.load()
    finally:
        conn.set_trace_callback(None)
    assert facts["BatchOperations"] == [] and facts["operation_refs"] == {} and facts["plan_reference_counts"] == {}
    assert not any("FROM Schedule" in sql for sql in trace), trace


def _confirm_part_template(conn, part_no="P1", stamp="2026-09-09T00:00:00.000000Z"):
    conn.execute(
        "UPDATE Parts SET route_parsed='yes', route_confirmed_at=?, source_confirmed_at=?, hours_confirmed_at=? "
        "WHERE part_no=?",
        (stamp, stamp, stamp, part_no),
    )
    conn.execute(
        "UPDATE PartOperations SET source_confirmed_at=?, hours_confirmed_at=? WHERE part_no=? AND status='active'",
        (stamp, stamp, part_no),
    )


def test_batch_creation_choices_read_only_base_catalogs(batch_client):
    from core.services.workbench.batch.queries import WorkbenchBatchQueryService

    client, conn = batch_client, batch_client.batch_conn
    changes, trace = conn.total_changes, []
    conn.set_trace_callback(trace.append)
    try:
        response = client.get(BASE + "/choices")
    finally:
        conn.set_trace_callback(None)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    choices = result["data"]
    assert set(choices) == {"parts", "machines", "operators", "suppliers", "authorizations"}
    assert choices["parts"] == [{"ref": ref_for(client, "part", "P1"), "business_code": "P1", "label": "part"}]
    assert next(row for row in choices["machines"] if row["business_code"] == "M1")["ref"] == ref_for(client, "machine", "M1")
    assert next(row for row in choices["operators"] if row["business_code"] == "O1")["ref"] == ref_for(client, "operator", "O1")
    assert next(row for row in choices["suppliers"] if row["business_code"] == "S1")["ref"] == ref_for(client, "supplier", "S1")
    assert choices["authorizations"] == [{"machine_ref": ref_for(client, "machine", "M1"), "operator_ref": ref_for(client, "operator", "O1")}]
    # 候选资源只供填表，不续读也不据此保存，所以不签读票。
    assert result["meta"]["snapshot_ref"] is None and result["meta"]["as_of"]
    assert conn.total_changes == changes
    reads = [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]
    assert len(reads) == 5, reads
    assert all(any('"' + table + '"' in sql for table in (
        "Parts", "Machines", "Operators", "Suppliers", "OperatorMachine")) for sql in reads)
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    assert reader.choices_catalog() == choices
    assert conn.total_changes == changes


def test_operation_choices_admit_both_refs_and_read_no_source_revisions(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    batch_ref = ref_for(client)
    operation_ref = detail(client)["data"]["operations"][0]["ref"]
    # 带了参数就要同时给出合法的批次与工序编号；只给一半或给空串都在读库前拒绝。
    for query in ({"operation_ref": ""}, {"batch_ref": batch_ref}, {"operation_ref": operation_ref},
                  {"batch_ref": batch_ref, "operation_ref": ""}, {"batch_ref": "", "operation_ref": operation_ref},
                  {"batch_ref": batch_ref, "operation_ref": "not-a-ref"}):
        assert_error(client.get(BASE + "/choices", query_string=query), "invalid_input", 400)
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        response = client.get(BASE + "/choices", query_string={"batch_ref": batch_ref, "operation_ref": operation_ref})
    finally:
        conn.set_trace_callback(None)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert set(data) == {"parts", "machines", "operators", "suppliers", "authorizations"}
    assert response.get_json()["meta"]["snapshot_ref"] is None
    # 候选资源不签读票，也就不读来源修订、不拼读快照指纹。
    assert not any("WorkbenchSourceRevisions" in sql for sql in trace), trace


def test_batch_qualification_uses_captured_skills_authorizations_and_supplier_bindings(batch_client, monkeypatch):
    from data.repositories.operator_qualification_repo import OperatorQualificationRepository

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='OT1'")
    conn.execute("UPDATE BatchOperations SET machine_id='M1',operator_id='O1' WHERE batch_id='FREE-001'")
    conn.commit()

    def reread(*_args, **_kwargs):
        raise AssertionError('Resource qualification facts were already captured.')

    monkeypatch.setattr(OperatorQualificationRepository, 'read_skill_facts', reread)
    entity = detail(client)['data']
    operation_ref = entity['operations'][0]['ref']
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 1}}, key='captured-skills-update-001')
    assert response.status_code == 200, response.get_json()
    # An undeclared legacy profile with no explicit skills keeps the original authorization policy.
    conn.execute("DELETE FROM OperatorSkill WHERE operator_id='O1'")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1)")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert not next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 2}}, key='captured-skills-update-002')
    assert response.status_code >= 400 and '资格' in response.get_json()['error']['message']
    conn.execute("DELETE FROM WorkbenchOperatorProfiles WHERE operator_id='O1'")
    conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O1'")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    # 候选资格只看人员自身；人机配对由前端按草稿判断、由提交校验兜住。
    assert next(row for row in choices['operators'] if row['business_code'] == 'O1')['eligible']
    assert {'machine_ref': ref_for(client, 'machine', 'M1'), 'operator_ref': ref_for(client, 'operator', 'O1')} not in choices['authorizations']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'unit_hours': 3}}, key='captured-skills-update-003')
    assert response.status_code >= 400 and '未被配置为可操作设备' in response.get_json()['error']['message']
    conn.execute("UPDATE BatchOperations SET source='external',machine_id=NULL,operator_id=NULL,supplier_id='S1',ext_days=1 WHERE batch_id='FREE-001'")
    free_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    tpl_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1").fetchone()[0]
    grp_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG1' AND active=1").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,template_status,"
        "group_id,start_sequence,end_sequence,merge_mode,total_days,supplier_id,group_ref,"
        "template_operation_ref,origin,captured_at) "
        "VALUES (?,'P1',1,21,'active','EG1',1,1,'separate',1.25,'S1',?,?,'template_copy','2026-10-01 00:00:00')",
        (free_op_id, grp_ref, tpl_ref),
    )
    conn.commit()
    # 供应商能力只认 WorkbenchSupplierOpTypes。
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert not next(row for row in choices['suppliers'] if row['business_code'] == 'S1')['eligible']
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','OT1')")
    conn.commit()
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['suppliers'] if row['business_code'] == 'S1')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 3}}, key='captured-supplier-update-001')
    assert response.status_code == 200, response.get_json()
    # 批次工序的本序周期与工艺、供应商同一值域：(0, 36500] 天，100 年本身收，再多半天、零、负数、是否、文本都拒。
    for index, value in enumerate((0, -1, 36500.5, True, '3')):
        refused = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': value}},
                       key='captured-supplier-update-cycle-' + str(index))
        assert refused.status_code == 422, refused.get_json()
        assert refused.get_json()['error']['message'] == '外协周期必须大于 0 天且不超过 36500 天（100 年）。'
    century = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 36500}},
                   key='captured-supplier-update-cycle-century')
    assert century.status_code == 200, century.get_json()
    assert conn.execute("SELECT ext_days FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0] == 36500
    restored = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {'external_days': 3}},
                    key='captured-supplier-update-cycle-restored')
    assert restored.status_code == 200, restored.get_json()
    # 通过合法的合并外协组工艺模板同步，验证合并外协组下等值保存归为 unchanged 且禁止逐道改周期。
    conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    conn.execute(
        "UPDATE PartOperations SET source='external', supplier_id='S1', ext_days=NULL, ext_group_id='EG1' "
        "WHERE part_no='P1' AND seq=1"
    )
    conn.execute(
        "UPDATE ExternalGroups SET part_no='P1', start_seq=1, end_seq=1, merge_mode='merged', "
        "total_days=4, supplier_id='S1' WHERE group_id='EG1'"
    )
    _confirm_part_template(conn)
    conn.commit()
    sync_ctx = detail(client)
    sync_preview = client.post(
        BASE + '/' + ref_for(client) + '/sync-preview',
        json={'input': {}, 'snapshot_ref': sync_ctx['meta']['snapshot_ref']},
    )
    assert sync_preview.status_code == 200, sync_preview.get_json()
    sync_confirm = confirm(
        client,
        sync_preview.get_json()['data'],
        path='/' + ref_for(client) + '/sync-confirm',
        key='captured-supplier-sync-merged-001',
    )
    assert sync_confirm.status_code == 200, sync_confirm.get_json()
    merged_op_ref = detail(client)['data']['operations'][0]['ref']
    unchanged = post(
        client,
        'operation_update',
        {'operation_ref': merged_op_ref, 'fields': {'supplier_ref': ref_for(client, 'supplier', 'S1')}},
        key='captured-supplier-update-merged-unchanged',
    )
    assert unchanged.status_code == 200 and unchanged.get_json()['result'] == 'unchanged'
    rejected = assert_error(
        post(
            client,
            'operation_update',
            {'operation_ref': merged_op_ref, 'fields': {'external_days': 5}},
            key='captured-supplier-update-merged-days',
        ),
        'constraint_conflict',
    )
    assert '合并外协组不能逐道改周期' in rejected['error']['message']


def test_choices_offer_a_new_authorized_pair_that_operation_update_commits(batch_client):
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE BatchOperations SET machine_id='M1',operator_id='O1' WHERE batch_id='FREE-001'")
    insert_row(conn, 'Machines', dict(machine_id='M2', name='second-lathe', status='active'))
    insert_row(conn, 'MachineOpTypes', dict(machine_id='M2', op_type_id='OT1'))
    insert_row(conn, 'Operators', dict(operator_id='O2', name='second-operator', status='active'))
    insert_row(conn, 'OperatorMachine', dict(operator_id='O2', machine_id='M2'))
    insert_row(conn, 'OperatorSkill', dict(operator_id='O2', op_type_id='OT1'))
    conn.commit()
    operation_ref = detail(client)['data']['operations'][0]['ref']
    choices = client.get(BASE + '/choices', query_string={'batch_ref': ref_for(client), 'operation_ref': operation_ref}).get_json()['data']
    assert next(row for row in choices['machines'] if row['business_code'] == 'M2')['eligible']
    assert next(row for row in choices['operators'] if row['business_code'] == 'O2')['eligible']
    response = post(client, 'operation_update', {'operation_ref': operation_ref, 'fields': {
        'machine_ref': ref_for(client, 'machine', 'M2'), 'operator_ref': ref_for(client, 'operator', 'O2')}}, key='new-authorized-pair-001')
    assert response.status_code == 200 and response.get_json()['result'] == 'committed', response.get_json()
    rejected = post(
        client,
        'operation_update',
        {'operation_ref': operation_ref, 'fields': {'supplier_ref': ref_for(client, 'supplier', 'S1')}},
        key='internal-supplier-rejected-001',
    )
    assert_error(rejected, 'invalid_input', 422)
    assert conn.execute("SELECT supplier_id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0] is None


def test_bulk_and_import_prepare_all_changes_before_writing(batch_client, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.bulk import WorkbenchBatchBulkService
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope
    from data.repositories.batch_repo import BatchRepository
    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository

    client, conn = batch_client, batch_client.batch_conn
    assert not hasattr(WorkbenchBatchFactsRepository, 'entity_tables')
    original_read, original_update = WorkbenchBatchFactsRepository.whole_tables, BatchRepository.update
    original_scoped_entity_read = WorkbenchBatchFactsRepository.scoped_entity_tables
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

    monkeypatch.setattr(WorkbenchBatchFactsRepository, 'whole_tables', capture)
    monkeypatch.setattr(WorkbenchBatchFactsRepository, 'scoped_entity_tables', capture_scoped_entities)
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


def test_sync_confirm_applies_templates_without_rebuilding_preview(batch_client, monkeypatch):
    from core.services.workbench.batch import operations

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_hours=0,unit_hours=1 WHERE part_no='P1'")
    _confirm_part_template(conn)
    conn.commit()
    context = detail(client)
    response = client.post(BASE + '/' + ref_for(client) + '/sync-preview', json={'input': {}, 'snapshot_ref': context['meta']['snapshot_ref']})
    assert response.status_code == 200, response.get_json()
    document = response.get_json()['data']

    def preview_projection(*_args, **_kwargs):
        raise AssertionError('Confirm must apply the prepared change without producing display rows.')

    monkeypatch.setattr(operations, 'BatchProjection', preview_projection)
    response = confirm(client, document, path='/' + ref_for(client) + '/sync-confirm', key='batch-sync-without-preview-01')
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['data']['operation_count'] == 1


def assert_row_policy(client, detail_entity):
    """列表行判不出工艺模板是否齐全：不发布从工艺更新工序（能力与阻断原因都不带），其余四项与详情同一份。"""
    detail_context = detail_entity["write_context"]
    row = next(item for item in list_data(client, query=detail_entity["business_code"])["data"]["entities"]
               if item["ref"] == detail_entity["ref"])
    context = row["write_context"]
    assert set(context) == {"capabilities", "blocked_reasons"}
    assert context["capabilities"] == {action: allowed for action, allowed in detail_context["capabilities"].items()
                                       if action != "batch.sync_confirm"}
    assert context["blocked_reasons"] == [item for item in detail_context["blocked_reasons"] if item["action"] != "batch.sync_confirm"]


def test_material_stage_binding_blocks_sync_in_detail_and_command(batch_client):
    from core.services.workbench.batch.facts import MATERIAL_STAGE_SYNC_BLOCKED

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_hours=0,unit_hours=1 WHERE part_no='P1'")
    _confirm_part_template(conn)
    conn.commit()
    entity = detail(client)['data']
    assert entity['template']['complete'] is True and entity['relationships']['material_stage_bound'] is False
    assert entity['write_context']['capabilities']['batch.sync_confirm'] is True
    assert_row_policy(client, entity)
    response = post(client, 'materials_update', {'removed_keys': [], 'rows': [{
        'row_key': None, 'material_ref': ref_for(client, 'material', 'MAT1'), 'operation_ref': entity['operations'][0]['ref'],
        'required_quantity': 10, 'available_quantity': 4}]}, key='batch-sync-bound-material-01')
    assert response.status_code == 200, response.get_json()
    context = detail(client)
    entity = context['data']
    assert entity['relationships']['material_stage_bound'] is True
    assert entity['write_context']['capabilities']['batch.sync_confirm'] is False
    assert {'action': 'batch.sync_confirm', 'message': MATERIAL_STAGE_SYNC_BLOCKED} in entity['write_context']['blocked_reasons']
    assert_row_policy(client, entity)
    before = state(client)
    response = client.post(BASE + '/' + ref_for(client) + '/sync-preview', json={'input': {}, 'snapshot_ref': context['meta']['snapshot_ref']})
    assert assert_error(response, 'constraint_conflict', 409)['error']['message'] == MATERIAL_STAGE_SYNC_BLOCKED
    assert state(client) == before


def test_sync_preview_orders_sequences_and_external_groups_by_int_value(batch_client):
    """模板同步预检全程以精确正整数 int 工序号完成差异匹配、外协组键、组成员升序保持与外协组列表排序。"""
    from core.shared.strict_parse import JS_SAFE_INT_MAX
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    seq_first = 2
    seq_mid = 10
    seq_high = 20
    seq_max = JS_SAFE_INT_MAX

    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='OT1'")
    conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','OT1')")
    conn.execute("DELETE FROM BatchOperations WHERE batch_id='FREE-001'")
    conn.execute("DELETE FROM PartOperations WHERE part_no='P1'")
    conn.execute("DELETE FROM ExternalGroups WHERE part_no='P1'")

    # 1) 2、10、20（字典序 "10" < "2" < "20"，数值序 2 < 10 < 20；涵盖 before/after 外协组成员顺序、差异列表排序及 cleared_resources）。
    insert_row(conn, "ExternalGroups", dict(
        group_id="EG-MIX", part_no="P1", start_seq=seq_first, end_seq=seq_high,
        merge_mode="merged", total_days=5, supplier_id="S1",
    ))
    tpl_first = conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,ext_group_id,status) "
        "VALUES ('P1',?,'OT1','turning','external','S1',NULL,'EG-MIX','active')",
        (seq_first,),
    ).lastrowid
    tpl_high = conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,ext_group_id,status) "
        "VALUES ('P1',?,'OT1','heat','external','S1',NULL,'EG-MIX','active')",
        (seq_high,),
    ).lastrowid
    _confirm_part_template(conn)
    grp_mix_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG-MIX' AND active=1"
    ).fetchone()[0]
    tpl_first_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
        (str(tpl_first),),
    ).fetchone()[0]
    tpl_high_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
        (str(tpl_high),),
    ).fetchone()[0]
    # 故意以逆序插入批次旧工序，验证 before/changes/member_sequences 均按整数升序排列。
    b_op_high = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('FREE-HIGH','FREE-001',?,'OT1','heat','external','S1',NULL)",
        (seq_high,),
    ).lastrowid
    b_op_first = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('FREE-FIRST','FREE-001',?,'OT1','old-turning','external','S1',NULL)",
        (seq_first,),
    ).lastrowid
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,machine_id,operator_id,setup_hours,unit_hours) "
        "VALUES ('FREE-MID','FREE-001',?,'OT1','milling','internal','M1','O1',0.5,1.0)",
        (seq_mid,),
    )
    for op_id, seq, tpl_id, tpl_ref in (
        (b_op_high, seq_high, tpl_high, tpl_high_ref),
        (b_op_first, seq_first, tpl_first, tpl_first_ref),
    ):
        conn.execute(
            "INSERT INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,template_status,"
            "group_id,start_sequence,end_sequence,merge_mode,total_days,supplier_id,group_ref,"
            "template_operation_ref,origin,captured_at) "
            "VALUES (?,'P1',?,?,'active','EG-MIX',?,?,'merged',5,'S1',?,?,'template_copy','2026-10-01 00:00:00')",
            (op_id, seq, tpl_id, seq_first, seq_high, grp_mix_ref, tpl_ref),
        )
    conn.commit()

    batch_ref = ref_for(client)
    ctx_mix = detail(client, batch_ref)
    resp_mix = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": ctx_mix["meta"]["snapshot_ref"]},
    )
    assert resp_mix.status_code == 200, resp_mix.get_json()
    mix_data = resp_mix.get_json()["data"]
    assert [row["sequence"] for row in mix_data["before"]] == [2, 10, 20]
    assert [row["sequence"] for row in mix_data["after"]] == [2, 20]
    assert [(row["sequence"], row["change"]) for row in mix_data["changes"]] == [
        (2, "updated"),
        (10, "removed"),
        (20, "unchanged"),
    ]
    assert all(type(row["sequence"]) is int for row in mix_data["changes"])
    expected_mix_group = [{
        "piece_id": None,
        "start_sequence": 2,
        "end_sequence": 20,
        "merge_mode": "merged",
        "total_days": 5.0,
        "member_sequences": [2, 20],
    }]
    assert mix_data["external_groups"] == {"before": expected_mix_group, "after": expected_mix_group}
    assert [row["sequence"] for row in mix_data["cleared_resources"]] == [10]

    # 2) 多外协组与最大安全正整数（20..99 与 100..JS_SAFE_INT_MAX）：字典序 "100" < "20"，数值序必须保持 20 在前。
    conn.execute("DELETE FROM BatchOperations WHERE batch_id='FREE-001'")
    conn.execute("DELETE FROM PartOperations WHERE part_no='P1'")
    conn.execute("DELETE FROM ExternalGroups WHERE part_no='P1'")
    insert_row(conn, "ExternalGroups", dict(
        group_id="EG-HI", part_no="P1", start_seq=100, end_seq=seq_max,
        merge_mode="separate", total_days=None, supplier_id="S1",
    ))
    insert_row(conn, "ExternalGroups", dict(
        group_id="EG-LO", part_no="P1", start_seq=20, end_seq=99,
        merge_mode="merged", total_days=6, supplier_id="S1",
    ))
    for seq, grp_id, days in (
        (seq_max, "EG-HI", 3),
        (28, "EG-LO", None),
        (20, "EG-LO", None),
    ):
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,ext_group_id,status) "
            "VALUES ('P1',?,'OT1','ext-step','external','S1',?,?, 'active')",
            (seq, days, grp_id),
        )
    _confirm_part_template(conn)
    conn.commit()

    ctx_dual = detail(client, batch_ref)
    resp_dual = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": ctx_dual["meta"]["snapshot_ref"]},
    )
    assert resp_dual.status_code == 200, resp_dual.get_json()
    dual_data = resp_dual.get_json()["data"]
    expected_seqs = [20, 28, seq_max]
    assert [row["sequence"] for row in dual_data["after"]] == expected_seqs
    assert [row["sequence"] for row in dual_data["changes"]] == expected_seqs
    assert dual_data["external_groups"]["after"] == [
        {
            "piece_id": None,
            "start_sequence": 20,
            "end_sequence": 99,
            "merge_mode": "merged",
            "total_days": 6.0,
            "member_sequences": [20, 28],
        },
        {
            "piece_id": None,
            "start_sequence": 100,
            "end_sequence": seq_max,
            "merge_mode": "separate",
            "total_days": None,
            "member_sequences": [seq_max],
        },
    ]
    confirmed = confirm(
        client,
        dual_data,
        path="/" + batch_ref + "/sync-confirm",
        key="sync-dual-js-safe-max-001",
    )
    assert confirmed.status_code == 200, confirmed.get_json()
    assert [op["sequence"] for op in detail(client, batch_ref)["data"]["operations"]] == expected_seqs


def test_quantity_split_preview_rejection_points_at_the_split_field(batch_client):
    client = batch_client
    before = state(client)
    for value, path, message in (({"as_of_date": date.today().isoformat(), "quantity": 1.5}, "quantity", "请输入有效的正整数。"),
                                 ({"as_of_date": "2026-10-1"}, "as_of_date", "排产日期范围必须填完整日期。")):
        response = client.post(BASE + "/" + ref_for(client) + "/split-preview",
                               json={"input": value, "snapshot_ref": detail(client)["meta"]["snapshot_ref"]})
        error = assert_error(response, "invalid_input", 422)["error"]
        assert error["message"] == message and error["fields"] == [{"path": path, "message": message}]
    assert state(client) == before


def test_quantity_split_with_bound_material_returns_the_created_batch_reference(batch_client):
    from datetime import date

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    operation_ref = detail(client)['data']['operations'][0]['ref']
    response = post(client, 'materials_update', {'removed_keys': [], 'rows': [{
        'row_key': None, 'material_ref': ref_for(client, 'material', 'MAT1'), 'operation_ref': operation_ref,
        'required_quantity': 10, 'available_quantity': 4}]}, key='batch-split-bound-material-01')
    assert response.status_code == 200, response.get_json()
    context = detail(client)
    response = client.post(BASE + '/' + ref_for(client) + '/split-preview', json={
        'input': {'as_of_date': date.today().isoformat()}, 'snapshot_ref': context['meta']['snapshot_ref']})
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()['data']
    assert preview['quantity'] == 2 and len(preview['materials']) == 1
    response = confirm(client, preview, path='/' + ref_for(client) + '/split-confirm', key='batch-split-bound-confirm-01')
    assert response.status_code == 200, response.get_json()
    outcome = response.get_json()['data']
    child_ref = outcome['child_ref']
    assert child_ref == ref_for(client, key='FREE-002')
    assert outcome['quantity'] == 2 and outcome['remaining_quantity'] == 3
    replayed = confirm(client, preview, path='/' + ref_for(client) + '/split-confirm', key='batch-split-bound-confirm-01')
    replayed_json = replayed.get_json()
    assert replayed.status_code == 200
    assert replayed_json["replayed"] is True
    assert replayed_json["data"] == outcome
    child, source = detail(client, child_ref)['data'], detail(client)['data']
    assert child['fields']['quantity'] == 2 and source['fields']['quantity'] == 3
    requirement = child['materials']['requirements'][0]
    assert (requirement['required_quantity'], requirement['available_quantity']) == (4, 4)
    assert requirement['operation_ref'] == child['operations'][0]['ref'] != operation_ref
    source_requirement = source['materials']['requirements'][0]
    assert (source_requirement['required_quantity'], source_requirement['available_quantity']) == (6, 0)


_COPY_BATCH_KEYS = ("business_code", "label", "status", "fields",
                    "display_ready_status", "relationships", "all_operations_complete", "issues", "protected")


def _comparable_operation(operation):
    """新工序在预览里还没有引用；其余字段连同执行情况都应与提交后的详情一致。"""
    execution = {key: value for key, value in operation["execution"].items() if key != "operation_ref"}
    return {**{key: value for key, value in operation.items() if key not in ("ref", "operation_ref")}, "execution": execution}


def _assert_copy_preview_matches_commit(after, committed):
    assert after["ref"] is None and set(after) - {"ref", "write_context", "operations"} == set(_COPY_BATCH_KEYS)
    assert {key: after[key] for key in _COPY_BATCH_KEYS} == {key: committed[key] for key in _COPY_BATCH_KEYS}
    assert all(op["ref"] is None and op["execution"]["operation_ref"] is None for op in after["operations"])
    assert all(op["execution"]["operation_ref"] == op["ref"] for op in committed["operations"])
    assert [_comparable_operation(op) for op in after["operations"]] == [
        _comparable_operation(op) for op in committed["operations"]
    ]


def test_copy_preview_after_matches_committed_detail_and_leaves_source_unchanged(batch_client):
    from datetime import date

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    source_ref = ref_for(client)
    operation_ref = detail(client, source_ref)["data"]["operations"][0]["ref"]
    mat_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"), "operation_ref": operation_ref,
        "required_quantity": 10, "available_quantity": 4}]}, key="copy-parity-mat-01", ref=source_ref)
    assert mat_resp.status_code == 200, mat_resp.get_json()

    split_prev = client.post(BASE + "/" + source_ref + "/split-preview", json={
        "input": {"as_of_date": date.today().isoformat()},
        "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
    }).get_json()["data"]
    assert confirm(client, split_prev, path="/" + source_ref + "/split-confirm", key="copy-parity-split-01").status_code == 200

    source_row_key = detail(client, source_ref)["data"]["materials"]["requirements"][0]["row_key"]
    ready_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": source_row_key, "material_ref": ref_for(client, "material", "MAT1"), "operation_ref": operation_ref,
        "required_quantity": 6, "available_quantity": 6}]}, key="copy-parity-mat-02", ref=source_ref)
    assert ready_resp.status_code == 200, ready_resp.get_json()
    assert post(client, "update", {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
                key="copy-parity-upd-01", ref=source_ref).status_code == 200

    source_before = detail(client, source_ref)["data"]
    assert source_before["display_ready_status"] == "yes"
    assert source_before["relationships"]["quantity_split_reference_count"] == 1

    copy_prev = preview(client, "copy", [source_ref])
    after = copy_prev["rows"][0]["after"]
    assert after["display_ready_status"] == "no"
    assert after["relationships"]["quantity_split_reference_count"] == 0
    assert after["relationships"]["material_requirement_count"] == 1

    confirmed = confirm(client, copy_prev, key="copy-parity-confirm-01")
    assert confirmed.status_code == 200, confirmed.get_json()
    created_ref = confirmed.get_json()["data"]["items"][0]["entity_ref"]
    committed = detail(client, created_ref)["data"]
    source_after = detail(client, source_ref)["data"]

    assert {k: v for k, v in source_after.items() if k != "write_context"} == {
        k: v for k, v in source_before.items() if k != "write_context"
    }
    _assert_copy_preview_matches_commit(after, committed)
    assert committed["operations"][0]["execution"]["target_quantity"] == committed["fields"]["quantity"] == 3


def test_copy_preview_projects_fresh_execution_for_external_piece_and_completed_operations(batch_client):
    from tests.workbench.execution_ledger_support import LedgerCase
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    source_ref = ref_for(client)
    conn.execute("UPDATE BatchOperations SET source='external', machine_id=NULL, operator_id=NULL, supplier_id='S1', "
                 "ext_days=2 WHERE batch_id='FREE-001'")
    free_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    tpl_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1").fetchone()[0]
    grp_ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG1' AND active=1").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,template_status,"
        "group_id,start_sequence,end_sequence,merge_mode,total_days,supplier_id,group_ref,"
        "template_operation_ref,origin,captured_at) "
        "VALUES (?,'P1',1,21,'active','EG1',1,1,'separate',1.25,'S1',?,?,'template_copy','2026-10-01 00:00:00')",
        (free_op_id, grp_ref, tpl_ref),
    )
    conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='FREE-001'")
    for piece in ("1", "2"):
        insert_row(conn, "BatchOperations", dict(op_code="FREE-001_02_" + piece, batch_id="FREE-001", piece_id=piece, seq=2,
                                                 op_type_id="OT1", op_type_name="inspect", source="internal", machine_id="M1",
                                                 operator_id="O1", setup_hours=0, unit_hours=1))
    conn.commit()
    # 第 1 件按正式计划报工完工：原批次这道工序在台账上真实完工，整批进入加工中。
    ledger = LedgerCase(conn)
    finished = conn.execute("SELECT id FROM BatchOperations WHERE op_code='FREE-001_02_1'").fetchone()[0]
    ledger.plan(8, [finished])
    ledger.command("create", ledger.task(8, finished), ledger.values(1))
    source_before = detail(client, source_ref)["data"]
    assert source_before["operations"][0]["external_group"]["business_code"] == "EG1"
    assert source_before["status"] == "processing"
    assert [(op["business_code"], op["execution_state"], op["completed"]) for op in source_before["operations"]] == [
        ("FREE-001_01", "unreported", False), ("FREE-001_02_1", "complete", True), ("FREE-001_02_2", "unreported", False)]

    copy_prev = preview(client, "copy", [source_ref])
    after = copy_prev["rows"][0]["after"]
    assert after["status"] == "pending"
    assert [(op["business_code"], op["execution_state"], op["completed"]) for op in after["operations"]] == [
        ("FREE-002_01", "unreported", False), ("FREE-002_02_1", "unreported", False),
        ("FREE-002_02_2", "unreported", False)]
    assert [(op["execution"]["target_basis"], op["execution"]["target_quantity"], op["execution"]["remaining_quantity"])
            for op in after["operations"]] == [("batch", 2, 2), ("piece", 1, 1), ("piece", 1, 1)]

    confirmed = confirm(client, copy_prev, key="copy-multi-op-confirm-01")
    assert confirmed.status_code == 200, confirmed.get_json()
    committed = detail(client, confirmed.get_json()["data"]["items"][0]["entity_ref"])["data"]
    _assert_copy_preview_matches_commit(after, committed)
    assert {k: v for k, v in detail(client, source_ref)["data"].items() if k != "write_context"} == {
        k: v for k, v in source_before.items() if k != "write_context"
    }


def test_copy_and_split_previews_reject_invalid_source_batch_fields(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    source_ref = ref_for(client)
    mat_resp = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": None, "material_ref": ref_for(client, "material", "MAT1"),
        "required_quantity": 10, "available_quantity": 4}]}, key="preview-guard-mat-01", ref=source_ref)
    assert mat_resp.status_code == 200, mat_resp.get_json()

    baseline = dict(conn.execute(
        "SELECT due_date, part_name, ready_date FROM Batches WHERE batch_id='FREE-001'"
    ).fetchone())
    fix = "请先打开这个批次，把{label}核对改好后再{verb}。"
    for column, invalid_value, field, label, remedy in (
        ("due_date", "2026/10/01", "fields.due_date", "交期", fix),
        ("part_name", "", "part_name", "零件名称", "零件名称在批次里改不了，请联系维护人员核对这个批次的资料。"),
    ):
        conn.execute(
            "UPDATE Batches SET due_date=?, part_name=?, ready_date=? WHERE batch_id='FREE-001'",
            (baseline["due_date"], baseline["part_name"], baseline["ready_date"]),
        )
        conn.execute(f"UPDATE Batches SET {column}=? WHERE batch_id='FREE-001'", (invalid_value,))
        conn.commit()
        before = state(client)
        conflicts = [{"entity_ref": source_ref, "business_code": "FREE-001", "field": field}]

        # 同时复制一个资料正常的批次：报错只点名库里有坏值的那一个原批次。
        bulk_resp = client.post(BASE + "/bulk-preview", json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [ref_for(client, key="B1"), source_ref], "patch": {}},
        })
        bulk_err = assert_error(bulk_resp, "constraint_conflict", 409)["error"]
        assert bulk_err["message"] == ("原批次“FREE-001”在系统里存的" + label + "不对，这次没有复制。"
                                       + remedy.format(label=label, verb="复制"))
        assert bulk_err["conflicts"] == conflicts and bulk_err["fields"] == []

        split_resp = client.post(BASE + "/" + source_ref + "/split-preview", json={
            "input": {"as_of_date": "2026-10-08"},
            "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
        })
        split_err = assert_error(split_resp, "constraint_conflict", 409)["error"]
        assert split_err["message"] == ("原批次“FREE-001”在系统里存的" + label + "不对，这次没有拆分。"
                                        + remedy.format(label=label, verb="拆分"))
        assert split_err["conflicts"] == conflicts
        assert state(client) == before

    conn.execute(
        "UPDATE Batches SET due_date=?, part_name=?, ready_date='2026-10-01 08:00:00' WHERE batch_id='FREE-001'",
        (baseline["due_date"], baseline["part_name"]),
    )
    conn.commit()
    before = state(client)
    split_resp = client.post(BASE + "/" + source_ref + "/split-preview", json={
        "input": {"as_of_date": "2026-10-08"},
        "snapshot_ref": detail(client, source_ref)["meta"]["snapshot_ref"],
    })
    split_err = assert_error(split_resp, "constraint_conflict", 409)["error"]
    assert split_err["message"] == "原批次“FREE-001”在系统里存的齐套日期不对，这次没有拆分。请先打开这个批次，把齐套日期核对改好后再拆分。"
    assert split_err["conflicts"] == [{"entity_ref": source_ref, "business_code": "FREE-001", "field": "fields.ready_date"}]
    assert state(client) == before


def test_copy_and_split_guard_cross_batch_material_stage_and_preserve_frozen_external_contexts(batch_client):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.operations import WorkbenchBatchOperationService
    from core.services.workbench.batch.scope import BatchFactScope

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.commit()
    source_ref = ref_for(client)
    source_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    other_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1'").fetchone()[0]
    operation_ref = detail(client, source_ref)["data"]["operations"][0]["ref"]
    mat_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT1"),
                    "operation_ref": operation_ref,
                    "required_quantity": 10,
                    "available_quantity": 4,
                }
            ],
        },
        key="preview-guard-stage-001",
        ref=source_ref,
    )
    assert mat_resp.status_code == 200, mat_resp.get_json()

    conn.execute("UPDATE BatchMaterialStages SET operation_id=? WHERE operation_id=?", (other_op_id, source_op_id))
    conn.commit()
    before = state(client)
    bulk_stage_resp = client.post(
        BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [source_ref], "patch": {}},
        },
    )
    assert_error(bulk_stage_resp, "material_stage_invalid", 409)
    det_invalid = detail(client, source_ref)
    assert det_invalid["data"]["display_ready_status"] == "partial"
    assert any(item["code"] == "material_stage_invalid" for item in det_invalid["data"]["issues"])
    assert det_invalid["data"]["materials"]["requirements"][0]["stage_operation_label"] == "使用工序归属异常"
    assert any(item["code"] == "material_stage_invalid" for item in det_invalid["data"]["materials"]["requirements"][0]["issues"])
    split_stage_resp = client.post(
        BASE + "/" + source_ref + "/split-preview",
        json={
            "input": {"as_of_date": "2026-10-08"},
            "snapshot_ref": det_invalid["meta"]["snapshot_ref"],
        },
    )
    assert_error(split_stage_resp, "material_stage_invalid", 409)
    assert state(client) == before

    # 正常写入链下：含合并段（seq=1,2）与逐序外协（seq=3）的批次经复制与拆批后完整保留冻结外协上下文。
    conn.executescript(
        """
        INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT_EXT_CP', '热处理外协', 'external');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT_EXT_CP');
        INSERT INTO Parts(part_no, part_name, route_parsed) VALUES ('P_EXT_CP', '外协复制件', 'yes');
        INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_days, supplier_id)
        VALUES ('EG_CP', 'P_EXT_CP', 1, 2, 'merged', 3.5, 'S1');
        INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_days, ext_group_id)
        VALUES
            ('P_EXT_CP', 1, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 1.0, 'EG_CP'),
            ('P_EXT_CP', 2, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 1.0, 'EG_CP'),
            ('P_EXT_CP', 3, 'OT_EXT_CP', '热处理外协', 'external', 'S1', 1.5, NULL);
        INSERT INTO Batches(batch_id, part_no, part_name, quantity, ready_status)
        VALUES ('EXT-SRC', 'P_EXT_CP', '外协复制件', 10, 'no');
        """
    )
    _confirm_part_template(conn, "P_EXT_CP")
    conn.commit()
    ext_ref = ref_for(client, "batch", "EXT-SRC")
    grp_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG_CP' AND active=1"
    ).fetchone()[0]
    with TransactionManager(conn).transaction(begin_immediate=True):
        scope = BatchFactScope(
            BatchFacts(conn, material_day="2026-10-08"),
            command=True,
            mode="single_template",
            target_ref=ext_ref,
        )
        WorkbenchBatchOperationService(conn).sync_normalized(scope, ext_ref)

    ext_mat_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT1"),
                    "required_quantity": 10,
                    "available_quantity": 4,
                }
            ],
        },
        key="ext-copy-split-mat-001",
        ref=ext_ref,
    )
    assert ext_mat_resp.status_code == 200, ext_mat_resp.get_json()

    # 1) 批量复制保留冻结外协上下文（合并段 + 逐序段）。
    copy_prev_resp = client.post(
        BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [ext_ref], "patch": {}},
        },
    )
    assert copy_prev_resp.status_code == 200, copy_prev_resp.get_json()
    copy_prev = copy_prev_resp.get_json()["data"]
    copy_confirm = confirm(client, copy_prev, path="/bulk-confirm", key="ext-copy-confirm-001")
    assert copy_confirm.status_code == 200, copy_confirm.get_json()
    copied_code = copy_prev["rows"][0]["after"]["business_code"]

    # 2) 按可开工数量拆批同样保留冻结外协上下文。
    split_prev_resp = client.post(
        BASE + "/" + ext_ref + "/split-preview",
        json={
            "input": {"as_of_date": "2026-10-08"},
            "snapshot_ref": detail(client, ext_ref)["meta"]["snapshot_ref"],
        },
    )
    assert split_prev_resp.status_code == 200, split_prev_resp.get_json()
    split_prev = split_prev_resp.get_json()["data"]
    split_confirm = confirm(client, split_prev, path="/" + ext_ref + "/split-confirm", key="ext-split-confirm-001")
    assert split_confirm.status_code == 200, split_confirm.get_json()
    split_child_ref = split_confirm.get_json()["data"]["child_ref"]
    split_code = detail(client, split_child_ref)["data"]["business_code"]

    for derived_code in (copied_code, split_code):
        rows = conn.execute(
            "SELECT o.seq, c.group_id, c.group_ref, c.merge_mode, c.total_days, c.supplier_id, c.origin "
            "FROM BatchOperations o JOIN BatchExternalContexts c ON c.operation_id=o.id "
            "WHERE o.batch_id=? ORDER BY o.seq",
            (derived_code,),
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (1, "EG_CP", grp_ref, "merged", 3.5, "S1", "instance_copy"),
            (2, "EG_CP", grp_ref, "merged", 3.5, "S1", "instance_copy"),
            (3, None, None, None, None, None, "instance_copy"),
        ]


def test_production_decltypes_connection_preserves_raw_batch_dates_end_to_end(tmp_path):
    from datetime import date

    from core.infrastructure.database import ensure_schema, get_connection
    from tests.workbench.batch_support import create_batch_client

    db_path = str(tmp_path / "production_decltypes_batches.sqlite")
    ensure_schema(db_path, logging.getLogger(__name__))
    conn = get_connection(db_path)
    try:
        client = create_batch_client(conn)
        source_ref = ref_for(client)
        initial = post(
            client,
            "update",
            {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
            key="prod-decltypes-init-0001",
            ref=source_ref,
        )
        assert initial.status_code == 200 and initial.get_json()["result"] == "committed", initial.get_json()
        raw_decl = conn.execute("SELECT due_date, ready_date FROM Batches WHERE batch_id='FREE-001'").fetchone()
        assert (raw_decl["due_date"], raw_decl["ready_date"]) == (date(2026, 10, 15), date(2026, 10, 5))

        unchanged = post(
            client,
            "update",
            {"fields": {"due_date": "2026-10-15", "ready_date": "2026-10-05"}},
            key="prod-decltypes-noop-0001",
            ref=source_ref,
        )
        assert unchanged.status_code == 200 and unchanged.get_json()["result"] == "unchanged", unchanged.get_json()

        copy_prev = preview(client, "copy", [source_ref])
        assert copy_prev["rows"][0]["after"]["fields"]["due_date"] == "2026-10-15"
        copy_resp = confirm(client, copy_prev, key="prod-decltypes-copy-0001")
        assert copy_resp.status_code == 200, copy_resp.get_json()
        copied_ref = copy_resp.get_json()["data"]["items"][0]["entity_ref"]
        assert detail(client, copied_ref)["data"]["fields"]["due_date"] == "2026-10-15"

        conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
        conn.commit()
        operation_ref = detail(client, source_ref)["data"]["operations"][0]["ref"]
        mat_resp = post(
            client,
            "materials_update",
            {
                "removed_keys": [],
                "rows": [
                    {
                        "row_key": None,
                        "material_ref": ref_for(client, "material", "MAT1"),
                        "operation_ref": operation_ref,
                        "required_quantity": 10,
                        "available_quantity": 4,
                    }
                ],
            },
            key="prod-decltypes-mat-00001",
            ref=source_ref,
        )
        assert mat_resp.status_code == 200, mat_resp.get_json()
        split_ctx = detail(client, source_ref)
        split_prev_resp = client.post(
            BASE + "/" + source_ref + "/split-preview",
            json={"input": {"as_of_date": "2026-10-08"}, "snapshot_ref": split_ctx["meta"]["snapshot_ref"]},
        )
        assert split_prev_resp.status_code == 200, split_prev_resp.get_json()
        split_prev = split_prev_resp.get_json()["data"]
        split_confirm_resp = confirm(
            client, split_prev, path="/" + source_ref + "/split-confirm", key="prod-decltypes-split-001"
        )
        assert split_confirm_resp.status_code == 200, split_confirm_resp.get_json()
        split_child_ref = split_confirm_resp.get_json()["data"]["child_ref"]
        split_child = detail(client, split_child_ref)["data"]
        assert split_child["fields"]["due_date"] == "2026-10-15"
        assert split_child["fields"]["ready_date"] == "2026-10-08"

        conn.execute("UPDATE Batches SET due_date='bad-date' WHERE batch_id='FREE-001'")
        conn.commit()
        listed = list_data(client)
        listed_item = next(row for row in listed["data"]["entities"] if row["business_code"] == "FREE-001")
        assert listed_item["fields"]["due_date"] == "bad-date"
        assert {"code": "data_gap", "message": "交期原值不合法，请核对。"} in listed_item["issues"]
        det = detail(client, source_ref)["data"]
        assert det["fields"]["due_date"] == "bad-date"
        assert {"code": "data_gap", "message": "交期原值不合法，请核对。"} in det["issues"]
        dirty_copy = client.post(
            BASE + "/bulk-preview",
            json={
                "scope": {},
                "snapshot_ref": listed["meta"]["snapshot_ref"],
                "input": {"action": "copy", "refs": [source_ref], "patch": {}},
            },
        )
        dirty_err = assert_error(dirty_copy, "constraint_conflict", 409)["error"]
        assert dirty_err["conflicts"] == [
            {"entity_ref": source_ref, "business_code": "FREE-001", "field": "fields.due_date"}
        ]
    finally:
        conn.close()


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
            ["B 1", "P 1", 12, "2026-10-20", "普通", "齐套", "", "updated-spaced", "未开工", "齐套"],
            [" B-NEW ", "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
            ["B-GOOD", " P-NONE ", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"],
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
    assert bad_preview["rows"][2]["errors"] == ["图号“ P-NONE ”不存在，请先在工艺管理中维护零件。"]

    # 2) overwrite 模式下更新 "B 1"，保持无空格兄弟 "B1" 不动
    overwrite_xlsx = write_batch_file(
        [["B 1", "P 1", 12, "2026-10-20", "普通", "齐套", "", "updated-spaced", "未开工", "齐套"]]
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

    # 3) replace 模式下重导 "B 1" 与 "B1"，各自精确保留原编号
    for table in ("BatchMaterials", "BatchOperations"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("DELETE FROM Batches WHERE batch_id NOT IN ('B1', 'B 1')")
    conn.commit()
    replace_xlsx = write_batch_file(
        [
            ["B1", "P1", 8, "2026-10-20", "普通", "齐套", "", "trimmed-replaced", "未开工", "齐套"],
            ["B 1", "P 1", 15, "2026-10-20", "急件", "齐套", "", "spaced-replaced", "未开工", "齐套"],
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


def test_single_delete_route_minimal_closure_bulk_delete_isolation_replay_and_protection_priority(
    batch_client, monkeypatch
):
    import time

    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository
    from tests.workbench.identity_metadata_support import insert_row
    from web import public_token_registry

    client, conn = batch_client, batch_client.batch_conn
    for code in ("DEL-SINGLE", "DEL-BULK", "UNRELATED-HEAVY"):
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
    single_ref = ref_for(client, key="DEL-SINGLE")
    bulk_ref = ref_for(client, key="DEL-BULK")

    # 1) Public route POST /api/workbench/v1/entities/batch/<ref>/delete uses single_instance closure (no whole/entity scan).
    single_det = detail(client, single_ref)["data"]
    assert single_det["write_context"]["capabilities"]["batch.delete"] is True
    with monkeypatch.context() as bounded:
        bounded.setattr(
            WorkbenchBatchFactsRepository,
            "whole_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("whole_tables forbidden on single delete")),
        )
        bounded.setattr(
            WorkbenchBatchFactsRepository,
            "scoped_entity_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("scoped_entity_tables forbidden on single delete")),
        )
        del_resp = client.post(
            BASE + "/" + single_ref + "/delete",
            json=body(single_det["write_context"], {}, "single-delete-route-0001"),
        )
    assert del_resp.status_code == 200 and del_resp.get_json()["result"] == "committed"
    assert_error(client.get(BASE + "/" + single_ref), "entity_not_found", 404)

    # 2) Selected export + bulk-preview(delete) + bulk-confirm(delete) use scoped queries without scanning unrelated batches.
    snap_ref = list_data(client, query="DEL-BULK")["meta"]["snapshot_ref"]
    batch_ref_calls = []
    scoped_calls = []
    export_calls = []
    original_scoped_batch_refs = WorkbenchBatchFactsRepository.scoped_batch_refs
    original_closure = WorkbenchBatchFactsRepository.closure_batch_tables
    original_export = WorkbenchBatchFactsRepository.export_tables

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
            WorkbenchBatchFactsRepository,
            "whole_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("whole_tables forbidden on scoped delete/export")),
        )
        closure_guard.setattr(
            WorkbenchBatchFactsRepository,
            "scoped_entity_tables",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("scoped_entity_tables forbidden on scoped delete/export")),
        )
        closure_guard.setattr(
            WorkbenchBatchFactsRepository,
            "query_page_stage1",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("query_page_stage1 forbidden on scoped delete/export")),
        )
        closure_guard.setattr(WorkbenchBatchFactsRepository, "scoped_batch_refs", record_scoped_batch_refs)
        closure_guard.setattr(WorkbenchBatchFactsRepository, "closure_batch_tables", record_closure)
        closure_guard.setattr(WorkbenchBatchFactsRepository, "export_tables", record_export)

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

    # 4) Unified protection priority (layered bottom-up so every higher blocker overrides all lower ones):
    #    materials -> quantity_splits -> protected -> outsourcing.
    from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

    target_ref = ref_for(client)
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]

    def assert_delete_blocked(expected_cmd_sub, expected_policy_sub):
        det = detail(client, target_ref)["data"]
        wc = det["write_context"]
        assert wc["capabilities"]["batch.delete"] is False
        reasons = [r["message"] for r in wc["blocked_reasons"] if r["action"] == "batch.delete"]
        assert len(reasons) == 1 and expected_policy_sub in reasons[0]
        assert_row_policy(client, det)
        snap = list_data(client)["meta"]["snapshot_ref"]
        bulk_rej = client.post(
            BASE + "/bulk-preview",
            json={"scope": {}, "snapshot_ref": snap, "input": {"action": "delete", "refs": [target_ref], "patch": {}}},
        )
        err = assert_error(bulk_rej, "constraint_conflict", 409)
        assert expected_cmd_sub in err["error"]["message"]

    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES ('FREE-001','MAT1',5,0,'no')"
    )
    conn.commit()
    assert_delete_blocked("挂着物料需求", "挂着物料需求")

    BatchMaterialStageRepository(conn).record_split("FREE-001", "UNRELATED-HEAVY", 5, 1, "2026-10-08")
    conn.commit()
    assert_delete_blocked("数量拆分记录", "数量拆分记录")

    from tests.workbench.plan_catalog_support import insert_schedule_row

    conn.execute("UPDATE BatchOperations SET setup_hours = 0 WHERE id = ?", (op_id,))
    insert_schedule_row(conn, 9, op_id, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    conn.commit()
    assert_delete_blocked("已经进了正式计划", "已有排产或报工记录")

    conn.execute(
        "INSERT INTO WorkbenchOutsourcingReceipts("
        "outsourcing_ref,target_kind,batch_ref,supplier_ref,origin_json,identity_json,created_at,"
        "latest_fact_ref,history_count,sent,planned,returned,confirmed_state,"
        "declared_operator,local_operator,reason,recorded_at"
        ") VALUES (?,'single',?,?,'{}','{}','2026-10-01T08:00:00',"
        "?,1,'2026-10-01T08:00:00','2026-10-03T08:00:00',NULL,'in_transit',"
        "'tester','tester','register','2026-10-01T08:00:00')",
        ("c" * 48, target_ref, ref_for(client, "supplier", "S1"), "d" * 48),
    )
    conn.commit()
    assert_delete_blocked("外协发出或回厂登记", "外协发出或回厂登记")


def test_chunked_rowid_union_reads_integer_pk_tables_identically_in_list_and_bulk_preview(
    batch_client,
):
    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    insert_row(conn, "Materials", dict(material_id="MAT2", name="aluminum", unit="kg", status="active"))
    insert_row(
        conn,
        "BatchOperations",
        dict(
            op_code="FREE-001_02",
            batch_id="FREE-001",
            seq=2,
            op_type_id="OT1",
            op_type_name="turning",
            source="internal",
            setup_hours=0,
            unit_hours=1,
        ),
    )
    conn.commit()

    source_ref = ref_for(client)
    op_refs = [op["ref"] for op in detail(client, source_ref)["data"]["operations"]]
    assert len(op_refs) == 2
    mat_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT1"),
                    "operation_ref": op_refs[0],
                    "required_quantity": 10,
                    "available_quantity": 4,
                    "arrivals": [{"arrival_date": "2026-10-08", "quantity": 6}],
                },
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT2"),
                    "operation_ref": op_refs[1],
                    "required_quantity": 8,
                    "available_quantity": 2,
                    "arrivals": [{"arrival_date": "2026-10-09", "quantity": 6}],
                },
            ],
        },
        key="chunked-rowid-materials-001",
        ref=source_ref,
    )
    assert mat_resp.status_code == 200, mat_resp.get_json()

    refs = sorted([source_ref, ref_for(client, key="B1")])
    repo = WorkbenchBatchFactsRepository(conn)
    baseline_closure = repo.closure_batch_tables(refs)
    assert len(baseline_closure["BatchOperations"]) == 3
    assert len(baseline_closure["BatchMaterials"]) == 3
    assert len(baseline_closure["BatchMaterialStages"]) == 2
    whole = repo.whole_tables()
    for table in (
        "Batches",
        "BatchOperations",
        "BatchMaterials",
        "BatchMaterialStages",
        "BatchMaterialArrivals",
        "BatchQuantitySplits",
        "outsourcing_receipt_counts",
        "BatchExternalContexts",
    ):
        assert baseline_closure[table] == whole[table]

    baseline_list = list_data(client)["data"]
    baseline_preview = preview(client, "update", refs=refs, patch={"remark": "chunked-check"})
    assert baseline_preview["count"] == 2
    listed_by_ref = {
        row["ref"]: {k: v for k, v in row.items() if k != "write_context"}
        for row in baseline_list["entities"]
    }
    preview_before_by_ref = {
        row["entity_ref"]: {
            k: v for k, v in row["before"].items() if k not in ("write_context", "operations")
        }
        for row in baseline_preview["rows"]
    }
    assert preview_before_by_ref == listed_by_ref
    source_before = next(row["before"] for row in baseline_preview["rows"] if row["entity_ref"] == source_ref)
    assert [op["ref"] for op in source_before["operations"]] == op_refs


def test_import_preview_reports_formula_cell_error_once_without_duplicate_code_prefix(batch_client):
    from io import BytesIO

    import openpyxl

    from core.models.workbench_batch_file import FILE_HEADERS

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(FILE_HEADERS))
    sheet.append(["FORMULA-B1", "P1", "=1+1", "2026-10-20", "普通", "齐套", "", ""])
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


def test_foreign_and_piece_material_stage_bindings_block_delete_sync_and_copy(batch_client):
    """外批反向引用阻断目标批删除与工艺同步且文案统一，目标批复制不继承外批引用；本批分件坏自绑阻断工艺同步与批量复制。"""
    from core.services.workbench.batch.facts import (
        FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED,
        FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED,
        MATERIAL_STAGE_SYNC_BLOCKED,
    )
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE Materials SET status='active' WHERE material_id='MAT1'")
    conn.execute("UPDATE PartOperations SET source='internal',supplier_id=NULL,ext_group_id=NULL,setup_hours=0,unit_hours=1 WHERE part_no='P1'")
    insert_row(conn, "Batches", {"batch_id": "STAGE-TARGET", "part_no": "P1", "part_name": "part",
                                 "quantity": 5, "due_date": "2026-10-18", "priority": "normal", "ready_status": "yes"})
    insert_row(conn, "BatchOperations", {"op_code": "STAGE-TARGET_01", "batch_id": "STAGE-TARGET", "seq": 1,
                                         "op_type_id": "OT1", "op_type_name": "turning", "source": "internal",
                                         "setup_hours": 0, "unit_hours": 1, "machine_id": "M1", "operator_id": "O1"})
    target_op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code='STAGE-TARGET_01'").fetchone()[0]
    conn.execute(
        "INSERT INTO BatchMaterials(id, batch_id, material_id, required_qty, available_qty, ready_status) "
        "VALUES (99301, 'FREE-001', 'MAT1', 5, 5, 'yes')"
    )
    conn.execute("INSERT INTO BatchMaterialStages(requirement_id, operation_id) VALUES (99301, ?)", (target_op_id,))
    conn.commit()

    target_ref = ref_for(client, key="STAGE-TARGET")
    target_det = detail(client, target_ref)
    target_entity = target_det["data"]
    assert target_entity["relationships"]["foreign_material_stage_bound"] is True
    assert target_entity["relationships"]["material_stage_bound"] is False
    assert target_entity["write_context"]["capabilities"]["batch.delete"] is False
    assert target_entity["write_context"]["capabilities"]["batch.sync_confirm"] is False
    assert {"action": "batch.delete", "message": FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED} in target_entity["write_context"]["blocked_reasons"]
    assert {"action": "batch.sync_confirm", "message": FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED} in target_entity["write_context"]["blocked_reasons"]
    assert_row_policy(client, target_entity)

    del_resp = client.post(
        BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "delete", "refs": [target_ref], "patch": {}},
        },
    )
    assert assert_error(del_resp, "constraint_conflict", 409)["error"]["message"] == FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED
    sync_resp = client.post(
        BASE + "/" + target_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": target_det["meta"]["snapshot_ref"]},
    )
    assert assert_error(sync_resp, "constraint_conflict", 409)["error"]["message"] == FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED

    # 目标批复制预览与提交结果都不继承外批反向引用。
    copy_prev = preview(client, "copy", [target_ref])
    after_copy = copy_prev["rows"][0]["after"]
    assert after_copy["relationships"]["material_stage_bound"] is False
    assert after_copy["relationships"]["foreign_material_stage_bound"] is False
    copied_resp = confirm(client, copy_prev, key="foreign-stage-copy-01")
    assert copied_resp.status_code == 200, copied_resp.get_json()
    copied_det = detail(client, copied_resp.get_json()["data"]["items"][0]["entity_ref"])["data"]
    _assert_copy_preview_matches_commit(after_copy, copied_det)

    # 本批需求指向本批分件工序（坏自绑）：阻断工艺同步与批量复制，详情与摘要均报 material_stage_invalid。
    insert_row(conn, "BatchOperations", {"op_code": "FREE-001_02_1", "batch_id": "FREE-001", "piece_id": "1", "seq": 2,
                                         "op_type_id": "OT1", "op_type_name": "turning", "source": "internal",
                                         "setup_hours": 0, "unit_hours": 1, "machine_id": "M1", "operator_id": "O1"})
    piece_op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code='FREE-001_02_1'").fetchone()[0]
    conn.execute("UPDATE BatchMaterialStages SET operation_id=? WHERE requirement_id=99301", (piece_op_id,))
    conn.commit()
    free_ref = ref_for(client, key="FREE-001")
    free_det = detail(client, free_ref)
    assert free_det["data"]["relationships"]["material_stage_bound"] is True
    assert free_det["data"]["write_context"]["capabilities"]["batch.sync_confirm"] is False
    assert {"action": "batch.sync_confirm", "message": MATERIAL_STAGE_SYNC_BLOCKED} in free_det["data"]["write_context"]["blocked_reasons"]
    assert any(item["code"] == "material_stage_invalid" for item in free_det["data"]["issues"])
    assert any(item["code"] == "material_stage_invalid" for item in free_det["data"]["materials"]["requirements"][0]["issues"])
    piece_copy_resp = client.post(
        BASE + "/bulk-preview",
        json={
            "scope": {},
            "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
            "input": {"action": "copy", "refs": [free_ref], "patch": {}},
        },
    )
    assert_error(piece_copy_resp, "material_stage_invalid", 409)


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
        raw = write_batch_file([["FREE-001", "P1", qty, "", "普通", ready_text, "", "keep-hidden", "未开工", "齐套"]])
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
    sparse_raw = write_batch_file([["FREE-001", "P1", "5", "", "", "", "", ""]])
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
    full_raw = write_batch_file([["FREE-001", "P1", "5", "", "普通", "齐套", "", "keep-hidden", "未开工", "齐套"]])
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
            ["FREE-001", "P1", 8, "", "", "", "", ""],
            ["B1", "", "", "", "", "", "", ""],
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


def test_merged_external_group_template_sync_repreview_reports_unchanged(batch_client):
    """合并外协工序模板同步后立即重预检，应报 updated=0、unchanged=2（不因遗留 ext_days 误报变更）。"""
    from tests.workbench.identity_metadata_support import insert_row

    client, conn = batch_client, batch_client.batch_conn
    conn.execute("UPDATE OpTypes SET category='external' WHERE op_type_id='OT1'")
    conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='S1'")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S1', 'OT1')")
    conn.execute(
        "UPDATE PartOperations SET source='external', supplier_id='S1', ext_days=1.0, ext_group_id='EG1' "
        "WHERE part_no='P1' AND seq=1"
    )
    insert_row(
        conn,
        "PartOperations",
        dict(
            part_no="P1",
            seq=2,
            op_type_id="OT1",
            op_type_name="turning",
            source="external",
            supplier_id="S1",
            ext_days=1.0,
            ext_group_id="EG1",
            status="active",
        ),
    )
    conn.execute(
        "UPDATE ExternalGroups SET part_no='P1', start_seq=1, end_seq=2, merge_mode='merged', "
        "total_days=4.5, supplier_id='S1' WHERE group_id='EG1'"
    )
    _confirm_part_template(conn)
    conn.commit()

    batch_ref = ref_for(client)
    first_ctx = detail(client)
    first_preview = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": first_ctx["meta"]["snapshot_ref"]},
    )
    assert first_preview.status_code == 200, first_preview.get_json()
    confirmed = confirm(
        client,
        first_preview.get_json()["data"],
        path="/" + batch_ref + "/sync-confirm",
        key="merged-ext-sync-repreview-001",
    )
    assert confirmed.status_code == 200, confirmed.get_json()

    second_ctx = detail(client)
    repreview = client.post(
        BASE + "/" + batch_ref + "/sync-preview",
        json={"input": {}, "snapshot_ref": second_ctx["meta"]["snapshot_ref"]},
    )
    assert repreview.status_code == 200, repreview.get_json()
    data = repreview.get_json()["data"]
    assert data["change_counts"] == {"added": 0, "removed": 0, "updated": 0, "unchanged": 2}, data
    assert [row["after"]["external_days"] for row in data["changes"]] == [None, None]
    assert [row["after"]["external_group"]["total_days"] for row in data["changes"]] == [4.5, 4.5]


def test_batch_append_import_skips_existing_without_validating_other_columns_or_loading_relations(batch_client):
    """补充裁决 3 + OD 08：append 遇到已有批次直接标 skipped（不校验其余业务列、不拉重关联），重复批次号仍拒。"""
    import io
    import json

    from core.services.workbench.batch.file_codec import write_batch_file

    client, conn = batch_client, batch_client.batch_conn
    snap_ref = list_data(client)["meta"]["snapshot_ref"]
    # 1) 已有批次 B1 在 append 模式下即使图号不存在、数量非法、交期/优先级乱填，也直接跳过；新批 NEW-APP-01 照常校验通过。
    content = write_batch_file([
        ["B1", "NO-SUCH-PART", -999, "not-a-date", "乱填优先级", "乱填齐套", "bad", "任意备注"],
        ["NEW-APP-01", "P1", 12, "2026-10-20", "急件", "未齐套", "", "新批次"],
    ])
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        resp = client.post(
            BASE + "/import-preview",
            data={
                "mode": "append",
                "scope": json.dumps({}),
                "snapshot_ref": snap_ref,
                "file": (io.BytesIO(content), "append.xlsx"),
            },
            content_type="multipart/form-data",
        )
    finally:
        conn.set_trace_callback(None)
    assert resp.status_code == 200, resp.get_json()
    doc = resp.get_json()["data"]
    assert doc["can_confirm"] is True, doc
    skipped_row, created_row = doc["rows"]
    assert skipped_row["action"] == "skipped" and skipped_row["errors"] == []
    assert skipped_row["entity_ref"] == ref_for(client, "batch", "B1")
    assert created_row["action"] == "create" and created_row["errors"] == []
    heavy_tables = ("BatchOperations", "BatchExternalContexts", "WorkbenchOutsourcingReceipts", "OperationExecutionStates", "BatchMaterials")
    assert not any(table in sql for sql in queries for table in heavy_tables)

    # 2) 文件内重复批次号在 append 模式下依然必须拒绝。
    dup_content = write_batch_file([
        ["B1", "", "", "", "", "", "", ""],
        ["B1", "", "", "", "", "", "", ""],
    ])
    dup_resp = client.post(
        BASE + "/import-preview",
        data={
            "mode": "append",
            "scope": json.dumps({}),
            "snapshot_ref": snap_ref,
            "file": (io.BytesIO(dup_content), "dup-append.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert dup_resp.status_code == 200, dup_resp.get_json()
    dup_doc = dup_resp.get_json()["data"]
    assert dup_doc["can_confirm"] is False
    assert dup_doc["rows"][0]["action"] == "skipped"
    assert dup_doc["rows"][1]["action"] == "rejected"
    assert "重复批次号" in dup_doc["rows"][1]["errors"][0]


def test_batch_remark_only_updates_skip_heavy_relation_queries_and_expired_export_ref_returns_snapshot_stale(batch_client):
    """OD 08 + R3 MINOR 4：仅改备注/优先级（表单与覆盖导入）不查重关联；export_ref 过期统一返回 snapshot_stale。"""
    import io
    import json

    from core.services.workbench.batch.file_codec import write_batch_file

    client, conn = batch_client, batch_client.batch_conn
    free_ref = ref_for(client, "batch", "FREE-001")
    snap_ref = list_data(client)["meta"]["snapshot_ref"]
    heavy_tables = ("BatchOperations", "BatchExternalContexts", "WorkbenchOutsourcingReceipts", "BatchQuantitySplits", "OperationExecutionStates")

    # 1) 覆盖导入仅改备注：SQL 源头不拉重关联。
    content = write_batch_file([["FREE-001", "", "", "", "", "", "", "仅改备注"]])
    import_queries = []
    conn.set_trace_callback(import_queries.append)
    try:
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
    finally:
        conn.set_trace_callback(None)
    assert preview_resp.status_code == 200, preview_resp.get_json()
    assert preview_resp.get_json()["data"]["rows"][0]["action"] == "update"
    assert not any(table in sql for sql in import_queries for table in heavy_tables)

    # 2) 单批表单仅改备注：不拉重关联。
    token = detail(client, free_ref)["data"]["write_context"]["write_token"]
    form_queries = []
    conn.set_trace_callback(form_queries.append)
    try:
        update_resp = client.post(
            BASE + "/" + free_ref + "/update",
            json={"request_key": "remark-only-no-heavy-001", "write_token": token, "input": {"fields": {"remark": "表单只改备注"}}},
        )
    finally:
        conn.set_trace_callback(None)
    assert update_resp.status_code == 200, update_resp.get_json()
    assert not any(table in sql for sql in form_queries for table in heavy_tables)

    # 3) 导出下载 export_ref 未命中/过期统一返回 409 snapshot_stale。
    assert_error(client.get(BASE + "/export", query_string={"export_ref": "expired-export-token"}), "snapshot_stale", 409)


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
            ["FREE-001", "P1", 9, "", "", "", "", ""],
            ["NOMAT-001", "P1", 5, "", "", "齐套", "", ""],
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
    mat_ready_resp = post_preview([["WITHMAT-001", "P1", 5, "", "", "齐套", "", ""]], "withmat-ready.xlsx")
    assert mat_ready_resp.status_code == 200, mat_ready_resp.get_json()
    mat_ready_doc = mat_ready_resp.get_json()["data"]
    assert mat_ready_doc["can_confirm"] is False
    assert mat_ready_doc["rows"][0]["action"] == "rejected"
    assert "按物料需求计算" in mat_ready_doc["rows"][0]["errors"][0]

    # 3) 数量列填上标 "²"：预检正常返回 200 行级错误（绝不 500）。
    sup_resp = post_preview([["NOMAT-001", "P1", "²", "", "", "", "", ""]], "superscript-qty.xlsx")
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
            eq_resp = post_preview([["NOMAT-001", "P1", text_qty, "", "", "", "", ""]], f"eq-{text_qty}.xlsx", snap_ref=eq_snap_ref)
        finally:
            conn.set_trace_callback(None)
        assert eq_resp.status_code == 200, eq_resp.get_json()
        eq_doc = eq_resp.get_json()["data"]
        assert eq_doc["can_confirm"] is True
        assert eq_doc["rows"][0]["action"] == "unchanged"
        assert not any(table in sql for sql in queries for table in heavy_tables)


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


def test_batch_bad_ticket_step0_runs_no_domain_sql_and_protected_batch_beats_stale_write(batch_client):
    """第 0 步错票不碰任何批次领域表；受保护批次拿旧版本写票删批/改量时，层 ② 永久保护先于层 ③ 核票。"""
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

    # 2. 在 FREE-001 已拿合法写票（含 update/delete 能力）之后，将其工序排入正式计划使其受保护且事实版本漂移：
    #    锁内层 ② 永久保护（require_unreferenced）先于层 ③ 核票（stale_write）拒绝 constraint_conflict。
    from tests.workbench.plan_catalog_support import insert_schedule_row

    free_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001' ORDER BY seq LIMIT 1").fetchone()[0]
    conn.execute("UPDATE BatchOperations SET setup_hours=0.0, unit_hours=0.5 WHERE id=?", (free_op_id,))
    insert_schedule_row(
        conn, 7, free_op_id, "2026-09-10T08:00:00", "2026-09-10T10:00:00", machine_id="M1", operator_id="O1"
    )
    conn.commit()
    del_resp = post(client, "delete", {}, context=stale_ctx, key="batch-protected-del-stale-01", ref=free_ref)
    assert_error(del_resp, "constraint_conflict", 409)
    qty_resp = post(
        client,
        "update",
        {"fields": {"quantity": 99}},
        context=stale_ctx,
        key="batch-protected-qty-stale-01",
        ref=free_ref,
    )
    assert_error(qty_resp, "constraint_conflict", 409)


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
                }
            ],
        },
        context=det["write_context"],
        key="m1-unit-bad-type-03",
        ref=batch_ref,
    )
    assert_error(bad_unit, "invalid_input", 422)
    assert bad_unit.get_json()["error"]["fields"][0]["path"] == "rows.0.unit"


def test_batch_overwrite_import_parses_invalid_quantity_cell_once(batch_client, monkeypatch):
    """overwrite 模式非法数量单元格在 import_preview_filter 解析失败并缓存，preview 行检查不二次解析。"""
    from core.services.common import excel_validators
    from core.services.workbench.batch import files as batch_files_mod
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    conn = batch_client.batch_conn
    file_svc = WorkbenchBatchFileService(conn)
    reader = BatchFacts(conn, material_day=date.today().isoformat())
    raw = write_batch_file([["FREE-001", "P1", "not-a-number", "", "", "", "", ""]])
    parsed = file_svc.read(raw, "overwrite")

    calls = []
    orig_parse = batch_files_mod.parse_required_int

    def counted_parse(*args, **kwargs):
        calls.append(args[0])
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(batch_files_mod, "parse_required_int", counted_parse)
    monkeypatch.setattr(excel_validators, "parse_required_int", counted_parse)
    doc = file_svc.preview(
        BatchFactScope(reader, mode="import_preview", query_filter=file_svc.import_preview_filter(parsed, "overwrite")),
        "overwrite",
        parsed,
    )
    assert doc["can_confirm"] is False and doc["rows"][0]["errors"]
    assert calls == ["not-a-number"]


def test_single_and_closure_batch_tables_exclude_unreferenced_resources_and_materials(batch_client):
    """单批与闭包读取只按实际引用所有者取设备/人员/物料及活跃身份，20 台无关设备与 20 项无关物料零膨胀，且 extra_refs 支持仅换人员与新增物料引用。"""
    from data.repositories.workbench_batch_facts_repo import WorkbenchBatchFactsRepository

    client, conn = batch_client, batch_client.batch_conn
    for idx in range(1, 21):
        mid = f"UNREL-M{idx:02d}"
        oid = f"UNREL-O{idx:02d}"
        mat_id = f"UNREL-MAT{idx:02d}"
        conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')", (mid, mid))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'OT1')", (mid,))
        conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')", (oid, oid))
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (oid, mid))
        conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES (?,'OT1')", (oid,))
        conn.execute("INSERT INTO Materials(material_id,name,unit,status) VALUES (?,?,'件','active')", (mat_id, mat_id))
    conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O-SWAP','swap-op','active')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O-SWAP','M1')")
    conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O-SWAP','OT1')")
    conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O-NOAUTH','noauth-op','active')")
    conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O-NOAUTH','OT1')")
    conn.execute("INSERT INTO Materials(material_id,name,unit,status) VALUES ('MAT-EXTRA','extra-mat','kg','active')")
    conn.execute(
        "UPDATE BatchOperations SET machine_id='M1', operator_id='O1', setup_hours=0.5, unit_hours=1.0 "
        "WHERE op_code='FREE-001_01'"
    )
    conn.commit()

    free_ref = ref_for(client, key="FREE-001")
    repo = WorkbenchBatchFactsRepository(conn)
    resolved_free = repo.active_batch_with_identity_by_ref(free_ref)
    assert resolved_free is not None
    free_identity, batch_row = resolved_free

    for loaded in (
        repo.single_batch_tables(batch_row, free_identity, include_template=True),
        repo.closure_batch_tables([free_ref]),
    ):
        assert [row["machine_id"] for row in loaded["Machines"]] == ["M1"]
        assert [row["machine_id"] for row in loaded["MachineOpTypes"]] == ["M1"]
        assert [row["operator_id"] for row in loaded["Operators"]] == ["O1"]
        assert loaded["Materials"] == []
        assert not any(str(row["entity_key"]).startswith("UNREL-") for row in loaded["WorkbenchEntityRefs"])
        assert all(row["active"] == 1 for row in loaded["WorkbenchEntityRefs"])

    op_ref = detail(client, free_ref)["data"]["operations"][0]["ref"]
    # 仅换人员（未传 machine_ref）：未授权给原设备 M1 的人员被拒绝，已授权给 M1 的人员通过 extra_refs 成功保存。
    denied = post(
        client,
        "operation_update",
        {"operation_ref": op_ref, "fields": {"operator_ref": ref_for(client, "operator", "O-NOAUTH")}},
        key="closure-op-noauth-001",
        ref=free_ref,
    )
    assert "未被配置为可操作设备“M1”" in assert_error(denied, "invalid_input", 422)["error"]["message"]

    swapped = post(
        client,
        "operation_update",
        {"operation_ref": op_ref, "fields": {"operator_ref": ref_for(client, "operator", "O-SWAP")}},
        key="closure-op-swap-0001",
        ref=free_ref,
    )
    assert swapped.status_code == 200, swapped.get_json()
    assert detail(client, free_ref)["data"]["operations"][0]["resources"]["operator"]["business_code"] == "O-SWAP"

    added_mat = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [
                {
                    "row_key": None,
                    "material_ref": ref_for(client, "material", "MAT-EXTRA"),
                    "required_quantity": 5,
                    "available_quantity": 5,
                }
            ],
        },
        key="closure-mat-extra-001",
        ref=free_ref,
    )
    assert added_mat.status_code == 200, added_mat.get_json()
    assert [row["business_code"] for row in detail(client, free_ref)["data"]["materials"]["requirements"]] == ["MAT-EXTRA"]


def test_entity_ref_point_lookups_hit_ref_unique_index_preserve_tombstones_and_skip_seeded_pairs(batch_client, monkeypatch):
    """R1-MAJ-2 + R1-OD-20 + R1-OD-7/9：按 ref 查询走 WorkbenchEntityRefs 的 ref 唯一索引而非 kind 索引，保留活跃与墓碑，且 seed_rows 已含活跃对不再重查。"""
    client, conn = batch_client, batch_client.batch_conn
    _insert_row(conn, "Batches", {"batch_id": "TOMB-REF-01", "part_no": "P1", "part_name": "Part 1", "quantity": 4, "ready_status": "yes"})
    conn.commit()
    tomb_ref = ref_for(client, "batch", "TOMB-REF-01")
    conn.execute("DELETE FROM Batches WHERE batch_id='TOMB-REF-01'")
    conn.commit()

    free_ref = ref_for(client, "batch", "FREE-001")
    part_ref = ref_for(client, "part", "P1")
    op_swap_ref = ref_for(client, "operator", "O1")
    repo = _WorkbenchBatchFactsRepository(conn)
    resolved_free = repo.active_batch_with_identity_by_ref(free_ref)
    assert resolved_free is not None
    free_identity, batch_row = resolved_free

    captured_queries = []
    orig_fetchall = _WorkbenchBatchFactsRepository.fetchall

    def trace_fetchall(self, sql, params=()):
        captured_queries.append((sql, params))
        return orig_fetchall(self, sql, params)

    with monkeypatch.context() as mp:
        mp.setattr(_WorkbenchBatchFactsRepository, "fetchall", trace_fetchall)
        scoped_refs = repo.scoped_batch_refs([free_ref, tomb_ref, free_ref])["WorkbenchEntityRefs"]
        import_tables = repo.import_apply_tables(
            batch_refs=[free_ref, tomb_ref],
            part_refs=[part_ref, part_ref],
            create_codes=[],
        )
        closure_tables = repo.closure_batch_tables([free_ref])
        single_tables = repo.single_batch_tables(batch_row, free_identity, extra_refs=[op_swap_ref, free_ref])

    assert {(row["entity_key"], row["active"]) for row in scoped_refs} == {("FREE-001", 1), ("TOMB-REF-01", 0)}
    assert {(row["kind"], row["entity_key"], row["active"]) for row in import_tables["WorkbenchEntityRefs"]} == {
        ("batch", "FREE-001", 1),
        ("batch", "TOMB-REF-01", 0),
        ("part", "P1", 1),
    }
    assert [row["batch_id"] for row in import_tables["Batches"]] == ["FREE-001"]

    ref_queries = [
        (sql, params)
        for sql, params in captured_queries
        if 'CROSS JOIN "WorkbenchEntityRefs" AS r ON r.ref = j.value' in sql
    ]
    assert len(ref_queries) >= 4
    for sql, params in ref_queries:
        plan_details = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
        assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in plan_details), (sql, plan_details)
        assert not any(
            "(kind=" in step
            or "idx_workbench_refs_kind" in step
            or "idx_wb_execution_resource_history" in step
            or "SCAN r" in step
            or "SCAN WorkbenchEntityRefs" in step
            for step in plan_details
        ), (sql, plan_details)

    pair_queries = [
        json.loads(params[0])
        for sql, params in captured_queries
        if "json_extract(p.value, '$[0]')" in sql
    ]
    assert len(pair_queries) == 2
    # closure_batch_tables 与 single_batch_tables 均已由 seed_rows 持有活跃 ("batch", "FREE-001")，且 extra_refs 持有 ("operator", "O1")，均不再重查。
    assert ["batch", "FREE-001"] not in pair_queries[0]
    assert ["batch", "FREE-001"] not in pair_queries[1]
    assert ["operator", "O1"] not in pair_queries[1]
    assert any(row["kind"] == "batch" and row["entity_key"] == "FREE-001" for row in closure_tables["WorkbenchEntityRefs"])
    assert sum(row["kind"] == "batch" and row["entity_key"] == "FREE-001" for row in single_tables["WorkbenchEntityRefs"]) == 1
    assert any(row["kind"] == "operator" and row["entity_key"] == "O1" for row in single_tables["WorkbenchEntityRefs"])

    detail_sql = []
    conn.set_trace_callback(detail_sql.append)
    try:
        det_resp = detail(client, free_ref)
    finally:
        conn.set_trace_callback(None)
    assert det_resp["data"]["business_code"] == "FREE-001"
    entity_ref_sqls = [sql for sql in detail_sql if "WorkbenchEntityRefs" in sql]
    assert sum("WHERE ref = " in sql for sql in entity_ref_sqls) == 1, entity_ref_sqls
    assert not any('["batch", "FREE-001"]' in sql or '["batch","FREE-001"]' in sql for sql in entity_ref_sqls), entity_ref_sqls

    # 批次文件导入（R3-OD-2a）：read 单次去空白后，preview 复用共享 admit_stripped_batch_code 校验格式且不重复调用 batch_code 或 date_value。
    from core.services.workbench.batch import file_preview as _file_preview_mod

    admitted_codes = []
    orig_admit_code = _wb_batch_model.admit_stripped_batch_code

    def counted_admit_code(value, stripped, whitespace_message):
        admitted_codes.append((value, stripped))
        return orig_admit_code(value, stripped, whitespace_message)

    with monkeypatch.context() as date_mp:
        date_mp.setattr(
            _wb_batch_model,
            "date_value",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("导入预检不应二次调用 date_value")),
        )
        date_mp.setattr(
            _wb_batch_model,
            "batch_code",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("导入预检不应重复调用 batch_code 扫空白")),
        )
        date_mp.setattr(_file_preview_mod, "admit_stripped_batch_code", counted_admit_code)
        file_svc = _WorkbenchBatchFileService(conn)
        reader = _BatchFacts(conn, material_day=date.today().isoformat())
        xlsx = _write_batch_file(
            [
                ["\u3000B-WIDE\u3000", "P1", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
                ["\x85", "\x85", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
                ["B-CLEAN-DATE", "P1", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
            ]
        )
        parsed = file_svc.read(xlsx, "overwrite")
        filt = file_svc.import_preview_filter(parsed, "overwrite")
        assert filt["batch_codes"] == ("B-CLEAN-DATE", "\u3000B-WIDE\u3000")
        assert filt["part_nos"] == ("P1",)
        preview_doc = file_svc.preview(
            _BatchFactScope(reader, mode="import_preview", query_filter=filt),
            "overwrite",
            parsed,
        )
    assert ("\u3000B-WIDE\u3000", "B-WIDE") in admitted_codes
    assert ("B-CLEAN-DATE", "B-CLEAN-DATE") in admitted_codes
    assert preview_doc["rows"][0]["errors"] == ["批次号不能有首尾空格，请修正后重新导入。"]
    assert preview_doc["rows"][1]["errors"] == ["请将批次号和图号设为文本格式，保留前导零。"]
    assert preview_doc["rows"][2]["action"] == "create" and preview_doc["rows"][2]["errors"] == []
    assert preview_doc["rows"][2]["input"]["fields"]["due_date"] == "2026-10-20"
    assert preview_doc["rows"][2]["input"]["fields"]["ready_date"] == "2026-10-18"

    # R3-OD-10：BatchChangePreparation.copy 仅准入无 DDL CHECK 的可空存储字段，不再二次校验 quantity / priority / ready_status。
    with monkeypatch.context() as copy_mp:
        copy_mp.setattr(
            _wb_batch_model,
            "batch_quantity",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("复制存量批次不应二次调用 batch_quantity")),
        )
        copy_prev = preview(client, "copy", [free_ref])
    assert copy_prev["count"] == 1 and copy_prev["rows"][0]["after"]["business_code"] == "FREE-002"


