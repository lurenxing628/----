"""复制到多个目标批时读来源侧事实的语句条数不随目标数增长；复制资格在出生时冻结、多种失格原因并存；数量拆批的到料分配
与血缘继承。"""

from datetime import date, timedelta

from core.infrastructure.transaction import TransactionManager
from core.services.scheduler.template_lineage import TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.quantity_split import WorkbenchQuantitySplitService, normalize_split
from core.services.workbench.batch.scope import BatchFactScope
from tests.workbench.template_lineage_support import (
    create,
    instance_for,
    lineage,
    lineage_problems_for_ref,
    origin,
)
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401

_SOURCE_FACT_TABLES = ("WorkbenchTemplateLineageOrigins", "WorkbenchEntityRefs", "BatchExternalContexts", "BatchOperations")


def _source_fact_reads(conn, source_rows, facts, codes):
    """在一个写事务里把来源工序准备一次、复制到 ``codes`` 各批，返回期间读来源侧事实（血缘、实体编号、外协上下文、
    工序）的 SELECT。每批新工序取自己的永久编号读的是 ``WorkbenchPlanSourceRefs``，不在其列。"""
    trace = []
    with TransactionManager(conn).transaction():
        writer = TemplateLineageWriter(conn)
        conn.set_trace_callback(trace.append)
        try:
            prepared = writer.prepare_instances(source_rows, facts=facts)
            for code in codes:
                conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (code,))
                writer.copy_prepared_instances(code, prepared)
        finally:
            conn.set_trace_callback(None)
    return [
        sql for sql in trace
        if sql.lstrip().upper().startswith("SELECT") and any(table in sql for table in _SOURCE_FACT_TABLES)
    ]


def test_batch_copies_keep_source_fact_reads_flat_across_target_count(lineage_case, record_property):
    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("UPDATE PartOperations SET unit_us=NULL,op_type_name=? WHERE id=?", ("Turning-A", case.template_id))
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us,ext_us) "
            "VALUES ('P1',2,'T1','Turning','internal',NULL,0,129600000000)"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',3,'T1','External','external',0,0)"
        )
    create(case, "PREP-SOURCE")
    original = [
        tuple(row)
        for row in conn.execute(
            "SELECT seq,op_type_name,setup_us,unit_us,ext_us FROM BatchOperations "
            "WHERE batch_id='PREP-SOURCE' ORDER BY seq"
        )
    ]
    assert original[0][1] == "Turning-A" and original[0][3] is None
    assert original[1][2] is None and original[1][4] == 129_600_000_000
    conn.execute(
        "UPDATE BatchExternalContexts SET origin='instance_copy' WHERE operation_id IN "
        "(SELECT id FROM BatchOperations WHERE batch_id='PREP-SOURCE')"
    )
    conn.commit()
    facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
    source_rows = [row for row in facts["BatchOperations"] if row["batch_id"] == "PREP-SOURCE"]
    # 目标从 1 批增到 4 批：读来源侧事实（血缘、实体编号、外协上下文、工序）的语句条数不随复制目标数量增长。
    reads_for_one = _source_fact_reads(conn, source_rows, facts, ["PREP-ONE"])
    reads_for_four = _source_fact_reads(
        conn, source_rows, facts, ["PREP-FOUR-1", "PREP-FOUR-2", "PREP-FOUR-3", "PREP-FOUR-4"]
    )
    assert reads_for_one and reads_for_four
    assert len(reads_for_four) == len(reads_for_one), (reads_for_one, reads_for_four)
    contexts = [
        dict(row)
        for row in conn.execute(
            "SELECT c.* FROM BatchExternalContexts c JOIN BatchOperations o "
            "ON o.id=c.operation_id WHERE o.batch_id LIKE 'PREP-%' ORDER BY o.id"
        )
    ]
    assert len(contexts) == 6
    assert all(
        {key: value for key, value in row.items() if key not in ("operation_id", "origin")}
        == {key: value for key, value in contexts[0].items() if key not in ("operation_id", "origin")}
        for row in contexts
    )
    assert [row["origin"] for row in contexts] == ["instance_copy"] * 6
    record_property("lineage_source_fact_reads_by_target_count", {1: len(reads_for_one), 4: len(reads_for_four)})


