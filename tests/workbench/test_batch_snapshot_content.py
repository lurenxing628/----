"""Batch snapshots bind unified source revisions and material evaluation day."""

import json
from datetime import datetime

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text, unpacked
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.source_revisions import BATCH_SOURCE_KEYS, read_source_revisions
from data.repositories.external_group_repo import ExternalGroupRepository
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.workbench_batch_membership_repo import WorkbenchBatchMembershipRepository
from tests.workbench.batch_support import batch_database, ref_for

_batch_fixture = batch_database


def test_batch_snapshot_binds_source_revisions_and_material_day_without_rescanning(batch_client):
    conn = batch_client.batch_conn
    reader = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    bound = []
    with reader.facts.detached_read_snapshot(bind=bound.append) as scope:
        fingerprint = scope.fingerprint()
        # 读快照的指纹就是绑定时算好的那一串，作用域原样交回，不再序列化第二遍。
        assert fingerprint is bound[0]
        facts = scope.load()
        restored = unpacked(json.loads(fingerprint))
        assert isinstance(restored, list) and len(restored) == 3
        version, revisions, material_day = restored
        assert version == "batch-facts-v3"
        assert set(revisions) == set(BATCH_SOURCE_KEYS)
        assert revisions == facts["revisions"]
        assert material_day == facts["material_day"]
        trace = []
        conn.set_trace_callback(trace.append)
        try:
            assert scope.fingerprint() == fingerprint
        finally:
            conn.set_trace_callback(None)
        assert trace == []

    expected = read_source_revisions(conn, BATCH_SOURCE_KEYS)
    assert "production_input_receipts" not in expected
    assert "workbench_shift_profiles" not in expected
    assert "workbench_entity_refs" not in expected
    assert BatchFactScope(reader.facts).fingerprint() == content_text(["batch-facts-v3", expected, facts["material_day"]])
    conn.execute(
        "INSERT INTO WorkbenchCommandReceipts(request_key,receipt_ref,action,context_ref,input_json,outcome_json) "
        "VALUES ('batch-noop-00001',?,'batch.update','ctx','{}','{\"result\":\"unchanged\"}')",
        ("a" * 32,),
    )
    conn.execute(
        "INSERT INTO WorkbenchCommandReceipts(request_key,receipt_ref,action,context_ref,input_json,outcome_json) "
        "VALUES ('batch-committed-01',?,'op_type.create','ctx','{}','{\"result\":\"committed\"}')",
        ("b" * 32,),
    )
    conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) "
        "VALUES ('SP-UNRELATED','Unrelated shift','2026-09-01',1)"
    )
    conn.commit()
    assert BatchFactScope(reader.facts).fingerprint() == fingerprint
    conn.execute("UPDATE Batches SET remark='updated' WHERE batch_id='FREE-001'")
    conn.commit()
    assert BatchFactScope(reader.facts).fingerprint() != fingerprint


def test_single_batch_template_detail_scales_past_sqlite_variable_limit_and_retains_history(batch_client):
    conn = batch_client.batch_conn
    op_repo = PartOperationRepository(conn)
    group_repo = ExternalGroupRepository(conn)
    deleted_count = 34000

    with TransactionManager(conn).transaction():
        group_repo.create(
            {
                "group_id": "EG-HIST",
                "part_no": "P1",
                "start_seq": 2,
                "end_seq": 2,
                "merge_mode": "separate",
                "total_days": 1.0,
                "supplier_id": "S1",
                "remark": None,
            }
        )
        group_repo.delete_for_part("P1", "EG-HIST")
        group_repo.create(
            {
                "group_id": "EG-HIST",
                "part_no": "P1",
                "start_seq": deleted_count + 2,
                "end_seq": deleted_count + 2,
                "merge_mode": "separate",
                "total_days": 2.0,
                "supplier_id": "S1",
                "remark": None,
            }
        )
        for seq in range(2, deleted_count + 2):
            op_repo.insert_route_operation(
                part_no="P1",
                seq=seq,
                op_type_name="turning",
                source="internal",
                op_type_id="OT1",
                supplier_id=None,
                ext_days=None,
            )
        historical_ids = [
            row["id"]
            for row in op_repo.fetchall(
                "SELECT id FROM PartOperations WHERE part_no='P1' AND seq BETWEEN 2 AND ? ORDER BY id",
                (deleted_count + 1,),
            )
        ]
        for op_id in historical_ids:
            op_repo.mark_deleted_by_id(op_id)
        op_repo.insert_route_operation(
            part_no="P1",
            seq=deleted_count + 2,
            op_type_name="turning",
            source="external",
            op_type_id="OT1",
            supplier_id="S1",
            ext_days=2.0,
        )
        active_op_id = op_repo.fetchvalue(
            "SELECT id FROM PartOperations WHERE part_no='P1' AND seq=?",
            (deleted_count + 2,),
        )
        op_repo.update_fields_by_id(active_op_id, {"ext_group_id": "EG-HIST"})

    batch_ref = ref_for(batch_client)
    query_service = WorkbenchBatchQueryService(conn, as_of=datetime.now())
    with query_service.facts.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_template", target_ref=batch_ref) as detail_scope:
        tables = detail_scope.load()
        detail_entity = query_service.detail(detail_scope, batch_ref)
    assert detail_entity["business_code"] == "FREE-001"
    assert detail_entity["template"]["operation_count"] == 2

    expected_active_op_ids = [
        row[0] for row in conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND status='active' ORDER BY rowid")
    ]
    assert len(expected_active_op_ids) == 2
    assert [row["id"] for row in tables["PartOperations"]] == expected_active_op_ids
    assert all(row["status"] == "active" for row in tables["PartOperations"])

    expected_refs = [
        row[0]
        for row in conn.execute(
            """SELECT ref FROM WorkbenchEntityRefs
            WHERE active = 1
              AND ((kind='batch' AND entity_key='FREE-001')
                OR (kind='part' AND entity_key='P1')
                OR (kind='supplier' AND entity_key='S1')
                OR (kind='op_type' AND entity_key='OT1')
                OR (kind='template_operation' AND entity_key IN (
                    SELECT CAST(id AS TEXT) FROM PartOperations WHERE part_no='P1' AND status='active'
                ))
                OR (kind='template_external_group' AND entity_key IN ('EG1', 'EG-HIST')))
            ORDER BY rowid"""
        )
    ]
    assert [row["ref"] for row in tables["WorkbenchEntityRefs"]] == [
        batch_ref,
        *(ref for ref in expected_refs if ref != batch_ref),
    ]
    # 批次模板闭包仅加载现用模板工序，库内历史墓碑（34000 道已删除模板工序及重建前的 EG-HIST 墓碑）仍完整保留。
    assert conn.execute(
        "SELECT COUNT(*) FROM PartOperations WHERE part_no='P1' AND status='deleted'"
    ).fetchone()[0] == deleted_count
    assert [
        row[0]
        for row in conn.execute(
            "SELECT active FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='EG-HIST' ORDER BY rowid"
        )
    ] == [0, 1]

    facts_repo = WorkbenchBatchMembershipRepository(conn)
    memberships = facts_repo.plan_memberships(["B1", *(f"ABSENT-{number}" for number in range(34000))])
    assert memberships.states == {"B1": "in_plan"}
