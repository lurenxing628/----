"""Indexed history ordering and foreign-key lookups preserve saved business facts."""

import json
import logging
import sqlite3
from datetime import datetime

import pytest

from core.errors import AppError, ErrorCode
from core.infrastructure import database
from core.infrastructure.efficiency_indexes_schema import ADDED
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.schema_registry import schema_contract_issues
from core.infrastructure.schema_structure import SchemaStructure
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_run_history import RunHistoryScope
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    resolve_active_scope,
    validate_production_archive,
)
from data.repositories.batch_operation_repo import BatchOperationRepository
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
from data.repositories.workbench_run_query_repo import WorkbenchRunHistoryQueryRepository
from tests._support.production_facts_dump import production_facts
from tests._support.sqlite_connection import ensure_schema


@pytest.fixture
def indexed_db(tmp_path):
    path = str(tmp_path / "efficiency-indexes.sqlite")
    ensure_schema(path, logging.getLogger(__name__))
    conn = database.get_connection(path)
    try:
        yield path, conn
    finally:
        conn.close()


def _run(
    conn,
    number,
    accepted,
    *,
    time=None,
    revisions_json='{"revisions":{"parts":1},"schema":[]}',
    conditions_archive_json='{"synthetic":"saved input"}',
):
    """Use real journal tables and triggers; timestamps deliberately retain their original precision."""
    ref, request_key = f"{number:048x}", f"efficiency-run-{number:04d}"
    WorkbenchCommandRepository(conn).insert(
        request_key=request_key,
        receipt_ref=f"{number:032x}",
        action="scheduling.run",
        context_ref="input-" + ref,
        input_json=content_text({"input_ref": "input-" + ref}, json_input=True),
        outcome=WorkbenchCommandOutcome("committed", {"run_ref": ref}),
    )
    conn.execute(
        """INSERT INTO WorkbenchRunJobs(
            run_ref, request_key, input_ref, normalized_input_json,
            revisions_json, conditions_archive_json, execution_json, dispositions_json,
            accepted_at, state
        ) VALUES (?, ?, ?, ?, ?, ?, '[]', '{}', ?, 'queued')""",
        (
            ref,
            request_key,
            "input-" + ref,
            content_text({"saved": number}),
            revisions_json,
            conditions_archive_json,
            accepted,
        ),
    )
    if time is not None:
        executor_ref = f"{number + 100:048x}"
        receipt_ref = f"{number + 200:048x}"
        conn.execute(
            "UPDATE WorkbenchRunJobs SET state='running', executor_ref=?, started_at=? WHERE run_ref=?",
            (executor_ref, time, ref),
        )
        conn.execute(
            "INSERT INTO WorkbenchRunReceipts(receipt_ref, run_ref, state, result_json, recorded_at) "
            'VALUES (?, ?, \'complete\', \'{"state":"complete","candidates":[],"error":null}\', ?)',
            (receipt_ref, ref, time),
        )
        conn.execute(
            "UPDATE WorkbenchRunJobs SET state='complete', finished_at=?, error_json='null' WHERE run_ref=?",
            (time, ref),
        )
    return ref