def test_copy_eligibility_freezes_at_birth_after_change_back_and_multi_reason_accumulation(lineage_case):
    case, conn = lineage_case, lineage_case.conn
    source_id = create(case, "HISTORY-SOURCE")
    source = instance_for(case, source_id)

    def copy_from(op_id, code):
        with TransactionManager(conn).transaction():
            conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (code,))
            loaded_facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
            source_rows = [row for row in loaded_facts["BatchOperations"] if row["id"] == op_id]
            writer = TemplateLineageWriter(conn)
            prepared = writer.prepare_instances(source_rows, facts=loaded_facts)
            return writer.copy_prepared_instances(code, prepared)[0]

    early_first, early_second = copy_from(source_id, "HISTORY-EARLY-1"), copy_from(source_id, "HISTORY-EARLY-2")
    with TransactionManager(conn).transaction():
        conn.execute("UPDATE BatchOperations SET setup_us=7200000000 WHERE id=?", (source_id,))
        conn.execute("UPDATE BatchOperations SET setup_us=0 WHERE id=?", (source_id,))
    assert origin(case, source_id)["instance_modified"] == 1
    changed_id = copy_from(source_id, "HISTORY-CHANGED")
    changed_ref = instance_for(case, changed_id)["operation_ref"]
    assert origin(case, changed_id)["source_eligible"] == 0
    assert origin(case, changed_id)["instance_modified"] == 0

    # Mutate and retire the unqualified copy to verify all 3 disqualification reasons coexist independently.
    with TransactionManager(conn).transaction():
        conn.execute("UPDATE BatchOperations SET unit_us=18000000000 WHERE id=?", (changed_id,))
        conn.execute("DELETE FROM BatchOperations WHERE id=?", (changed_id,))

    with TransactionManager(conn).transaction():
        conn.execute("DELETE FROM BatchOperations WHERE id=?", (source_id,))

    for operation_id in (early_first, early_second):
        assert lineage(case, operation_id) == []

    assert [row["code"] for row in lineage_problems_for_ref(conn, source["operation_ref"])] == [
        "template_instance_retired",
        "template_instance_modified",
    ]
    assert [row["code"] for row in lineage_problems_for_ref(conn, changed_ref)] == [
        "template_copy_source_unqualified",
        "template_instance_retired",
        "template_instance_modified",
    ]


def test_calibration_merges_and_sorts_duplicate_exclusion_reasons_across_bound_and_unbound(lineage_case):
    from tests.workbench.template_lineage_support import calibration

    case, conn = lineage_case, lineage_case.conn
    create(case, "BOUND-UNREPORTED")
    with TransactionManager(conn).transaction():
        # 复制关联批次后修改原模板定额，使绑定组先产生字典序靠后的 template_revision_mismatch，
        # 再合并未关联组的 template_lineage_missing，锁死 _merge_exclusions 按原因码排序。
        conn.execute("UPDATE PartOperations SET unit_us=5400000000 WHERE id=?", (case.template_id,))
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('UNBOUND-UNREPORTED','P1',10)")
        conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('UNBOUND_01','UNBOUND-UNREPORTED',1,'T1','Turning','internal',0,3600000000)"
        )
    result = calibration(case)
    reasons = result.rows[0].exclusion_reasons
    assert [(row.code, row.count) for row in reasons] == [
        ("production_reports_missing", 3),
        ("template_lineage_missing", 2),
        ("template_revision_mismatch", 1),
    ]


