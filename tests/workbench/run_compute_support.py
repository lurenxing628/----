"""AS-owned fixtures: actual SQLite, actual ledger, actual scheduling engine."""

from datetime import datetime

import pytest

from core.models.schedule_config_runtime_fields import default_snapshot_values
from core.models.workbench_preflight import admit_preflight_input
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.plan_closeout import closeout_scope
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    official_baseline,
    resolve_active_scope,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from core.services.workbench.run.compute import compute_candidate_run
from core.services.workbench.run.input import prepare_business_input, select_scope
from core.services.workbench.run.jobs_facts import closure_projections, run_execution_projections
from core.services.workbench.run.preflight_facts import PreflightFacts
from tests.workbench.execution_ledger_support import LedgerCase, all_rows
from tests.workbench.identity_metadata_support import insert_row


class RunCase(LedgerCase):
    def batch(self, code, **patch):
        values = dict(batch_id=code, part_no="P1", quantity=3,
                      due_date="2026-09-25", ready_status="yes", priority="normal")
        values.update(patch)
        insert_row(self.conn, "Batches", values)

    def operation(self, batch="B1", seq=1, **patch):
        values = dict(op_code=f"{batch}-{seq}", batch_id=batch, seq=seq, op_type_id="T1",
                      op_type_name="Turning", source="internal", setup_hours=0, unit_hours=0.25,
                      machine_id="M1", operator_id="O1")
        values.update(patch)
        insert_row(self.conn, "BatchOperations", values)
        op_id = self.conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (values["op_code"],)).fetchone()[0]
        if values["source"] == "external":
            self.conn.execute(
                """INSERT INTO BatchExternalContexts(
                    operation_id, part_no, sequence, template_operation_id, template_status,
                    group_id, start_sequence, end_sequence, merge_mode,
                    total_days, supplier_id, group_ref, template_operation_ref, origin, captured_at
                )
                SELECT o.id, b.part_no, o.seq, t.id, t.status, t.ext_group_id,
                    g.start_seq, g.end_seq, g.merge_mode, g.total_days, g.supplier_id, r.ref, tr.ref,
                    'template_copy', CURRENT_TIMESTAMP
                FROM BatchOperations o
                JOIN Batches b ON b.batch_id = o.batch_id
                LEFT JOIN PartOperations t ON t.part_no = b.part_no AND t.seq = o.seq
                LEFT JOIN ExternalGroups g ON g.group_id = t.ext_group_id
                LEFT JOIN WorkbenchEntityRefs tr ON tr.kind = 'template_operation'
                    AND tr.entity_key = CAST(t.id AS TEXT) AND tr.active = 1
                LEFT JOIN WorkbenchEntityRefs r ON r.kind = 'template_external_group'
                    AND r.entity_key = g.group_id AND r.active = 1
                WHERE o.id = ?""",
                (op_id,),
            )
        return op_id

    def settings(self, *batch_ids, **patch):
        result = dict(batch_refs=[self.ref("batch", code) for code in (batch_ids or ("B1",))],
                      start_date="2026-09-09", end_date="2026-09-25", ready_check=True,
                      missing_resource_policy="auto_assign", completed_policy="preserve_actuals")
        result.update(patch)
        return result

    def projections(self, *batch_ids, start_date="2026-09-09", **patch):
        # 直接走生产 run_execution_projections：所选批次、上一版正式计划所涉批次与 start_date 之后的范围外非外协报工。
        selected = batch_ids or tuple(
            row[0] for row in self.conn.execute("SELECT batch_id FROM Batches ORDER BY batch_id")
        )
        run_input = admit_preflight_input(self.settings(*selected, start_date=start_date, **patch))
        capture = ProductionFactsCapture(self.conn)
        with ExecutionLedgerService(self.conn).read_snapshot() as scope:
            # 与生产一样，先在同一读快照里绑定活跃闭包，再读身份与随历史增长的表。
            capture.bind_scope(resolve_active_scope(self.conn, batch_refs=run_input.settings["batch_refs"]))
            version = max((row["version"] for row in capture.table("ScheduleHistory")), default=0)
            closeout_by_batch = closeout_scope(capture.table("BatchOperations"), set(selected),
                                               capture.active_chassis_scope(version).batch_ids)
            facts = PreflightFacts(self.conn, ledger=scope, capture=capture)
            closure = closure_projections(facts, closeout_by_batch)
            return run_execution_projections(run_input.dates.start, closure, facts=facts)

    def config(self, **values):
        for key, value in values.items():
            self.conn.execute("UPDATE ScheduleConfig SET config_value=? WHERE config_key=?", (str(value), key))
        self.conn.commit()


@pytest.fixture(name="run_case")
def run_case(schema_conn):
    conn = schema_conn
    # These fixtures model an explicit historical 08:00-16:00 factory shift.
    # Unconfigured split-day defaults are exercised by calendar/material tests.
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    for key, value in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value)))
    case = RunCase(conn)
    case.batch("B1")
    case.op_id = case.operation()
    case.config(algo_mode="greedy", time_budget_seconds=60, freeze_window_enabled="no")
    yield case


DEFAULT_EVALUATED_AT = datetime(2026, 9, 10, 12)


def admitted_dispositions(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT):
    """The operation dispositions an admission classifies and archives for these settings."""
    return prepare_run_input(conn, settings, projections, evaluated_at=evaluated_at).dispositions


def compute_admitted(conn, settings, projections, dispositions, *, evaluated_at=DEFAULT_EVALUATED_AT):
    """Worker form: freeze a real scoped archive, then compute from ArchivedFactsCapture without live DB access."""
    admitted = admit_run_dispositions(dispositions)
    run_input = admit_preflight_input(settings)
    with candidate_read_snapshot(conn):
        capture = ProductionFactsCapture(conn)
        capture.bind_scope(resolve_active_scope(conn, batch_refs=run_input.settings["batch_refs"]))
        baseline_version = official_baseline(capture)["version"]
        busy_refs = [
            ref
            for ref, row in projections.by_ref.items()
            if row.execution_state != "unreported"
        ]
        archive = capture.scoped_archive(
            run_input.settings["batch_refs"],
            baseline_version=baseline_version,
            busy_operation_refs=busy_refs,
        )
    return compute_candidate_run(
        run_input,
        projections,
        capture=ArchivedFactsCapture(archive),
        dispositions=admitted,
        evaluated_at=evaluated_at,
    )


def compute_run(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT):
    """Admit, then compute as the worker does."""
    return compute_admitted(
        conn,
        settings,
        projections,
        admitted_dispositions(conn, settings, projections, evaluated_at=evaluated_at),
        evaluated_at=evaluated_at,
    )


def prepare_run_input(conn, settings, projections, *, evaluated_at=DEFAULT_EVALUATED_AT, **kwargs):
    """Production preparation form: input admitted on the submit side, caller-owned facts bound to one capture."""
    run_input = admit_preflight_input(settings)
    with candidate_read_snapshot(conn), PreflightFacts.open(conn) as facts:
        facts.capture.bind_scope(resolve_active_scope(conn, batch_refs=run_input.settings["batch_refs"]))
        return prepare_business_input(
            run_input,
            projections,
            facts=facts,
            selection=select_scope(facts, run_input.settings["batch_refs"]),
            evaluated_at=evaluated_at,
            **kwargs,
        )


def unchanged(case, action):
    before, changes = all_rows(case.conn), case.conn.total_changes
    try:
        return action()
    finally:
        assert all_rows(case.conn) == before
        assert case.conn.total_changes == changes