@pytest.mark.parametrize("field", ("accepted_at", "started_at", "finished_at"))
@pytest.mark.parametrize("order", ("asc", "desc"))
def test_history_uses_expression_index_with_mixed_precision_nulls_and_page_ties(indexed_db, field, order):
    _path, conn = indexed_db
    values = (
        (1, "2026-10-17T08:00:00.1"),
        (9, "2026-10-17T08:00:00.100000"),
        (3, "2026-10-17T08:00:00.10"),
        (8, "2026-10-17T08:00:00"),
        (4, "2026-10-17T08:00:00.000000"),
        (6, "2026-10-17T08:00:00.09"),
        (2, "2026-10-17T08:00:01"),
        (7, None),
        (5, None),
    )
    recorded = []
    for number, time in values:
        accepted = time if time is not None else "2026-10-17T08:00:02"
        ref = _run(conn, number, accepted, time=time)
        recorded.append((ref, accepted if field == "accepted_at" else time))
    conn.commit()
    present = sorted(
        (
            (ref, datetime.strptime(time, "%Y-%m-%dT%H:%M:%S.%f" if "." in time else "%Y-%m-%dT%H:%M:%S"))
            for ref, time in recorded
            if time is not None
        ),
        key=lambda row: (row[1], row[0]),
        reverse=order == "desc",
    )
    absent = sorted((ref for ref, time in recorded if time is None), reverse=order == "desc")
    expected = [ref for ref, _time in present] + absent

    statements = []
    conn.set_trace_callback(statements.append)
    repo, actual = WorkbenchRunHistoryQueryRepository(conn), []
    try:
        for page in range(1, 4):
            rows = repo.list_jobs(RunHistoryScope(sort=field, order=order, page=page, size=3))
            actual.extend(row["run_ref"] for row in rows)
    finally:
        conn.set_trace_callback(None)
    assert actual == expected

    query = next(sql for sql in statements if "FROM (SELECT j.run_ref" in sql)
    plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]
    expected_index = "idx_wb_run_" + field[:-3] + "_sort"
    subquery = next(index for index, detail in enumerate(plan) if "SCAN SUBQUERY" in detail or "SCAN j" == detail)
    assert any(expected_index in detail for detail in plan[:subquery]), plan
    assert not any("TEMP B-TREE" in detail for detail in plan[:subquery]), plan


def _operations(conn):
    conn.executescript("""INSERT INTO Parts(part_no,part_name) VALUES ('P','Part');
        INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('DELETE','P',1),('KEEP','P',1);
        INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name)
            VALUES (1,'DELETE-1','DELETE',1,'Turning'),(2,'KEEP-1','KEEP',1,'Turning');
        INSERT INTO Materials(material_id,name) VALUES ('MAT','Material');
        INSERT INTO BatchMaterials(id,batch_id,material_id,required_qty) VALUES (1,'KEEP','MAT',1);
        INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (1,2);""")
    conn.commit()


