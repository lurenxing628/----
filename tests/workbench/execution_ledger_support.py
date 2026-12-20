"""执行台账测试夹具：按生产建库口径造临时 SQLite 库，按候选采用的落库形状发布正式版本，
经生产报工写入与台账读取入口驱动用例。"""

import logging
from datetime import datetime

import pytest

from core.infrastructure.database import ensure_schema
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome
from core.services.execution.ledger_reader import project_loaded_fact_map, project_loaded_operation
from core.services.execution.projection import correction_view
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from tests._support.paths import REPO_ROOT
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_rows

NOW = datetime(2026, 9, 10, 12)
START, END = "2026-09-09T08:00:00", "2026-09-09T10:00:00"
PLAN_INTENT = {"reason": "台账夹具正式计划", "declared_operator": "fixture-operator"}


def current_database(path):
    """A fixture database built exactly as production creates a new one."""
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(REPO_ROOT / "schema.sql"))
    return open_test_connection(path)


def official_plan_ref(conn, version):
    return conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=?", (version,)).fetchone()[0]


def publish_official_plan(conn, version, rows, *, adopted_at=START, deferred_op_ids=()):
    """Publish an official version as a candidate adoption does: version, header, rows and receipt.

    ``rows`` are Schedule rows (op_id, machine_id, operator_id, start_time, end_time); ``deferred_op_ids`` are the
    version's material-deferred operations (``ensure_history_head``). The adopted candidate itself is not recorded,
    so readers record the legal archived-source gap for it. The caller owns the transaction.
    """
    candidate_ref, run_ref = format(0xC0000000 + version, "048x"), format(0xA0000000 + version, "048x")
    request_key = "fixture-plan-adopt-" + format(version, "04d")
    previous = conn.execute("SELECT max(version) FROM ScheduleHistory WHERE version<?", (version,)).fetchone()[0]
    baseline_ref = official_plan_ref(conn, previous) if previous is not None else None
    baseline_task_count = (
        conn.execute("SELECT COUNT(*) FROM Schedule WHERE version=?", (previous,)).fetchone()[0]
        if previous is not None
        else 0
    )
    times = [row[key] for row in rows for key in ("start_time", "end_time")]
    material_policy = {
        "ready_check": True,
        "material_strategy": "strict",
        "start_date": min(times)[:10],
        "end_date": max(times)[:10],
    }
    conn.execute("INSERT INTO ScheduleVersionSeq(version) VALUES (?)", (version,))
    plan_ref = ensure_history_head(
        conn,
        version,
        schedule_time=adopted_at,
        adopted_at=adopted_at,
        request_key=request_key,
        declared_operator=PLAN_INTENT["declared_operator"],
        application_operator="local-os-user",
        reason=PLAN_INTENT["reason"],
        source_ref=candidate_ref,
        source_label="方案 1",
        run_ref=run_ref,
        accepted_at=adopted_at,
        finished_at=adopted_at,
        baseline_version=previous,
        baseline_ref=baseline_ref,
        baseline_kind="admission_official",
        baseline_captured_at=adopted_at,
        baseline_captured_task_count=baseline_task_count,
        material_policy=material_policy,
        deferred_op_ids=deferred_op_ids,
    )
    insert_schedule_rows(conn, version, rows)
    official = {"plan_ref": plan_ref, "version": version, "kind": "official", "is_current_official": True,
                "baseline_ref": baseline_ref, "source_run_ref": run_ref}
    WorkbenchCommandRepository(conn).insert(
        request_key=request_key, receipt_ref=format(0xB0000000 + version, "032x"), action="scheduling.candidate.adopt",
        context_ref=candidate_ref, input_json=content_text(PLAN_INTENT, json_input=True),
        outcome=WorkbenchCommandOutcome("committed", {"candidate_ref": candidate_ref, "run_ref": run_ref,
                                                      "official_plan": official, "row_count": len(rows)}))
    return plan_ref


