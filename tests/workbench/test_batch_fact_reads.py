"""批次事实读取：命令内复用与写后重读、计划成员按最新版本头、新批导入预检不读工序身份、整数主键分块并集，
单批与闭包只读实际引用的资源与物料，身份点查走唯一索引。"""

import json
from datetime import date

from core.models import workbench_batch as _wb_batch_model
from core.services.workbench.batch.facts import BatchFacts as _BatchFacts
from core.services.workbench.batch.file_codec import write_batch_file as _write_batch_file
from core.services.workbench.batch.files import WorkbenchBatchFileService as _WorkbenchBatchFileService
from core.services.workbench.batch.scope import BatchFactScope as _BatchFactScope
from data.repositories.workbench_batch_fact_reads import BatchFactReads as _BatchFactReads
from tests.workbench.batch_support import (
    assert_error,
    batch_database,
    delete_batch,
    detail,
    list_data,
    post,
    preview,
    ref_for,
)
from tests.workbench.identity_metadata_support import insert_row as _insert_row

_batch_fixture = batch_database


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


def test_plan_membership_follows_latest_version_heads_without_reading_plan_contents(batch_client):
    """批次在不在当前正式计划只看最新正式版的批次头：在 → 结构门拦“先撤出”；最新版不再含它 → 不在计划，删除与改结构放行。
    读成员不碰排产明细，旧版排产明细改动不影响批次快照指纹。"""
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.batch.facts import (
        BatchFacts,
        delete_blocker,
        index_relations,
        require_structure_editable,
        structure_blocker,
    )
    from core.services.workbench.batch.projection import BatchProjection
    from core.services.workbench.batch.scope import BatchFactScope
    from data.repositories.workbench_batch_membership_repo import PlanMemberships, WorkbenchBatchMembershipRepository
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
    assert facts['plan_memberships'] == PlanMemberships(7, {'B1': 'in_plan', 'FREE-001': 'in_plan'})
    assert not {'Schedule', 'WorkbenchPlanSourceRefs'} & facts.keys()
    batch = next(row for row in facts['Batches'] if row['batch_id'] == 'FREE-001')
    relations = index_relations(facts)['FREE-001']
    entity = BatchProjection(facts).entity(batch)
    assert relations['plan_membership'] == entity['plan_membership'] == {'state': 'in_plan', 'version': 7}
    with pytest.raises(WorkbenchCommandRejected, match='从当前计划撤出'):
        require_structure_editable(relations)
    assert not any('SELECT * FROM "Schedule"' in sql or
                   'SELECT * FROM WorkbenchPlanSourceRefs' in sql for sql in trace)
    before = BatchFactScope(reader).fingerprint()
    update_schedule_rows(conn, 6, where="op_id = ?", params=(op_id,), start_time="2026-09-09T08:30:00", sync_history=False)
    conn.commit()
    assert BatchFactScope(reader).fingerprint() == before
    insert_schedule_row(conn, 8, 31, "2026-09-09T10:00:00", "2026-09-09T11:00:00", machine_id="M1", operator_id="O1")
    conn.commit()
    assert BatchFactScope(reader).fingerprint() != before
    assert WorkbenchBatchMembershipRepository(conn).plan_memberships() == PlanMemberships(8, {'B1': 'in_plan'})
    relations = index_relations(BatchFactScope(reader).load())['FREE-001']
    assert relations['plan_membership'] == {'state': 'not_in_plan', 'version': 8}
    assert structure_blocker(relations) is None and delete_blocker(relations) is None


def test_import_preview_of_new_batches_reads_no_operation_identity(batch_client):
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.file_codec import write_batch_file
    from core.services.workbench.batch.files import WorkbenchBatchFileService
    from core.services.workbench.batch.scope import BatchFactScope

    conn = batch_client.batch_conn
    file_svc = WorkbenchBatchFileService(conn)
    parsed = file_svc.read(
        write_batch_file([["NEW-001", None, "P1", 5, "2026-10-20", "普通", "齐套", "", "", "未开工", "齐套"]]),
        "overwrite",
    )
    reader, trace = BatchFacts(conn, material_day=date.today().isoformat()), []
    scope = BatchFactScope(
        reader,
        mode="import_preview",
        query_filter=file_svc.import_preview_filter(parsed, "overwrite"),
    )
    conn.set_trace_callback(trace.append)
    try:
        facts = scope.load()
    finally:
        conn.set_trace_callback(None)
    assert facts["BatchOperations"] == [] and facts["operation_refs"] == {} and facts["plan_memberships"].states == {}
    assert not any("FROM Schedule" in sql for sql in trace), trace