def test_operation_deletion_searches_child_key_and_keeps_foreign_key_actions(indexed_db):
    _path, conn = indexed_db
    _operations(conn)
    plan = [
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN DELETE FROM BatchOperations WHERE id IN (SELECT value FROM json_each(?))", ("[1]",)
        )
    ]
    related = [detail for detail in plan if "BatchMaterialStages" in detail]
    assert related and all("SEARCH" in detail and "idx_material_stage_operation" in detail for detail in related)

    repo = BatchOperationRepository(conn)
    repo.delete_by_ids([1])
    assert [tuple(row) for row in conn.execute("SELECT * FROM BatchMaterialStages")] == [(1, 2)]
    with pytest.raises(AppError) as rejected:
        repo.delete_by_ids([2])
    assert rejected.value.code == ErrorCode.DB_INTEGRITY_ERROR
    assert isinstance(rejected.value.cause, sqlite3.IntegrityError)
    assert conn.execute("SELECT id FROM BatchOperations").fetchone()[0] == 2
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_declared_efficiency_indexes_contract_and_archive_projection(indexed_db):
    _path, conn = indexed_db
    _operations(conn)
    before = production_facts(conn)
    capture = ProductionFactsCapture(conn)
    capture.bind_scope(resolve_active_scope(conn))
    revisions_record = capture.revisions_record()
    revisions_text = content_text(revisions_record)
    scoped_archive = capture.scoped_archive(
        capture.prepare_scoped_archive((), baseline_version=None, busy_operations={})
    )
    scoped_text = content_text(scoped_archive)
    ref = _run(
        conn,
        1,
        "2026-10-17T08:00:00",
        time="2026-10-17T08:01:00.100000",
        revisions_json=revisions_text,
        conditions_archive_json=scoped_text,
    )
    conn.execute(
        """INSERT INTO WorkbenchHistoryEntries(
            entry_ref, timeline, source_kind, state, run_ref, receipt_ref, request_key,
            selection_json, times_json, objective_json
        ) VALUES (?, 'run', 'run', 'complete', ?, ?, 'efficiency-history-0001', '{}', '{}', '{}')""",
        ("run:" + ref, ref, f"{201:048x}"),
    )
    conn.commit()

    assert conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0] == CURRENT_SCHEMA_VERSION
    structure = SchemaStructure(conn)
    assert schema_contract_issues(structure) == []
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert set(ADDED) <= indexes
    assert "idx_wb_lineage_operation_id_text" not in indexes
    assert {"idx_part_operations_ext_group", "idx_part_operations_part_status"} <= indexes
    assert {"idx_batches_part_no", "idx_external_groups_supplier", "idx_batch_quantity_splits_source"} <= indexes
    assert {
        "idx_wb_outsourcing_receipts_batch",
        "idx_wb_outsourcing_receipts_awaiting",
        "idx_wb_outsourcing_receipts_returned",
        "idx_wb_outsourcing_external_ops",
    } <= indexes
    assert {"idx_schedule_version_page", "idx_schedule_version_span", "idx_schedule_operation_ref_version"} <= indexes
    assert {
        "idx_wb_run_op_cat_batch",
        "idx_wb_run_side_ops_alloc",
        "idx_wb_history_timeline_order",
        "idx_wb_history_candidate_adoption",
        "idx_wb_history_scenario_adoption",
        "idx_wb_exec_reports_active_op",
        "idx_wb_exec_reports_active_machine",
        "idx_wb_exec_reports_active_operator",
    } <= indexes
    assert {
        "idx_wb_command_action_context_time",
        "idx_wb_history_run_ref",
        "idx_wb_run_started",
        "idx_wb_run_finished",
    }.isdisjoint(indexes)

    # MIN7：正式采用外键反查（候选/试调）分别命中新部分索引，不扫描整条 official 时间线。
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository
    from data.repositories.workbench_trial_adoption_history import TrialAdoptionHistoryRepository

    cand_sqls, trial_sqls = [], []
    conn.set_trace_callback(cand_sqls.append)
    try:
        WorkbenchRunCandidateRepository(conn).adoption_entry("1" * 48)
    finally:
        conn.set_trace_callback(None)
    cand_plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + cand_sqls[0])]
    assert any("idx_wb_history_candidate_adoption" in line for line in cand_plan), cand_plan

    conn.set_trace_callback(trial_sqls.append)
    try:
        TrialAdoptionHistoryRepository(conn).adoption_entry("2" * 48)
    finally:
        conn.set_trace_callback(None)
    trial_plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + trial_sqls[0])]
    assert any("idx_wb_history_scenario_adoption" in line for line in trial_plan), trial_plan
    assert tuple(
        conn.execute(
            "SELECT revisions_json, conditions_archive_json FROM WorkbenchRunJobs WHERE run_ref=?",
            (ref,),
        ).fetchone()
    ) == (revisions_text, scoped_text)
    fresh = ProductionFactsCapture(conn)
    stored_scoped = json.loads(scoped_text)
    validate_production_archive(stored_scoped)
    assert fresh.matches_admitted(ArchivedFactsCapture(stored_scoped))
    assert fresh.matches_recorded(revisions_record)
    # 写入运行账簿与历史目录后生产事实逐字不变：运行与历史目录本身不是生产事实。
    assert production_facts(conn) == before


