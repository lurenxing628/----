"""批次建批、拆批与差异同步共用的读写原语：多零件模板读取、单批快照里的血缘出生行与拆批关系、
拆批候选号点查、计划号+图号点查、模板多目标复制、按主键删工序与用料绑定。以落库结果与快照内容断言，另含批量规模契约
（多目标复制取永久编号的读取条数不随批数增长）与执行计划契约（计划号+图号点查走 plan_code 索引）。"""

from datetime import date

from core.infrastructure.transaction import TransactionManager
from core.models.batch import Batch
from core.models.material import Material
from core.models.part import Part
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository
from data.repositories.batch_operation_repo import BatchOperationRepository
from data.repositories.batch_repo import BatchRepository
from data.repositories.external_group_repo import ExternalGroupRepository
from data.repositories.material_repo import MaterialRepository
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository
from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests.workbench.batch_split_support import split
from tests.workbench.batch_support import batch_database, post, ref_for

_batch_fixture = batch_database
_TODAY = date.today().isoformat()


def _identity(conn, kind, key):
    return dict(
        conn.execute(
            "SELECT * FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, str(key))
        ).fetchone()
    )


def _snapshot(conn, mode, ref):
    with BatchFacts(conn, material_day=_TODAY).detached_read_snapshot(
        bind=lambda _fingerprint: None, mode=mode, target_ref=ref
    ) as scope:
        return scope.load(), scope.fingerprint()


def _add_batches(conn, *batches):
    with TransactionManager(conn).transaction():
        for batch in batches:
            BatchRepository(conn).create(batch)


def _internal_template(conn, part_no, seq):
    """零件上一道工时齐全的自制模板工序，返回模板工序主键。"""
    operations = PartOperationRepository(conn)
    op_id = operations.insert_route_operation(
        part_no=part_no, seq=seq, op_type_name="turning", source="internal", op_type_id="OT1",
        supplier_id=None, ext_us=None,
    )
    operations.update_fields_by_id(op_id, {"setup_us": 1_800_000_000, "unit_us": 3_600_000_000})
    return op_id


def _copy_templates(conn, targets):
    """按 P1 现用模板一次写入 ``targets``（批次号 → 按模板工序主键给的设备人员）。"""
    with TransactionManager(conn).transaction():
        template = WorkbenchBatchEntryRepository(conn).template_tables(["P1"])
        writer = TemplateLineageWriter(conn)
        groups = {row["group_id"]: row for row in template["ExternalGroups"]}
        prepared = writer.prepare_templates(template["PartOperations"], facts=template, groups=groups)
        return writer.copy_prepared_templates(
            [
                TemplateCopyTarget(
                    batch_id,
                    prepared,
                    {_identity(conn, "template_operation", op_id)["ref"]: pair for op_id, pair in resources.items()},
                )
                for batch_id, resources in targets.items()
            ]
        )


def _traced(conn, action):
    """执行 ``action``，返回其结果与期间执行的全部 SQL。"""
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        result = action()
    finally:
        conn.set_trace_callback(None)
    return result, trace


def _selects(trace, table):
    return [sql for sql in trace if sql.lstrip().upper().startswith("SELECT") and table in sql]


def test_template_tables_read_active_operations_groups_and_their_identities_for_several_parts(batch_client):
    conn = batch_client.batch_conn
    operations = PartOperationRepository(conn)
    with TransactionManager(conn).transaction():
        PartRepository(conn).create(Part("P2", "part two"))
        ExternalGroupRepository(conn).create(
            {"group_id": "EG2", "part_no": "P2", "start_seq": 3, "end_seq": 3, "merge_mode": "separate",
             "total_us": 172_800_000_000, "supplier_id": "S1", "remark": None}
        )
        p1_deleted = _internal_template(conn, "P1", 2)
        p2_first = _internal_template(conn, "P2", 1)
        p2_deleted = _internal_template(conn, "P2", 2)
        p2_external = operations.insert_route_operation(
            part_no="P2", seq=3, op_type_name="turning", source="external", op_type_id="OT1",
            supplier_id="S1", ext_us=172_800_000_000,
        )
        operations.update_fields_by_id(p2_external, {"ext_group_id": "EG2"})
        operations.mark_deleted_by_id(p1_deleted)
        operations.mark_deleted_by_id(p2_deleted)

    template = WorkbenchBatchEntryRepository(conn).template_tables(["P1", "P2"])

    assert set(template) == {"PartOperations", "ExternalGroups", "WorkbenchEntityRefs"}
    assert [row["id"] for row in template["PartOperations"]] == [21, p2_first, p2_external]
    assert [row["group_id"] for row in template["ExternalGroups"]] == ["EG1", "EG2"]
    expected = [
        _identity(conn, kind, key)
        for kind, key in (
            ("template_operation", 21), ("template_operation", p2_first), ("template_operation", p2_external),
            ("template_external_group", "EG1"), ("template_external_group", "EG2"),
        )
    ]
    assert sorted(template["WorkbenchEntityRefs"], key=lambda row: row["ref"]) == sorted(expected, key=lambda row: row["ref"])


