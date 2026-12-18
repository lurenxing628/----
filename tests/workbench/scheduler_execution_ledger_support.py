"""Real SQLite scheduler-ledger reads shared by the execution-ledger guard tests."""

from datetime import datetime

from core.services.execution.ledger_reader import ExecutionLedgerReader, project_loaded_fact_map
from core.services.execution.plan_identity import current_execution_plan
from core.services.scheduler.execution.execution_fact_provider import execution_facts_for_plan_rows
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

DEFAULT_EVALUATED_AT = datetime(2026, 9, 10, 12)


def plan_rows(conn, version):
    """One formal plan's rows by operation id, in the shape the active chassis hands the guard (``ActiveChassis.plan_rows``)."""
    return ProductionFactsCapture(conn).active_chassis_scope(version).plan_rows


def operation_rows(conn):
    """Live ``BatchOperations`` indexed by op_id from the same capture source."""
    return ProductionFactsCapture(conn).index("BatchOperations", "id")


def read_facts(conn, version=1, *, evaluated_at=DEFAULT_EVALUATED_AT):
    """The guard's read: one formal plan's facts with that plan's ledger projections supplied, as the run input does."""
    capture = ProductionFactsCapture(conn)
    rows = capture.active_chassis_scope(version).plan_rows
    operations = capture.index("BatchOperations", "id")
    refs = WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids(rows)
    reader = ExecutionLedgerReader(conn, current_plan_provider=current_execution_plan)
    with reader.read_snapshot() as scope:
        projections = project_loaded_fact_map(reader.load(scope, sorted(refs[op_id] for op_id in rows), include_history=False))
        return execution_facts_for_plan_rows(
            scope, rows, operations=operations, execution_projections=projections, evaluated_at=evaluated_at
        )


def formal_rows(conn):
    tables = ("Schedule", "ScheduleHistory", "ScheduleVersionSeq", "BatchOperations")
    return {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table + " ORDER BY rowid")]
            for table in tables}