def test_chunked_rowid_union_reads_integer_pk_tables_identically_in_list_and_bulk_preview(
    batch_client,
):
    from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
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
    repo = WorkbenchBatchClosureRepository(conn)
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


def test_single_and_closure_batch_tables_exclude_unreferenced_resources_and_materials(batch_client):
    """单批与闭包读取只按实际引用所有者取设备/人员/物料及活跃身份，20 台无关设备与 20 项无关物料零膨胀，且 extra_refs 支持仅换人员与新增物料引用。"""
    from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
    from data.repositories.workbench_batch_single_repo import WorkbenchSingleBatchRepository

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
    repo = WorkbenchSingleBatchRepository(conn)
    resolved_free = repo.active_batch_with_identity_by_ref(free_ref)
    assert resolved_free is not None
    free_identity, batch_row = resolved_free

    for loaded in (
        repo.single_batch_tables(batch_row, free_identity, include_template=True),
        WorkbenchBatchClosureRepository(conn).closure_batch_tables([free_ref]),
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
                    "operation_ref": None,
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
    delete_batch(conn, "TOMB-REF-01")

    free_ref = ref_for(client, "batch", "FREE-001")
    part_ref = ref_for(client, "part", "P1")
    op_swap_ref = ref_for(client, "operator", "O1")
    facts = _BatchFacts(conn, material_day=date.today().isoformat())
    resolved_free = facts.single.active_batch_with_identity_by_ref(free_ref)
    assert resolved_free is not None
    free_identity, batch_row = resolved_free

    captured_queries = []
    orig_fetchall = _BatchFactReads.fetchall

    def trace_fetchall(self, sql, params=()):
        captured_queries.append((sql, params))
        return orig_fetchall(self, sql, params)

    with monkeypatch.context() as mp:
        mp.setattr(_BatchFactReads, "fetchall", trace_fetchall)
        scoped_refs = facts.listing.scoped_batch_refs([free_ref, tomb_ref, free_ref])["WorkbenchEntityRefs"]
        import_tables = facts.entry.import_apply_tables(
            batch_refs=[free_ref, tomb_ref],
            part_refs=[part_ref, part_ref],
            create_codes=[],
            create_plan_parts=[],
        )
        closure_tables = facts.closures.closure_batch_tables([free_ref])
        single_tables = facts.single.single_batch_tables(batch_row, free_identity, extra_refs=[op_swap_ref, free_ref])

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

    # 批次文件导入（R3-OD-2a）：编号格原样交给预检，新增行的批次号过建批的同一道编号准入（只填空白、首尾空白都点名拒绝），
    # 且不重复调用 date_value。
    with monkeypatch.context() as date_mp:
        date_mp.setattr(
            _wb_batch_model,
            "date_value",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("导入预检不应二次调用 date_value")),
        )
        file_svc = _WorkbenchBatchFileService(conn)
        reader = _BatchFacts(conn, material_day=date.today().isoformat())
        xlsx = _write_batch_file(
            [
                ["\u3000B-WIDE\u3000", None, "P1", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
                ["\x85", None, "\x85", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
                ["B-CLEAN-DATE", None, "P1", 5, "2026-10-20", "普通", "齐套", "2026-10-18", "ok", "未开工", "齐套"],
            ]
        )
        parsed = file_svc.read(xlsx, "overwrite")
        filt = file_svc.import_preview_filter(parsed, "overwrite")
        assert filt["batch_codes"] == ("B-CLEAN-DATE", "\x85", "\u3000B-WIDE\u3000")
        assert filt["part_nos"] == ("P1", "\x85")
        preview_doc = file_svc.preview(
            _BatchFactScope(reader, mode="import_preview", query_filter=filt),
            "overwrite",
            parsed,
        )
    assert preview_doc["rows"][0]["errors"] == ["批次号不能有首尾空格，请修正后重新导入。"]
    assert preview_doc["rows"][1]["errors"] == ["批次号只填了空格。要按“计划号-图号”生成批次号就留空，否则请填写正式批号。"]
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