def test_template_copy_writes_several_batches_at_once_with_contexts_origins_and_kept_resources(batch_client):
    conn = batch_client.batch_conn
    with TransactionManager(conn).transaction():
        internal_id = _internal_template(conn, "P1", 2)
    _add_batches(conn, Batch("MT-A", "P1", quantity=3), Batch("MT-B", "P1", quantity=6))
    external_ref = _identity(conn, "template_operation", 21)
    internal_ref = _identity(conn, "template_operation", internal_id)

    copied, trace_for_two = _traced(conn, lambda: _copy_templates(conn, {"MT-A": {internal_id: ("M1", "O1")}, "MT-B": {}}))

    assert set(copied) == {"MT-A", "MT-B"}
    for batch_id, kept in (("MT-A", ("M1", "O1")), ("MT-B", (None, None))):
        by_template = copied[batch_id]
        assert set(by_template) == {external_ref["ref"], internal_ref["ref"]}
        rows = {
            row["id"]: dict(row)
            for row in conn.execute("SELECT * FROM BatchOperations WHERE batch_id=?", (batch_id,))
        }
        assert set(rows) == set(by_template.values())
        external, internal = rows[by_template[external_ref["ref"]]], rows[by_template[internal_ref["ref"]]]
        assert (external["op_code"], external["source"], external["piece_id"]) == (batch_id + "_01", "external", None)
        assert (external["machine_id"], external["operator_id"]) == (None, None)
        assert (internal["op_code"], internal["setup_us"], internal["unit_us"]) == (batch_id + "_02", 1_800_000_000, 3_600_000_000)
        assert (internal["machine_id"], internal["operator_id"]) == kept
        context = conn.execute(
            "SELECT origin, group_id, template_operation_ref FROM BatchExternalContexts WHERE operation_id=?",
            (external["id"],),
        ).fetchone()
        assert tuple(context) == ("template_copy", "EG1", external_ref["ref"])
        assert conn.execute(
            "SELECT COUNT(*) FROM BatchExternalContexts WHERE operation_id=?", (internal["id"],)
        ).fetchone()[0] == 0
        op_refs = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT CAST(source_key AS INTEGER), ref FROM WorkbenchPlanSourceRefs WHERE active=1 "
                "AND source_key IN (?, ?)",
                (str(external["id"]), str(internal["id"])),
            )
        }
        origins = {
            row["operation_ref"]: row
            for row in WorkbenchTemplateLineageRepository(conn).origin_rows(list(op_refs.values()))
        }
        for op_id, template_identity in ((external["id"], external_ref), (internal["id"], internal_ref)):
            origin = origins[op_refs[op_id]]
            assert (origin["template_operation_ref"], origin["template_revision"]) == (
                template_identity["ref"], template_identity["revision"]
            )
            assert (origin["source_eligible"], origin["instance_modified"]) == (1, 0)
    # 一次复制的批数从 2 翻到 4（新工序从 4 道到 8 道），取永久编号的读取条数不变：全部新工序合起来取编号，不随批数增长。
    more = ("MT-C", "MT-D", "MT-E", "MT-F")
    _add_batches(conn, *(Batch(batch_id, "P1", quantity=2) for batch_id in more))
    more_copied, trace_for_four = _traced(conn, lambda: _copy_templates(conn, {batch_id: {} for batch_id in more}))
    assert {batch_id: len(by_template) for batch_id, by_template in more_copied.items()} == dict.fromkeys(more, 2)
    reads_for_two = _selects(trace_for_two, "WorkbenchPlanSourceRefs")
    reads_for_four = _selects(trace_for_four, "WorkbenchPlanSourceRefs")
    assert reads_for_two and reads_for_four
    assert len(reads_for_four) == len(reads_for_two), (reads_for_two, reads_for_four)


