"""当前工作台保留批次外协快照、冻结种子和已完工的实际安排。"""

from datetime import date, datetime

import pytest

from core.algorithm_contracts.types import ScheduleResult
from core.infrastructure.transaction import TransactionManager
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.retention import RetentionSource
from core.services.workbench.run.input import PreparedBusinessInput
from tests.workbench.plan_catalog_support import update_schedule_rows
from tests.workbench.run_compute_support import compute_run, unchanged
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


def _external_plan(case, with_execution):
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id)
        VALUES ('G1','P_EXT',10,20,'separate',2,'S1');
    """)
    for seq in (10, 20, 30):
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,ext_group_id) "
                     "VALUES ('P_EXT',?,'EXT','External','external','S1',1,?)", (seq, "G1" if seq < 30 else None))
    conn.commit()
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(rows, facts=facts, groups=groups))])
    ids = [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")]
    case.plan(1, ids + ([case.op_id] if with_execution else []))
    for index, op_id in enumerate(ids):
        update_schedule_rows(
            conn, 1, where="op_id = ?", params=(op_id,),
            machine_id=None, operator_id=None,
            start_time=f"2026-09-{9 + index:02d} 00:00:00", end_time=f"2026-09-{10 + index:02d} 00:00:00",
        )
    conn.commit()
    if with_execution:
        case.command("create", case.task(1, case.op_id), case.values(3, effective_processing_hours=2))
    conn.execute("UPDATE ExternalGroups SET merge_mode='merged' WHERE group_id='G1'")
    conn.commit()
    return ids


@pytest.mark.parametrize("with_execution", [False, True])
def test_template_change_keeps_frozen_batch_cycles_and_execution_facts(run_case, with_execution):
    case = run_case
    ids = _external_plan(case, with_execution)
    original = [tuple(row) for row in case.conn.execute("SELECT * FROM Schedule ORDER BY id")]
    settings = case.settings(*(["EXT", "B1"] if with_execution else ["EXT"]),
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-09T01:00:00"})
    result = unchanged(case, lambda: compute_run(case.conn, settings, case.projections("EXT", "B1") if with_execution else case.projections("EXT")))
    strategy_cards = result.candidate_comparison.strategy_cards
    assert strategy_cards is not None
    assert strategy_cards["global_reoptimize"]["reused_from_role"] == "rush_minimal_shift"
    hard_floor_key = next(
        row.candidate_key for row in result.candidate_comparison.candidates if row.strategy_role == "global_reoptimize"
    )
    prepared = result.candidate_inputs[hard_floor_key]
    assert isinstance(prepared, PreparedBusinessInput)
    assert prepared.seeds.frozen_op_ids == set(ids)
    assert {op_id: prepared.seeds.retention_source_by_op_id[op_id] for op_id in ids} == {
        ids[0]: RetentionSource.HOLD_WINDOW,
        ids[1]: RetentionSource.BASELINE_FILL,
        ids[2]: RetentionSource.BASELINE_FILL,
    }
    assert prepared.execution_guard.execution_completed_op_ids == ({case.op_id} if with_execution else set())
    assert set(ids).isdisjoint({op.id for op in prepared.seeds.to_schedule})
    for outcome in result.candidate_outcomes.values():
        payload = outcome.validated_payload
        rows = {row.op_id: row for row in payload.schedule_rows}
        assert (rows[ids[0]].start_time, rows[ids[0]].end_time) == (datetime(2026, 9, 9), datetime(2026, 9, 10))
        assert (rows[ids[1]].start_time, rows[ids[1]].end_time) == (datetime(2026, 9, 10), datetime(2026, 9, 11))
        assert rows[ids[2]].start_time == datetime(2026, 9, 11)
        if with_execution:
            assert (rows[case.op_id].start_time, rows[case.op_id].end_time) == (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 10))
            assert (rows[case.op_id].machine_id, rows[case.op_id].operator_id) == ("M1", "O1")
    adopted_results = result.candidate_comparison.selection.selected_plan.results
    assert all(type(row) is ScheduleResult for row in adopted_results)
    assert not any(key.startswith("_external_group") for row in adopted_results for key in vars(row))
    assert [tuple(row) for row in case.conn.execute("SELECT * FROM Schedule ORDER BY id")] == original
