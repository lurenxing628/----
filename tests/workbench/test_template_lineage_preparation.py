"""Fixed source preparation, 6-column lineage eligibility and zero post-lock split SQL."""

from datetime import date, timedelta

from core.infrastructure.transaction import TransactionManager
from core.services.material import stage_availability
from core.services.scheduler.template_lineage import TemplateLineageWriter
from core.services.workbench.batch import quantity_split as split_module
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.quantity_split import WorkbenchQuantitySplitService, normalize_split
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from tests.workbench.template_lineage_support import (
    create,
    instance_for,
    lineage,
    lineage_problems_for_ref,
    origin,
)
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401


def test_batch_copies_prepare_raw_sources_once_and_reuse_across_targets(lineage_case, record_property):
    case, trace = lineage_case, []
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("UPDATE PartOperations SET unit_hours=NULL,op_type_name=? WHERE id=?", ("Turning-A", case.template_id))
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,ext_days) "
            "VALUES ('P1',2,'T1','Turning','internal',NULL,0,1.5)"
        )
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
            "VALUES ('P1',3,'T1','External','external',0,0)"
        )
    create(case, "PREP-SOURCE")
    original = [
        tuple(row)
        for row in conn.execute(
            "SELECT seq,op_type_name,setup_hours,unit_hours,ext_days FROM BatchOperations "
            "WHERE batch_id='PREP-SOURCE' ORDER BY seq"
        )
    ]
    assert original[0][1] == "Turning-A" and original[0][3] is None
    assert original[1][2] is None and original[1][4] == 1.5
    conn.execute(
        "UPDATE BatchExternalContexts SET origin='instance_copy' WHERE operation_id IN "
        "(SELECT id FROM BatchOperations WHERE batch_id='PREP-SOURCE')"
    )
    conn.commit()
    facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
    source_rows = [row for row in facts["BatchOperations"] if row["batch_id"] == "PREP-SOURCE"]
    prep_trace = []
    trace.clear()
    with TransactionManager(conn).transaction():
        writer = TemplateLineageWriter(conn)
        conn.set_trace_callback(prep_trace.append)
        try:
            prepared = writer.prepare_instances(source_rows, facts=facts)
        finally:
            conn.set_trace_callback(None)
        conn.set_trace_callback(trace.append)
        try:
            for code in ("PREP-FIRST", "PREP-SECOND"):
                conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (code,))
                writer.copy_prepared_instances(code, prepared)
        finally:
            conn.set_trace_callback(None)
    assert len(prep_trace) == 1 and "WorkbenchTemplateLineageOrigins" in prep_trace[0], prep_trace
    assert "WorkbenchPlanSourceRefs" not in prep_trace[0], prep_trace
    selects = [sql for sql in prep_trace + trace if sql.lstrip().upper().startswith("SELECT")]
    assert not any(
        "FROM WorkbenchEntityRefs r" in sql or "FROM BatchExternalContexts" in sql
        for sql in selects
    )
    assert sum("WorkbenchTemplateLineageOrigins" in sql for sql in selects) == 1
    assert not any("WorkbenchTemplateLineageEvents" in sql or "birth_event_id" in sql for sql in trace)
    contexts = [
        dict(row)
        for row in conn.execute(
            "SELECT c.* FROM BatchExternalContexts c JOIN BatchOperations o "
            "ON o.id=c.operation_id WHERE o.batch_id LIKE 'PREP-%' ORDER BY o.id"
        )
    ]
    assert len(contexts) == 3
    assert all(
        {key: value for key, value in row.items() if key not in ("operation_id", "origin")}
        == {key: value for key, value in contexts[0].items() if key not in ("operation_id", "origin")}
        for row in contexts
    )
    assert [row["origin"] for row in contexts] == ["instance_copy", "instance_copy", "instance_copy"]
    record_property("lineage_two_targets_origin_reads", 1)