class LedgerCase:
    def __init__(self, conn):
        self.conn = conn
        self.ledger = ExecutionLedgerService(conn)
        self.writer = WorkbenchProductionReportService(conn, clock=lambda: NOW, actor_provider=lambda: "local-os-user")
        self.count = 0
        self.op_id = 0

    def op(self, code="OP1", *, seq=1, piece=None, batch="B1"):
        return self.conn.execute("""INSERT INTO BatchOperations(op_code,batch_id,seq,piece_id,op_type_id,op_type_name,source,setup_us,unit_us)
            VALUES (?,?,?,?,'T1','Turning','internal',0,0)""", (code, batch, seq, piece)).lastrowid

    def plan(self, version, ids, *, start=START, end=END):
        publish_official_plan(self.conn, version, [{"op_id": op_id, "machine_id": "M1", "operator_id": "O1",
                                                    "start_time": start, "end_time": end} for op_id in ids])
        self.conn.commit()

    def plan_ref(self, version):
        return official_plan_ref(self.conn, version)

    def task(self, version, op_id):
        return self.conn.execute(
            "SELECT task_ref FROM Schedule WHERE version=? AND op_id=?",
            (version, op_id),
        ).fetchone()[0]

    def ref(self, kind, key):
        return self.conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, key)).fetchone()[0]

    def task_projection(self, task_ref):
        """按任务所属计划读出该工序的执行投影；生产只按工序批量读投影，没有按任务编号单读的入口。"""
        with self.ledger.read_snapshot() as scope:
            task = self.ledger.repo.task_headers([task_ref])[task_ref]
            facts = self.ledger.load(
                scope,
                [task["operation_ref"]],
                comparison_task_refs={task["operation_ref"]: task_ref},
            )
            return project_loaded_operation(facts, task["operation_ref"])

    def report_projection(self, report_ref):
        """从所属工序的执行投影里取出这条报工；生产只按工序批量读投影，没有按报工单号单读的入口。"""
        with self.ledger.read_snapshot() as scope:
            header = self.ledger.repo.report_header(report_ref=report_ref)
            assert header is not None
            operation_ref = header["operation_ref"]
            projection = project_loaded_fact_map(self.ledger.load(scope, [operation_ref], include_history=False)).by_ref[operation_ref]
        return next(report for report in projection.reports if report.report_ref == report_ref)

    def report_history(self, report_ref):
        """这条报工的公开详情（含完整更正记录），与详情出口同样从带历史的读取组装。"""
        with self.ledger.read_snapshot() as scope:
            operation_ref = self.ledger.repo.report_header(report_ref=report_ref)["operation_ref"]
            facts = self.ledger.load(scope, [operation_ref])
            view = correction_view(project_loaded_operation(facts, operation_ref), facts["reports"][operation_ref])
        return next(report for report in view["reports"] if report["report_ref"] == report_ref)

    def values(self, quantity=1, **patch):
        return {"actual_start": START, "actual_end": END, "completed_quantity": quantity,
                "effective_processing_hours": 1.5, "actual_machine_ref": self.ref("machine", "M1"),
                "actual_operator_ref": self.ref("operator", "O1"), "remark": "", **patch}

    def external_values(self, quantity=1, **patch):
        """外协报工只填起止与数量，不带实际设备、实际人员和有效工时。"""
        return {"actual_start": START, "actual_end": END, "completed_quantity": quantity, "remark": "", **patch}

    def command(self, action, ref, payload, *, key=None, admit_context=None):
        from types import SimpleNamespace

        self.count += 1
        noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
        return self.writer.execute(action, ref, payload, request_key=key or f"ledger-command-{self.count:08d}",
            admit_context=admit_context or (lambda *_: noop))

@pytest.fixture(name="ledger_case")
def ledger_case(tmp_path):
    conn = current_database(tmp_path / "execution-ledger.sqlite")
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
    case = LedgerCase(conn)
    case.op_id = case.op()
    case.plan(1, [case.op_id])
    yield case
    conn.close()


def all_rows(conn):
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {table: [tuple(row) for row in conn.execute('SELECT * FROM "' + table + '" ORDER BY rowid')] for table in tables}