def test_single_sync_snapshot_carries_birth_origins_next_to_current_template_revisions(batch_client):
    """按工艺更新工序的单批读取带本批工序的出生血缘与零件现用模板的修订；详情、逐道改工序与拆批的读取都不读血缘。"""
    conn = batch_client.batch_conn
    _add_batches(conn, Batch("TPL-A", "P1", quantity=4))
    copied = _copy_templates(conn, {"TPL-A": {}})
    [op_id] = copied["TPL-A"].values()
    batch_ref = ref_for(batch_client, key="TPL-A")

    facts, fingerprint = _snapshot(conn, "single_sync", batch_ref)
    op_ref = facts["operation_refs"][op_id]
    assert facts["WorkbenchTemplateLineageOrigins"] == WorkbenchTemplateLineageRepository(conn).origin_rows([op_ref])
    [origin] = facts["WorkbenchTemplateLineageOrigins"]
    template_identity = next(
        row for row in facts["WorkbenchEntityRefs"] if row["kind"] == "template_operation" and row["entity_key"] == "21"
    )
    assert origin["template_revision"] == template_identity["revision"]
    for mode in ("single_template", "single_instance", "single_split"):
        assert "WorkbenchTemplateLineageOrigins" not in _snapshot(conn, mode, batch_ref)[0]

    with TransactionManager(conn).transaction():
        PartOperationRepository(conn).update_fields_by_id(21, {"ext_us": 172_800_000_000})
    changed, changed_fingerprint = _snapshot(conn, "single_sync", batch_ref)
    assert changed_fingerprint != fingerprint
    assert changed["WorkbenchTemplateLineageOrigins"] == facts["WorkbenchTemplateLineageOrigins"]
    current = next(
        row for row in changed["WorkbenchEntityRefs"] if row["kind"] == "template_operation" and row["entity_key"] == "21"
    )
    assert current["revision"] > origin["template_revision"]


def test_single_reads_carry_both_sides_of_split_relations_and_whether_the_parent_is_itself_split(batch_client):
    conn = batch_client.batch_conn
    part_ref = ref_for(batch_client, "part", "P1")
    for code, quantity, key in (("SPL", 9, "shared-prim-create-spl"), ("OTHER", 2, "shared-prim-create-oth")):
        response = post(batch_client, "create", {
            "business_code": code,
            "part_ref": part_ref,
            "fields": {"quantity": quantity, "due_date": "2026-10-20", "priority": "normal",
                       "ready_status": "yes", "ready_date": None, "remark": None},
        }, key=key)
        assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    _copy_templates(conn, {"SPL": {}})
    spl_ref = ref_for(batch_client, key="SPL")
    _plan, card = split(batch_client, spl_ref, "shared-prim-split-card", quantity=3)
    _plan, sub_card = split(batch_client, card["child_ref"], "shared-prim-split-sub1", quantity=1)
    refs = {"SPL": spl_ref, "SPL-1": card["child_ref"], "SPL-1-A": sub_card["child_ref"],
            "OTHER": ref_for(batch_client, key="OTHER")}
    expected = {
        "SPL": ({"SPL-1"}, False),
        "SPL-1": ({"SPL", "SPL-1-A"}, False),
        "SPL-1-A": ({"SPL-1"}, True),
        "OTHER": (set(), False),
    }
    for mode in ("single_template", "single_sync", "single_instance", "single_split"):
        for code, (relatives, parent_is_child) in expected.items():
            facts, _fingerprint = _snapshot(conn, mode, refs[code])
            batch_refs = {
                row["entity_key"]: row["ref"] for row in facts["WorkbenchEntityRefs"] if row["kind"] == "batch"
            }
            assert batch_refs == {key: refs[key] for key in relatives | {code}}, (mode, code)
            assert all(row["active"] for row in facts["WorkbenchEntityRefs"] if row["kind"] == "batch")
            assert facts["split_parent_is_child"] is parent_is_child, (mode, code)
            assert [row["batch_id"] for row in facts["Batches"]] == [code]


def test_single_split_snapshot_points_at_rule_candidates_instead_of_every_batch_code(batch_client):
    conn = batch_client.batch_conn
    _add_batches(conn, Batch("CAND", "P1", quantity=6), Batch("CAND-2", "P1", quantity=1), Batch("CAND-9", "P1", quantity=1))
    facts, _fingerprint = _snapshot(conn, "single_split", ref_for(batch_client, key="CAND"))
    assert "batch_codes" not in facts
    assert facts["split_code_candidates"] == {
        "card_codes": ("CAND-1", "CAND-2", "CAND-3"),
        "sub_card_code": "CAND-A",
        "occupied_codes": {"CAND-2"},
    }
    for mode in ("single_template", "single_sync", "single_instance"):
        assert "split_code_candidates" not in _snapshot(conn, mode, ref_for(batch_client, key="CAND"))[0]