def test_copy_eligibility_freezes_at_birth_after_change_back_replacement_and_multi_reason_accumulation(lineage_case):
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
        conn.execute("UPDATE BatchOperations SET setup_hours=2 WHERE id=?", (source_id,))
        conn.execute("UPDATE BatchOperations SET setup_hours=0 WHERE id=?", (source_id,))
    assert origin(case, source_id)["instance_modified"] == 1
    changed_id = copy_from(source_id, "HISTORY-CHANGED")
    changed_ref = instance_for(case, changed_id)["operation_ref"]
    assert origin(case, changed_id)["source_eligible"] == 0
    assert origin(case, changed_id)["instance_modified"] == 0

    # Mutate and retire the unqualified copy to verify all 3 disqualification reasons coexist independently.
    with TransactionManager(conn).transaction():
        conn.execute("UPDATE BatchOperations SET unit_hours=5 WHERE id=?", (changed_id,))
        conn.execute("DELETE FROM BatchOperations WHERE id=?", (changed_id,))

    with TransactionManager(conn).transaction():
        conn.execute("DELETE FROM BatchOperations WHERE id=?", (source_id,))
        conn.execute(
            "INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
            "VALUES (?,'HISTORY-SOURCE_01','HISTORY-SOURCE',1,'T1','Turning','internal',0,1)",
            (source_id,),
        )
    replacement = instance_for(case, source_id)
    assert replacement["operation_ref"] != source["operation_ref"]
    replaced_id = copy_from(source_id, "HISTORY-REPLACED")
    assert not case.lineage_repo.origin_rows([instance_for(case, replaced_id)["operation_ref"]])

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
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('UNBOUND-UNREPORTED','P1',10)")
        conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
            "VALUES ('UNBOUND_01','UNBOUND-UNREPORTED',1,'T1','Turning','internal',0,1)"
        )
    conn.commit()
    result = calibration(case)
    reasons = result["rows"][0]["exclusion_reasons"]
    codes = [row["code"] for row in reasons]
    assert codes == sorted(set(codes))
    by_code = {row["code"]: row["count"] for row in reasons}
    assert by_code["production_reports_missing"] == 3


def test_quantity_split_preview_skips_lineage_and_confirm_captures_once_in_write_transaction(lineage_case, monkeypatch):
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

    normalize_calls = []
    orig_normalize = split_module.normalize_batch_fields

    def counted_normalize(fields):
        normalize_calls.append(dict(fields))
        return orig_normalize(fields)

    monkeypatch.setattr(split_module, "normalize_batch_fields", counted_normalize)
    monkeypatch.setattr(
        WorkbenchBatchService,
        "preparation",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("拆批预检与确认均不应构造 BatchChangePreparation")),
    )

    preview_trace = []
    with monkeypatch.context() as preview_mp:
        preview_mp.setattr(
            split_module,
            "reduce_material_readiness",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("拆批预检不应做写专用齐套归约")),
        )
        conn.set_trace_callback(preview_trace.append)
        try:
            with reader.detached_read_snapshot(bind=lambda _fingerprint: None, mode="single_split", target_ref=gen2_batch_ref) as preview_scope:
                plan = split_service.plan_normalized(preview_scope, gen2_batch_ref, payload)
        finally:
            conn.set_trace_callback(None)
    assert plan["child_code"] == "SPLIT-GEN3" and plan["quantity"] == 2 and plan["remaining_quantity"] == 4
    assert len(normalize_calls) == 1, normalize_calls
    assert not any("WorkbenchTemplateLineageOrigins" in sql for sql in preview_trace), preview_trace

    normalize_calls.clear()
    arrival_day_calls = []
    orig_arrival_day = stage_availability.arrival_day

    def counted_arrival_day(value):
        arrival_day_calls.append(value)
        return orig_arrival_day(value)

    monkeypatch.setattr(stage_availability, "arrival_day", counted_arrival_day)
    confirm_trace = []
    with TransactionManager(conn).transaction(begin_immediate=True):
        confirm_scope = BatchFactScope(reader, command=True, mode="single_split", target_ref=gen2_batch_ref)
        conn.set_trace_callback(confirm_trace.append)
        try:
            outcome = split_service.apply_normalized(confirm_scope, gen2_batch_ref, payload)
        finally:
            conn.set_trace_callback(None)
            confirm_scope.clear()
    assert outcome.result == "committed" and outcome.data["business_code"] == "SPLIT-GEN3"
    assert len(normalize_calls) == 1, normalize_calls
    assert sorted(arrival_day_calls) == sorted([today, later_day]), arrival_day_calls
    assert conn.execute("SELECT +ready_date FROM Batches WHERE batch_id='SPLIT-GEN3'").fetchone()[0] == today
    assert sum(
        sql.lstrip().upper().startswith("SELECT") and "WorkbenchTemplateLineageOrigins" in sql
        for sql in confirm_trace
    ) == 1, confirm_trace
    child_op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='SPLIT-GEN3'").fetchone()[0]
    assert origin(case, child_op_id)["source_eligible"] == 1
    assert lineage(case, child_op_id) == []
    assert [row["code"] for row in lineage_problems_for_ref(conn, gen2_ref)] == ["template_instance_modified"]