def test_scoped_process_operations_use_ext_group_index(indexed_db):
    _path, conn = indexed_db
    conn.executescript(
        """
        INSERT INTO Parts(part_no, part_name, hours_confirmed_at, source_confirmed_at, route_confirmed_at) VALUES
            ('P1', 'Part 1', '2026-10-01T00:00:00.000000Z', '2026-10-01T00:00:00.000000Z', '2026-10-01T00:00:00.000000Z'),
            ('OTHER', 'Other', NULL, NULL, NULL);
        INSERT INTO Suppliers(supplier_id, name, default_ext_us) VALUES ('S1', 'Supplier 1', 172800000000);
        INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) VALUES
            ('G1', 'P1', 2, 3, 'merged', 172800000000, 'S1'),
            ('G2', 'OTHER', 2, 2, 'merged', 259200000000, 'S1');
        INSERT INTO PartOperations(part_no, seq, op_type_name, source, ext_group_id, status, source_confirmed_at, hours_confirmed_at) VALUES
            ('P1', 1, 'Turning', 'internal', NULL, 'active', '2026-10-01T00:00:00.000000Z', '2026-10-01T00:00:00.000000Z'),
            ('P1', 2, 'HeatTreat', 'external', 'G1', 'deleted', NULL, NULL),
            ('P1', 3, 'HeatTreat', 'external', 'G1', 'active', '2026-10-01T00:00:00.000000Z', '2026-10-01T00:00:00.000000Z'),
            ('OTHER', 1, 'Milling', 'internal', NULL, 'active', NULL, NULL),
            ('OTHER', 2, 'HeatTreat', 'external', 'G2', 'active', NULL, NULL);
        """
    )
    conn.commit()

    statements = []
    conn.set_trace_callback(statements.append)
    try:
        parts, rows, groups = WorkbenchProcessQueryRepository(conn).part_closure(["P1"])
    finally:
        conn.set_trace_callback(None)
    assert [row["part_no"] for row in parts] == ["P1"]
    assert [(row["part_no"], row["seq"], row["status"]) for row in rows] == [
        ("P1", 1, "active"),
        ("P1", 2, "deleted"),
        ("P1", 3, "active"),
    ]
    assert [row["group_id"] for row in groups] == ["G1"]
    ops_sql = next(sql for sql in statements if "FROM PartOperations o" in sql)
    ops_plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + ops_sql)]
    assert any("SEARCH" in detail and "(part_no=?)" in detail for detail in ops_plan), ops_plan
    assert not any(detail.startswith("SCAN PartOperations") or detail.startswith("SCAN o ") for detail in ops_plan)

    groups_sql = next(sql for sql in statements if "FROM ExternalGroups eg" in sql)
    groups_plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + groups_sql)]
    assert any("idx_external_groups_part" in detail for detail in groups_plan), groups_plan

    ext_plan = [
        row[3] for row in conn.execute("EXPLAIN QUERY PLAN SELECT id FROM PartOperations WHERE ext_group_id = 'G1'")
    ]
    assert any("idx_part_operations_ext_group" in detail for detail in ext_plan), ext_plan
    assert not any(detail.startswith("SCAN PartOperations") for detail in ext_plan), ext_plan


@pytest.mark.parametrize(
    ("status", "index"),
    [
        ("awaiting", "idx_wb_outsourcing_receipts_awaiting"),
        ("overdue", "idx_wb_outsourcing_receipts_awaiting"),
        ("returned", "idx_wb_outsourcing_receipts_returned"),
    ],
)
def test_outsourcing_return_pages_count_through_the_partial_confirmed_state_index(indexed_db, status, index):
    """外协分页按确认状态判定是否已整单回厂：待回与逾期命中“还没整单回厂”部分索引，已回厂命中“整单回厂”部分索引。"""
    from data.repositories.workbench_outsourcing_repo import WorkbenchOutsourcingRepository

    _path, conn = indexed_db
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert WorkbenchOutsourcingRepository(conn).receipt_page(
            batch_ref=None, status=status, as_of_text="2026-09-10T12:00:00", number=1, size=10
        ) == ([], 0)
    finally:
        conn.set_trace_callback(None)
    count_sql = next(sql for sql in statements if "COUNT(*)" in sql)
    plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + count_sql)]
    assert any(index in detail for detail in plan), plan