def test_quantity_split_preview_writes_nothing_and_confirm_splits_arrivals_and_carries_lineage(lineage_case):
    case, conn = lineage_case, lineage_case.conn
    today = date.today().isoformat()
    later_day = (date.fromisoformat(today) + timedelta(days=3)).isoformat()
    ancestor_op_id = create(case, "SPLIT-ANCESTOR", quantity=10)
    with TransactionManager(conn).transaction():
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,ready_status,ready_date) "
            "VALUES ('SPLIT-GEN2','P1','Part 1',6,'no',?)",
            (today,),
        )
        conn.execute("INSERT INTO Materials(material_id,name,unit,status) VALUES ('MAT-SPLIT','Steel','件','active')")
        req_cur = conn.execute(
            "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
            "reviewed_batch_quantity,quantity_review_required) "
            "VALUES ('SPLIT-GEN2','MAT-SPLIT',6,1,'no',6,0)"
        )
        req_id = req_cur.lastrowid
        conn.executemany(
            "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,?,?)",
            [(req_id, today, 1), (req_id, later_day, 4)],
        )
        gen1_facts = BatchFactScope(BatchFacts(conn, material_day=today)).load()
        gen1_rows = [row for row in gen1_facts["BatchOperations"] if row["id"] == ancestor_op_id]
        writer = TemplateLineageWriter(conn)
        gen1_prepared = writer.prepare_instances(gen1_rows, facts=gen1_facts)
        (gen2_op_id,) = writer.copy_prepared_instances("SPLIT-GEN2", gen1_prepared)
    gen2_ref = instance_for(case, gen2_op_id)["operation_ref"]
    gen2_batch_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='SPLIT-GEN2' AND active=1"
    ).fetchone()[0]

    reader = BatchFacts(conn, material_day=today)
    split_service = WorkbenchQuantitySplitService(conn)
    payload = normalize_split({"as_of_date": today, "quantity": 2})

    changes = conn.total_changes
    with reader.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_split", target_ref=gen2_batch_ref) as preview_scope:
        plan = split_service.plan_normalized(preview_scope, gen2_batch_ref, payload)
    assert conn.total_changes == changes
    assert plan["child_code"] == "SPLIT-GEN2-1" and plan["quantity"] == 2 and plan["remaining_quantity"] == 4
    # 当天以前的到料先用：初始 1 件加当天到的 1 件给新卡，三天后到的 4 件留给原批。
    assert [(row["child_required"], row["child_available"], row["child_arrivals"],
             row["source_required"], row["source_available"], row["source_arrivals"]) for row in plan["materials"]] == [
        (2, 1, [{"arrival_date": today, "quantity": 1}], 4, 0, [{"arrival_date": later_day, "quantity": 4}])]

    with TransactionManager(conn).transaction(begin_immediate=True):
        confirm_scope = BatchFactScope(reader, command=True, mode="single_split", target_ref=gen2_batch_ref)
        try:
            outcome = split_service.apply_normalized(confirm_scope, gen2_batch_ref, payload)
        finally:
            confirm_scope.clear()
    assert outcome.result == "committed" and outcome.data["business_code"] == "SPLIT-GEN2-1"
    assert conn.execute("SELECT ready_date FROM Batches WHERE batch_id='SPLIT-GEN2-1'").fetchone()[0] == today
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT m.batch_id, m.required_qty, m.available_qty, a.arrival_date, a.quantity FROM BatchMaterials m "
            "JOIN BatchMaterialArrivals a ON a.requirement_id = m.id WHERE m.material_id='MAT-SPLIT' ORDER BY m.batch_id"
        )
    ] == [("SPLIT-GEN2", 4, 0, later_day, 4), ("SPLIT-GEN2-1", 2, 1, today, 1)]
    child_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='SPLIT-GEN2-1'").fetchone()[0]
    assert origin(case, child_op_id)["source_eligible"] == 1
    assert lineage(case, child_op_id) == []
    assert [row["code"] for row in lineage_problems_for_ref(conn, gen2_ref)] == ["template_instance_modified"]