def test_plan_part_batches_point_lookup_hits_the_plan_code_index(batch_client):
    conn = batch_client.batch_conn
    _add_batches(
        conn,
        Batch("PL-A-P1", "P1", part_name="part", quantity=6, plan_code="PL-A"),
        Batch("PL-B-P1", "P1", part_name="part", quantity=6, plan_code="PL-B"),
    )
    _copy_templates(conn, {"PL-A-P1": {}})
    _plan, card = split(batch_client, ref_for(batch_client, key="PL-A-P1"), "shared-prim-plan-split-01", quantity=3)
    assert card["business_code"] == "PL-A-P1-1"
    _plan, sub_card = split(batch_client, card["child_ref"], "shared-prim-plan-split-02", quantity=1)
    assert sub_card["business_code"] == "PL-A-P1-1-A"
    repo = WorkbenchBatchEntryRepository(conn)
    found, trace = _traced(conn, lambda: repo.plan_part_batches({("PL-A", "P1"), ("PL-A", "P2"), ("PL-C", "P1")}))
    # 同一计划号同一图号下主批与它拆出的分卡、子卡并存时，通过 BatchQuantitySplits 反连接只认主批。
    assert found == {("PL-A", "P1"): "PL-A-P1"}
    assert repo.plan_part_batches(set()) == {}
    sql = _selects(trace, '"Batches"')[0]
    plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert "plan_code=?" in plan and "SCAN TABLE Batches" not in plan and "SCAN Batches" not in plan, plan


def test_delete_by_ids_removes_only_the_named_operations_with_their_frozen_contexts(batch_client):
    conn = batch_client.batch_conn
    with TransactionManager(conn).transaction():
        internal_id = _internal_template(conn, "P1", 2)
    _add_batches(conn, Batch("DEL-A", "P1", quantity=3), Batch("DEL-B", "P1", quantity=3))
    copied = _copy_templates(conn, {"DEL-A": {}, "DEL-B": {}})
    external_ref = _identity(conn, "template_operation", 21)["ref"]
    internal_ref = _identity(conn, "template_operation", internal_id)["ref"]
    removed = copied["DEL-A"][external_ref]

    with TransactionManager(conn).transaction():
        BatchOperationRepository(conn).delete_by_ids([removed])

    assert [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='DEL-A'")] == [
        copied["DEL-A"][internal_ref]
    ]
    assert conn.execute("SELECT COUNT(*) FROM BatchExternalContexts WHERE operation_id=?", (removed,)).fetchone()[0] == 0
    assert conn.execute(
        "SELECT active FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(removed),)
    ).fetchone()[0] == 0
    assert {row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='DEL-B'")} == set(
        copied["DEL-B"].values()
    )
    assert conn.execute(
        "SELECT COUNT(*) FROM BatchExternalContexts WHERE operation_id=?", (copied["DEL-B"][external_ref],)
    ).fetchone()[0] == 1


def test_material_stage_bind_unbind_and_replace_persist_one_use_operation_per_requirement(batch_client):
    conn = batch_client.batch_conn
    ops = [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001' ORDER BY seq")]
    with TransactionManager(conn).transaction():
        MaterialRepository(conn).create(Material("MAT2", "copper", unit="kg"))
        materials = BatchMaterialRepository(conn)
        first, second = (
            materials.add("FREE-001", material_id, required_qty=2, available_qty=0, ready_status="no",
                          reviewed_batch_quantity=None, quantity_review_required=0)
            for material_id in ("MAT1", "MAT2")
        )
    stages = BatchMaterialStageRepository(conn)

    def bound():
        return dict(conn.execute("SELECT requirement_id, operation_id FROM BatchMaterialStages").fetchall())

    with TransactionManager(conn).transaction():
        stages.bind(first, ops[0])
        stages.bind(second, ops[0])
    assert bound() == {first: ops[0], second: ops[0]}
    with TransactionManager(conn).transaction():
        stages.unbind([first, second])
    assert bound() == {}
    with TransactionManager(conn).transaction():
        stages.replace_operation(first, ops[0])
    assert bound() == {first: ops[0]}
    with TransactionManager(conn).transaction():
        stages.replace_operation(first, None)
    assert bound() == {}
