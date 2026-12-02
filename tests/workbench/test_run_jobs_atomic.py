"""Failure injection at actual SQLite transaction boundaries; original rows survive."""

import json
import pickle
import sqlite3
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.decision_read_models import public_job_status
from core.services.workbench.facts.production_capture import CaptureScope, resolve_active_scope
from core.services.workbench.run import result_preparation, terminal
from core.services.workbench.run import worker as worker_module
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.run.worker_recovery import recover_unfinished_runs
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories import workbench_run_repo as run_repo_module
from data.repositories import workbench_run_result_repo as result_repo_module
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_history_catalog_repo import WorkbenchHistoryCatalogRepository
from data.repositories.workbench_preflight_facts_repo import SCOPED_TABLE_PREDICATES
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from data.repositories.workbench_run_result_repo import WorkbenchRunResultRepository
from tests._support.production_facts_dump import production_facts
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401
from tests.workbench.run_jobs_support import service


def test_worker_reuses_the_admission_dispositions_without_reclassifying(job_case, monkeypatch):
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run import input as run_input

    case = job_case
    accepted = case.accept(key="worker-reuses-admitted-dispositions")
    admitted = CandidateStore(case.conn).dispositions(accepted["run_ref"])
    assert admitted

    def reclassify(*_args, **_kwargs):
        raise AssertionError("worker 只读受理时存档的处置，不再重新分类")

    monkeypatch.setattr(run_input, "classify_rows", reclassify)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    receipt = json.loads(case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?",
                                           (accepted["run_ref"],)).fetchone()[0])
    assert "dispositions" not in receipt
    assert CandidateStore(case.conn).dispositions(accepted["run_ref"]) == admitted


def test_admission_refuses_execution_facts_over_the_stored_read_limit(job_case, monkeypatch):
    # CandidateStore.capture 按 MAX_FACT_BYTES 读回受理时保存的报工原件；超过这个上限的原件受理后再也读不出，
    # 所以受理前按最终字节数拒收，和现场资料归档同一条规则，不留下任何排产记录。
    from core.services.workbench.run import jobs as jobs_module

    case = job_case
    for seq in range(2, 40):
        case.operation("B1", seq=seq)
    case.conn.commit()
    first = case.accept(key="run-request-execution-limit-01")
    archive_bytes, execution_bytes = case.conn.execute(
        "SELECT length(CAST(conditions_archive_json AS BLOB)), length(CAST(execution_json AS BLOB)) "
        "FROM WorkbenchRunJobs WHERE run_ref=?", (first["run_ref"],)).fetchone()
    assert execution_bytes > archive_bytes + 1000
    monkeypatch.setattr(jobs_module, "MAX_FACT_BYTES", (archive_bytes + execution_bytes) // 2)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        case.accept(key="run-request-execution-limit-02")
    assert (rejected.value.code, rejected.value.status) == ("candidate_capacity_exceeded", 413)
    assert [row[0] for row in case.conn.execute("SELECT run_ref FROM WorkbenchRunJobs")] == [first["run_ref"]]


def test_spawned_compute_consumes_the_parent_admission_and_returns_actual_status(job_case):
    from web.bootstrap.run_compute_process import run_compute_in_process

    case = job_case
    accepted = case.accept(key="spawned-compute-single-admission")
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, compute_runner=run_compute_in_process).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete" and result["finished_at"] is not None and result["receipt_ref"]
    status = public_job_status(WorkbenchRunRepository(case.conn).status(accepted["run_ref"]))
    assert status["state"] == "complete" and status["result_persisted"] is True
    assert status["started_at"] is not None and status["finished_at"] == result["finished_at"] and status["receipt_ref"] == result["receipt_ref"]
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts WHERE run_ref=?", (accepted["run_ref"],)).fetchone()[0] == 1


def test_owned_file_compute_matches_thread_snapshot_types_and_payload(tmp_path, monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from core.infrastructure.database import get_connection
    from core.infrastructure.snapshot_connection import backup_to_file, open_readonly_immutable

    source = get_connection(str(tmp_path / "source.sqlite"))
    source.execute("CREATE TABLE Facts(day DATE, at TIMESTAMP, label TEXT)")
    source.execute("INSERT INTO Facts VALUES (?,?,?)", (date(2026, 10, 17), datetime(2026, 10, 17, 8, 0, 0, 123456), "原内容"))
    source.commit()
    # worker 读存下的规范输入走与排产记录同一处准入（admitted_run_input），这里给真实的存档形状。
    stored_input = {"batch_refs": ["b" * 48], "start_date": "2026-10-17", "end_date": "2026-10-17", "ready_check": False,
                    "missing_resource_policy": "auto_assign", "completed_policy": "preserve_actuals",
                    "material_strategy": "strict", "time_budget_seconds": 10}
    row = {"run_ref": "a" * 48, "execution_json": "[]", "normalized_input_json": json.dumps(stored_input),
           "revisions_json": "{}", "conditions_archive_json": "{}", "dispositions_json": "[]"}
    worker = WorkbenchRunWorker(source, clock=datetime.now)
    monkeypatch.setattr(worker_module, "_check_facts", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker_module, "resolve_active_scope", lambda *_args, **_kwargs: CaptureScope((), frozenset()))
    monkeypatch.setattr(worker_module, "admit_generation_facts", lambda _capture, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(WorkbenchRunRepository, "decision_read_model", lambda _self, _ref, fields: {f + "_json": "{}" for f in fields})
    monkeypatch.setattr(worker_module, "prepare_run_result", lambda value, *_args, **_kwargs: value)

    def compute(conn, normalized_input, projections, **_kwargs):
        assert conn.in_transaction
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO Facts VALUES (?,?,?)", (date(2026, 10, 18), datetime(2026, 10, 18, 8, 0), "写拒"))
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        fact = conn.execute("SELECT * FROM Facts").fetchone()
        assert isinstance(fact, sqlite3.Row) and type(fact["day"]) is date and type(fact["at"]) is datetime
        return {"day": fact["day"].isoformat(), "at": fact["at"].isoformat(), "label": fact["label"],
                "input": normalized_input, "execution": projections}

    monkeypatch.setattr(worker_module, "compute_candidate_run", compute)
    try:
        thread_payload = worker._compute(row)
        path = str(tmp_path / "owned.sqlite")
        backup_to_file(source, path)

        def no_second_copy(_source):
            raise AssertionError("An owned process snapshot must not be backed up again")

        monkeypatch.setattr(worker_module, "computation_database", no_second_copy)
        with open_readonly_immutable(path) as owned:
            traced_sql = []
            owned.set_trace_callback(traced_sql.append)
            process_payload = worker_module.compute_owned_snapshot(owned, row)
            owned.set_trace_callback(None)
            assert process_payload == thread_payload
            assert not any("query_only" in sql.lower() for sql in traced_sql), traced_sql
            with pytest.raises(sqlite3.OperationalError):
                owned.execute("INSERT INTO Facts VALUES (NULL,NULL,'write')")
    finally:
        source.close()


def test_receipt_write_failure_rolls_back_admission(job_case, monkeypatch):
    from collections import Counter

    from core.services.material.stage_availability import MaterialReadiness
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.scheduler.execution import execution_ledger_adapter
    from core.services.workbench.run import jobs, preflight_facts
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    case = job_case
    ref, token = case.intent()
    before = all_rows(case.conn)
    original_insert = WorkbenchCommandRepository.insert
    receipt_failures = []

    def fail(*args, **kwargs):
        receipt_failures.append("receipt_insert")
        raise sqlite3.OperationalError("accept receipt disk write failed")

    monkeypatch.setattr(WorkbenchCommandRepository, "insert", fail)
    with pytest.raises(WorkbenchCommandRejected) as not_saved:
        service(case.conn).accept(ref, token, "run-request-00000001")
    assert not_saved.value.code == "storage_failure"
    assert all_rows(case.conn) == before
    assert not case.conn.in_transaction
    assert receipt_failures == ["receipt_insert"]

    monkeypatch.setattr(WorkbenchCommandRepository, "insert", original_insert)
    input_checks = []
    input_admitted = WorkbenchRunRepository.input_admitted

    def checked_input(repo, input_ref):
        input_checks.append(input_ref)
        return input_admitted(repo, input_ref)

    monkeypatch.setattr(WorkbenchRunRepository, "input_admitted", checked_input)
    table_reads, preparations, statements = Counter(), Counter(), []
    calendars, material_indexes = [], []
    initialize_calendar, initialize_materials = CalendarEngine.__init__, MaterialReadiness.__init__

    def calendar_once(calendar, inputs):
        calendars.append(inputs)
        initialize_calendar(calendar, inputs)

    def materials_once(readiness, **tables):
        material_indexes.append(readiness)
        initialize_materials(readiness, **tables)

    monkeypatch.setattr(CalendarEngine, "__init__", calendar_once)
    monkeypatch.setattr(MaterialReadiness, "__init__", materials_once)
    capture_table = WorkbenchPreflightFactsRepository.capture_table
    def capture_once(repo, name):
        table_reads[name] += 1
        return capture_table(repo, name)
    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", capture_once)
    for module, name in ((jobs, "GenerationFacts"), (preflight_facts, "build_schedule_config_snapshot"),
                         (execution_ledger_adapter, "current_execution_plan")):
        original = getattr(module, name)
        def prepared_once(*args, _name=name, _original=original, **kwargs):
            preparations[_name] += 1
            return _original(*args, **kwargs)
        monkeypatch.setattr(module, name, prepared_once)
    case.conn.set_trace_callback(statements.append)
    accepted = service(case.conn).accept(ref, token, "run-request-00000001")
    case.conn.set_trace_callback(None)
    assert accepted["replayed"] is False and input_checks == [ref]
    assert table_reads and set(table_reads.values()) == {1}
    # 受理的检查与准备都在写锁外做完：锁里只有命令框架的两次回执查询、取库版本标记，3 条业务写入和 1 条回执写入。
    # 触发器内的语句：SQLite 3.35 以“--”前缀回显，3.50 起改为把所属顶层 INSERT 再回显一遍；只折叠紧邻的同文
    # INSERT 回显，查询照原样计数。
    traced = [sql for sql in statements[next(i for i, sql in enumerate(statements) if sql == "BEGIN IMMEDIATE"):]
              if not sql.startswith("--")]
    locked = [
        sql for index, sql in enumerate(traced)
        if index == 0 or not (sql.startswith("INSERT") and sql == traced[index - 1])
    ]
    assert [sql.split(" FROM ")[1].split()[0] for sql in locked if sql.startswith("SELECT")] == [
        "WorkbenchCommandReceipts"]
    assert sum("PRAGMA DATA_VERSION" in sql.upper() for sql in locked) == 1
    assert [sql.split()[2].split("(")[0] for sql in locked if sql.startswith("INSERT")] == [
        "WorkbenchRunJobs", "WorkbenchRunDecisionReadModels", "WorkbenchHistoryEntries", "WorkbenchCommandReceipts"]
    # 随历史增长的表只读活跃闭包，每张都走主键或索引查找（只扫传参的 json_each 虚表）。
    captured = {sql.split(' FROM "', 1)[1].split('"', 1)[0]: sql for sql in statements if sql.startswith("SELECT +")}
    for name in SCOPED_TABLE_PREDICATES:
        plan = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + captured[name])]
        assert all(not detail.startswith("SCAN") or "VIRTUAL TABLE" in detail for detail in plan), (name, plan)
    assert preparations == {"GenerationFacts": 1, "build_schedule_config_snapshot": 1, "current_execution_plan": 1}
    assert calendars == [] and len(material_indexes) == 1
    assert not any(sql.upper().startswith("SELECT") and "FROM WORKBENCHRUNJOBS" in sql.upper()
                   and any(field in sql.upper() for field in ("REVISIONS_JSON", "CONDITIONS_ARCHIVE_JSON", "EXECUTION_JSON", "BASELINE_JSON"))
                   for sql in statements)
    assert set(accepted) == {"ok", "result", "run_ref", "receipt_ref", "replayed"}
    actual = service(case.conn).get(accepted["run_ref"])
    assert actual["scope_summary"]["run_options"]["time_budget_seconds"] == 60
    original_job = public_job_status(WorkbenchRunRepository(case.conn).status(accepted["run_ref"]))
    assert actual == original_job
    after = all_rows(case.conn)
    input_checks.clear()
    statements.clear()
    case.conn.set_trace_callback(statements.append)
    replayed = service(case.conn).accept(ref, "expired-token-is-not-revalidated", "run-request-00000001")
    case.conn.set_trace_callback(None)
    assert replayed["replayed"] is True and replayed["run_ref"] == accepted["run_ref"]
    # 已提交的同一请求直接重放：不取写锁，不查检查结果是否用过，也不读任何现场表。
    assert replayed["receipt_ref"] == accepted["receipt_ref"] and input_checks == []
    assert "BEGIN IMMEDIATE" not in statements and not any(sql.startswith("SELECT +") for sql in statements)
    assert all_rows(case.conn) == after
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).accept(ref, token, "run-request-00000002")
    assert rejected.value.code == "input_already_used" and input_checks == [ref]
    assert all_rows(case.conn) == after
    assert not case.conn.in_transaction
    with pytest.raises(WorkbenchCommandRejected) as budget_type:
        case.preflight(dict(case.settings(), time_budget_seconds=True))
    assert budget_type.value.code == "invalid_input" and budget_type.value.status == 422
    case.config(graph_analysis_mode="off")
    budget_ref, budget_token = case.intent(dict(case.settings(), time_budget_seconds=10))
    assert budget_ref != ref
    prepare_admission = jobs.WorkbenchRunService._prepare_admission
    def actual_budget(svc, admission, *args):
        prepared = admission.preflight
        assert prepared.config_snapshot.time_budget_seconds == 60
        assert admission.business_input.config.time_budget_seconds == prepared.run_options["time_budget_seconds"] == 10
        assert admission.business_input.config.graph_analysis_mode == prepared.run_options["graph_analysis_mode"] == "off"
        return prepare_admission(svc, admission, *args)
    monkeypatch.setattr(jobs.WorkbenchRunService, "_prepare_admission", actual_budget)
    budget_run = service(case.conn).accept(budget_ref, budget_token, "run-request-00000003")
    assert service(case.conn).get(budget_run["run_ref"])["scope_summary"]["run_options"]["time_budget_seconds"] == 10
    assert case.conn.execute("SELECT config_value FROM ScheduleConfig WHERE config_key='time_budget_seconds'").fetchone()[0] == "60"


def test_scoped_identity_capture_does_not_walk_inactive_history(schema_conn):
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    conn = schema_conn
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES (?,?)", [(f"M{i}", f"M{i}") for i in range(20)])
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [(f"O{i}", f"O{i}") for i in range(20)])
    conn.executemany("INSERT INTO Parts(part_no,part_name) VALUES (?,?)", [(f"P{i}", f"P{i}") for i in range(20)])
    conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status,priority) VALUES (?,?,1,'2026-10-01','yes','normal')",
        [(f"B{i}", f"P{i}") for i in range(20)],
    )
    repo = WorkbenchPreflightFactsRepository(conn)
    repo.bind_scope((), ["B0", "B3"])

    def captured_steps():
        steps = [0]

        def count():
            steps[0] += 1
            return 0

        conn.set_progress_handler(count, 1)
        try:
            _columns, rows = repo.capture_table("WorkbenchEntityRefs")
        finally:
            conn.set_progress_handler(None, 1)
        return steps[0], len(rows)

    captured_steps()  # 先读一次，让表结构缓存不计入下面的比较。
    before = captured_steps()
    # 失效的历史身份随真实主表增删不断增长：按种类范围读有效身份不能顺 (kind, active) 索引扫进墓碑行。
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES (?,?)", [(f"TM{i}", f"TM{i}") for i in range(250)])
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [(f"TO{i}", f"TO{i}") for i in range(250)])
    conn.executemany("INSERT INTO Parts(part_no,part_name) VALUES (?,?)", [(f"TP{i}", f"TP{i}") for i in range(250)])
    conn.executemany(
        "INSERT INTO Materials(material_id,name,unit,stock_qty,status) VALUES (?,?,'kg',0,'active')",
        [(f"TMAT{i}", f"TMAT{i}") for i in range(250)],
    )
    conn.execute("DELETE FROM Machines WHERE machine_id LIKE 'TM%'")
    conn.execute("DELETE FROM Operators WHERE operator_id LIKE 'TO%'")
    conn.execute("DELETE FROM Parts WHERE part_no LIKE 'TP%'")
    conn.execute("DELETE FROM Materials WHERE material_id LIKE 'TMAT%'")
    assert captured_steps() == before
    assert before[1] == 60 + 2


def test_result_second_write_and_receipt_failure_are_all_atomic(job_case, monkeypatch):
    case = job_case
    accepted = case.accept()
    captured_scope = service(case.conn).get(accepted["run_ref"])["scope_summary"]
    # 受理摘要：所选批次的全部工序与受理时的主目标（内部码只在 run_options 里，界面读它的中文名）。
    assert captured_scope["operation_count"] == 1
    assert (captured_scope["run_options"]["primary_objective"], captured_scope["objective_label"]) == ("min_overdue", "最少超期")
    before = production_facts(case.conn)
    save = WorkbenchRunResultRepository.save
    compute = worker_module.compute_owned_snapshot
    executed, computed, receipt_stage = [], [], []

    def capture_compute(snapshot, row):
        prepared = compute(snapshot, row)
        computed.append(prepared)
        return prepared

    def broken_save(repo, run_ref, candidates):
        save(repo, run_ref, candidates[:1])
        executed.append(repo.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks").fetchone()[0])
        raise sqlite3.OperationalError("second candidate write failed")

    def broken_finish_prepared(repo, run_ref, result, now):
        receipt_stage.append((
            repo.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidates").fetchone()[0],
            repo.conn.execute("SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE header_json IS NOT NULL").fetchone()[0],
            repo.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels").fetchone()[0],
        ))
        raise sqlite3.OperationalError("result receipt failed")

    monkeypatch.setattr(worker_module, "compute_owned_snapshot", capture_compute)
    monkeypatch.setattr(WorkbenchRunResultRepository, "save", broken_save)
    with pytest.raises(sqlite3.OperationalError):
        WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 12, 1, 0, 100000)).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert not case.conn.in_transaction
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidates").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE header_json IS NOT NULL").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0
    running = service(case.conn).get(accepted["run_ref"])
    assert running["state"] == "running" and running["scope_summary"] == captured_scope
    assert production_facts(case.conn) == before
    assert executed == [1] and len(computed) == 1

    monkeypatch.setattr(WorkbenchRunResultRepository, "save", save)
    monkeypatch.setattr(worker_module, "claim_run", lambda *_args: None)
    monkeypatch.setattr(WorkbenchRunRepository, "finish_prepared", broken_finish_prepared)
    with pytest.raises(sqlite3.OperationalError):
        WorkbenchRunWorker(
            case.conn,
            clock=lambda: datetime(2026, 9, 10, 12, 1, 0, 100000),
            compute_runner=lambda *_args, **_kwargs: computed[0],
        ).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert receipt_stage == [(1, 1, 1)]
    assert not case.conn.in_transaction
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidates").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE header_json IS NOT NULL").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0
    running = service(case.conn).get(accepted["run_ref"])
    assert running["state"] == "running" and running["scope_summary"] == captured_scope
    assert production_facts(case.conn) == before
    monkeypatch.undo()
    outcome = recover_unfinished_runs(
        case.conn,
        clock=lambda: datetime(2026, 9, 10, 12, 1, 0, 123456),
    )
    assert outcome["recovered"] == [accepted["run_ref"]]
    interrupted = service(case.conn).get(accepted["run_ref"])
    assert interrupted["state"] == "interrupted" and interrupted["scope_summary"] == captured_scope
    assert interrupted["finished_at"] == "2026-09-10T12:01:00.123456"


    # Completion and a repeated terminal execution share the same small status DTO.
    next_run = case.accept(key="run-request-status-0002")
    status_reads, ownership_reads = [], []
    original_status, original_head = WorkbenchRunRepository.status, WorkbenchRunRepository.head

    def small_read(method, observed):
        def read(repo, ref):
            def authorize(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ:
                    observed.append((table, column))
                    if table == "WorkbenchRunCandidateTasks" or (
                            table == "WorkbenchRunJobs" and column in ("normalized_input_json", "revisions_json", "conditions_archive_json", "execution_json")) or (
                            table == "WorkbenchRunReceipts" and column == "result_json"):
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            repo.conn.set_authorizer(authorize)
            try:
                return method(repo, ref)
            finally:
                repo.conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        return read

    monkeypatch.setattr(WorkbenchRunRepository, "status", small_read(original_status, status_reads))
    monkeypatch.setattr(WorkbenchRunRepository, "head", small_read(original_head, ownership_reads))
    phase, encodings, packets, artifacts, models = ["prepare"], [], [], [], []
    original_json = canonical_json
    original_prepare = worker_module.prepare_run_result
    original_artifacts = result_preparation._prepare_result_artifacts
    original_models = result_preparation.build_decision_read_models
    original_persist = WorkbenchRunWorker._persist

    def encode_once(value):
        encoded = original_json(value)
        encodings.append((phase[0], encoded))
        return encoded

    def capture_artifacts(*args, **kwargs):
        raw = original_artifacts(*args, **kwargs)
        artifacts.append(raw)
        return raw

    def capture_models(*args, **kwargs):
        raw = original_models(*args, **kwargs)
        models.append(raw)
        return raw

    def prepare_once(*args, **kwargs):
        prepared = original_prepare(*args, **kwargs)
        packets.append(prepared)
        return prepared

    def persist_encoded(worker, *args, **kwargs):
        phase[0] = "persist"
        try:
            return original_persist(worker, *args, **kwargs)
        finally:
            phase[0] = "returned"

    finished_bodies, finished_digests, original_finished = [], [], terminal.record_run_finished

    def record_finished(conn, **kwargs):
        finished_bodies.append(kwargs["result"])
        finished_digests.append(kwargs["entry_digests"])
        return original_finished(conn, **kwargs)

    monkeypatch.setattr(run_repo_module, "canonical_json", encode_once)
    monkeypatch.setattr(result_repo_module, "canonical_json", encode_once)
    monkeypatch.setattr(result_preparation, "_prepare_result_artifacts", capture_artifacts)
    monkeypatch.setattr(result_preparation, "build_decision_read_models", capture_models)
    monkeypatch.setattr(worker_module, "prepare_run_result", prepare_once)
    monkeypatch.setattr(WorkbenchRunWorker, "_persist", persist_encoded)
    monkeypatch.setattr(terminal, "record_run_finished", record_finished)
    completed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(next_run["run_ref"], admit_claim=nullcontext(True))
    assert len(packets) == len(artifacts) == len(models) == 1
    packet = packets[0]
    assert pickle.loads(pickle.dumps(packet)) == packet
    assert set(packet.result) == {"state", "result_json", "error_json"}
    assert packet.result_body is artifacts[0][1]
    # The completion transaction hands the history entry the prepared body and digests; neither archive nor receipt is decoded back.
    assert len(finished_bodies) == 1 and finished_bodies[0] is packet.result_body
    assert finished_digests == [packet.entry_digests]
    assert json.loads(packet.result["result_json"]) == packet.result_body.document()
    storage_json = [packet.result["result_json"], packet.result["error_json"]]
    for encoded, raw in zip(packet.candidates, artifacts[0][0]):
        assert set(encoded) == {"candidate_ref", "key", "sequence", "task_count", "artifact_json", "tasks"}
        assert json.loads(encoded["artifact_json"]) == raw["artifact"]
        assert json.loads(encoded["artifact_json"])["target_objectives"] == artifacts[0][1].selection["target_objectives"]
        storage_json.append(encoded["artifact_json"])
        for task, raw_task in zip(encoded["tasks"], raw["tasks"]):
            assert set(task) == {
                "row_ref", "operation_ref", "ordinal", "op_id", "source", "machine_id", "operator_id",
                "start_us", "end_us", "locked",
            }
            for field in ("op_id", "source", "machine_id", "operator_id"):
                assert task[field] == raw_task[field]
            start, end = raw_task["start_time"], raw_task["end_time"]
            assert (task["start_us"], task["end_us"]) == (datetime_to_us(start), datetime_to_us(end))
            assert bool(task["locked"]) is raw_task["locked"]
    for encoded, raw in [(packet.read_models["run_model"], models[0]["run_model"])] + list(zip(
            packet.read_models["candidate_models"], models[0]["candidate_models"])):
        for key, value in encoded.items():
            if key.endswith("_json"):
                assert value is None and raw[key[:-5]] is None or json.loads(value) == raw[key[:-5]]
                if value is not None:
                    storage_json.append(value)
        assert not any(key in encoded for key in ("header", "context", "memberships", "calendar", "official", "process",
                                                   "summary", "preparation", "completion", "arrangements"))
    for row in packet.read_models["side_batches"]:
        storage_json.append(row["detail_json"])
    for row in packet.read_models["operation_catalog"]:
        storage_json.append(row["label_json"])
    for row in packet.read_models["side_operations"]:
        storage_json.append(row["resource_refs_json"])
        if row["arrangement_json"] is not None:
            storage_json.append(row["arrangement_json"])
        storage_json.append(row["preparation_json"])
    for row in packet.read_models["side_resources"]:
        storage_json.append(row["window_rows_json"])
        storage_json.append(row["day_filter_summaries_json"])
        storage_json.append(row["drill_bounds_json"])
    for row in packet.read_models["side_resource_days"]:
        storage_json.append(row["period_json"])
    assert Counter(encoded for during, encoded in encodings if during == "prepare") == Counter(storage_json)
    assert not any(during == "persist" for during, encoded in encodings)
    receipt_json = case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0]
    assert receipt_json == packet.result["result_json"]
    # 优化过程只存一份：决策读模型的 process_json；回执不再重复保存。
    assert "unified_process" not in json.loads(receipt_json)
    assert json.loads(packet.read_models["run_model"]["process_json"]) == artifacts[0][2]
    assert "unified_process" not in json.loads(receipt_json)["summary"]["algo"]["candidate_comparison"]
    print("U4_STORAGE_COUNTS", json.dumps({"prepared_json_columns": len(storage_json),
        "prepare_encoding_calls": sum(during == "prepare" for during, encoded in encodings),
        "persist_encoding_calls": sum(during == "persist" for during, encoded in encodings)}))
    assert completed["state"] == "complete"
    persisted_status = service(case.conn).get(next_run["run_ref"])
    assert persisted_status["state"] == "complete" and len(persisted_status["candidates"]) == 1
    called = []
    repeated = WorkbenchRunWorker(case.conn, clock=datetime.now,
                                  compute_runner=lambda *args, **kwargs: called.append(True)).execute(next_run["run_ref"], admit_claim=nullcontext(True))
    assert repeated == {"run_ref": next_run["run_ref"], "state": "complete"} and called == []
    assert status_reads and ownership_reads
    assert all(table != "WorkbenchRunCandidateTasks" for table, column in status_reads + ownership_reads)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0] == 1
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0] == 1


def test_history_entry_failure_rolls_back_the_receipt_and_terminal_state_it_follows(job_case, monkeypatch):
    """完成事务里历史条目写不进去：同一事务已写的候选、读模型、回执和终态一起回滚，作业停在认领后的 running。"""
    case = job_case
    run_ref = case.accept()["run_ref"]
    claim, claimed, seen = worker_module.claim_run, [], []

    def observe_claim(*args):
        result = claim(*args)
        claimed.append(all_rows(case.conn))
        return result

    def failing_entry(repo, params):
        seen.append((repo.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0],
                     repo.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()[0]))
        raise sqlite3.OperationalError("history entry write failed")

    monkeypatch.setattr(worker_module, "claim_run", observe_claim)
    monkeypatch.setattr(WorkbenchHistoryCatalogRepository, "update_run_entry", failing_entry)
    with pytest.raises(sqlite3.OperationalError):
        WorkbenchRunWorker(case.conn, clock=datetime.now).execute(run_ref, admit_claim=nullcontext(True))
    # 写历史时回执和终态已在同一事务里；失败后库与认领刚提交时逐行相同。
    assert seen == [(1, "complete")]
    assert not case.conn.in_transaction
    assert all_rows(case.conn) == claimed[0]
    assert service(case.conn).get(run_ref)["state"] == "running"


def test_claim_barrier_reads_the_run_head_but_no_admitted_archive(job_case):
    """宿主关停要等认领屏障：屏障里的语句只读任务头；计算要用的受理归档大列在认领之后、屏障之外才读。"""
    case = job_case
    run_ref = case.accept()["run_ref"]
    inside = []

    def authorize(action, table, column, _database, _trigger):
        if action == sqlite3.SQLITE_READ:
            inside.append((table, column))
        return sqlite3.SQLITE_OK

    @contextmanager
    def observed_barrier():
        case.conn.set_authorizer(authorize)
        try:
            yield True
        finally:
            case.conn.set_authorizer(lambda *_args: sqlite3.SQLITE_OK)

    outcome = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(run_ref, admit_claim=observed_barrier())
    assert outcome["state"] == "complete"
    job_columns = {column for table, column in inside if table == "WorkbenchRunJobs"}
    assert {"request_key", "input_ref", "state"} <= job_columns
    assert not job_columns & {"normalized_input_json", "revisions_json", "conditions_archive_json", "execution_json", "dispositions_json"}


def test_recovery_history_entry_failure_rolls_back_the_whole_batch(job_case, monkeypatch):
    """重启恢复在一个外层事务里逐个写中断终态；任一历史条目写不进去，整批读模型、回执和终态一起回滚。"""
    case = job_case
    runs = sorted(case.accept(key=key)["run_ref"] for key in ("recovery-history-run-01", "recovery-history-run-02"))
    before = all_rows(case.conn)
    update_entry, entries = WorkbenchHistoryCatalogRepository.update_run_entry, []

    def second_entry_fails(repo, params):
        entries.append(params[-1])
        if len(entries) == 2:
            raise sqlite3.OperationalError("history entry write failed")
        return update_entry(repo, params)

    monkeypatch.setattr(WorkbenchHistoryCatalogRepository, "update_run_entry", second_entry_fails)
    with pytest.raises(sqlite3.OperationalError):
        recover_unfinished_runs(case.conn, clock=datetime.now)
    assert entries == ["run:" + ref for ref in runs]
    assert not case.conn.in_transaction
    assert all_rows(case.conn) == before

    monkeypatch.undo()
    assert recover_unfinished_runs(
        case.conn,
        clock=datetime.now,
    ) == {"recovered": runs, "scheduling_busy": False}
    for ref in runs:
        receipt_ref = case.conn.execute("SELECT receipt_ref FROM WorkbenchRunReceipts WHERE run_ref=?", (ref,)).fetchone()[0]
        assert service(case.conn).get(ref)["state"] == "interrupted"
        assert tuple(case.conn.execute("SELECT state, receipt_ref FROM WorkbenchHistoryEntries WHERE entry_ref=?",
                                       ("run:" + ref,)).fetchone()) == ("interrupted", receipt_ref)


def test_worker_shares_capture_inside_compute_and_recaptures_only_for_persistence(job_case, monkeypatch):
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    case = job_case
    accepted = case.accept()
    captures, tables = [], Counter()
    initialize, read = ProductionFactsCapture.__init__, WorkbenchPreflightFactsRepository.capture_table

    def capture_once(capture, conn):
        captures.append(conn)
        initialize(capture, conn)

    def table_once(repo, name):
        tables[id(repo.conn), name] += 1
        return read(repo, name)

    monkeypatch.setattr(ProductionFactsCapture, "__init__", capture_once)
    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", table_once)
    completed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert completed["state"] == "complete"
    assert len(captures) == 2 and captures[0] is not case.conn and captures[1] is case.conn
    assert tables and set(tables.values()) == {1}


_RUN_KEY = "run-request-00000001"


@pytest.mark.parametrize("method,path,endpoint_name,failure", [
    ("GET", "/runs/" + "a" * 32, "run_api_failures.get_scheduling_run", RuntimeError("run service broke")),
    ("POST", "/runs", "run_api_failures.accept_scheduling_run", RuntimeError("run service broke")),
], ids=["read-unexpected", "accept-unexpected"])
def test_run_api_500_logs_the_request_ref_shown_to_the_user(monkeypatch, caplog, method, path, endpoint_name, failure):
    """排产运行接口复用 api_endpoint 统一 500 边界：日志记下的编号就是用户看到的「下方编号」，原始异常留在日志里。"""
    import logging
    from types import SimpleNamespace

    from flask import Blueprint, Flask

    from core.services.workbench import messages
    from web.routes.workbench import scheduling_jobs
    from web.runtime_host import install_wall_clock

    def broken(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(scheduling_jobs, "_service", lambda: SimpleNamespace(get=broken, accept=broken))
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    bp = Blueprint("run_api_failures", __name__)
    scheduling_jobs.register_scheduling_job_routes(bp)
    app.register_blueprint(bp)
    body = {"input_ref": "input", "write_token": "token", "request_key": _RUN_KEY} if method == "POST" else None
    with caplog.at_level(logging.ERROR):
        response = app.test_client().open("/api/workbench/v1/scheduling" + path, method=method, json=body)
    assert response.status_code == 500, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    result = response.get_json()
    error = result["error"]
    assert result["committed"] is False
    assert (error["code"], error["message"]) == ("storage_failure", messages.FAILURE)
    assert "result_target" not in error
    expected_log = f"工作台请求发生未预期错误 endpoint={endpoint_name} request_ref={error['request_ref']}"
    record, = [item for item in caplog.records if item.getMessage() == expected_log]
    assert record.exc_info[1] is failure


def test_run_preview_admission_issues_do_not_mutate_preflight_blockers_and_block_accept(job_case):
    from core.services.workbench.run.jobs import WorkbenchRunService
    from tests.workbench.run_jobs_support import RUN_NOW
    from web.routes.workbench.preflight import admit_preflight_input_token, evaluate_preflight_input_prepared
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = job_case
    ref_ok = case.preflight()
    observed = []

    def tracking_resolver(conn, admitted_input, *, facts, material_day):
        prepared = evaluate_preflight_input_prepared(conn, admitted_input, facts=facts, material_day=material_day)
        observed.append(prepared)
        return prepared

    run_svc = WorkbenchRunService(
        case.conn,
        integration_enabled=True,
        input_resolver=tracking_resolver,
        input_admitter=admit_preflight_input_token,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: RUN_NOW,
    )
    # 先在合法配置下通过真实 preview 取得合法写票，绝不绕过预检伪造写票。
    valid_preview = run_svc.preview(admit_preflight_input_token(ref_ok), now=RUN_NOW)
    real_token = valid_preview["write_context"]["write_token"]
    assert real_token is not None and len(observed) == 1

    # 配置变为非法后，旧合法写票因 ScheduleConfig 修订推进被 snapshot_stale 拦截，绝不放行。
    case.config(time_budget_seconds="not-an-int")
    with pytest.raises(WorkbenchCommandRejected) as stale_after_config:
        run_svc.accept(ref_ok, real_token, "run-request-admission-stale-config-01")
    assert stale_after_config.value.code == "snapshot_stale"

    # 非法配置下重新预检：不签发写票，且 admission.issues 不原地污染 preflight.data["blockers"]。
    ref_bad = case.preflight()
    preview = run_svc.preview(admit_preflight_input_token(ref_bad), now=RUN_NOW)
    assert observed[-1].data["blockers"] == []
    assert preview["write_context"]["capabilities"]["scheduling.run"] is False
    assert preview["write_context"]["write_token"] is None
    assert preview["write_context"]["blocked_reasons"]

    # 第 0 步纯内存验票：错票/过期票在读库与预检前直接拒绝 stale_write。
    calls_before_bad_token = len(observed)
    with pytest.raises(WorkbenchCommandRejected) as bad_token:
        run_svc.accept(ref_bad, "unused-write-token", "run-request-admission-bad-token-01")
    assert bad_token.value.code == "stale_write"
    assert len(observed) == calls_before_bad_token


def test_decision_read_model_row_is_admitted_once_and_finished_once(job_case):
    """受理一次写下决策读模型行（无表头）与任务行处置列；终态只补写一次表头与结论列，受理范围、处置和日历归档不再改写。"""
    case = job_case
    run_ref = case.accept(key="decision-row-lifecycle-01")["run_ref"]
    sql = "SELECT * FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"
    admitted = dict(case.conn.execute(sql, (run_ref,)).fetchone())
    assert admitted["header_json"] is None and admitted["process_json"] is None
    assert "dispositions_json" not in admitted
    assert all(admitted[name + "_json"] is not None for name in ("scope", "context", "memberships",
                                                                  "calendar", "official", "official_arrangements"))
    assert "arrangements" not in json.loads(admitted["official_json"])
    # 无基准候选的参照按需在读取时算，不进受理存档。
    assert "missing_candidate_reference" not in json.loads(admitted["context_json"])
    # 日历归档只留设备与人员的永久编号，即日历按资源读取的那两类。
    archive = json.loads(case.conn.execute("SELECT conditions_archive_json FROM WorkbenchRunJobs WHERE run_ref=?",
                                           (run_ref,)).fetchone()[0])
    calendar = json.loads(admitted["calendar_json"])
    kind = archive["columns"]["WorkbenchEntityRefs"].index("kind")
    assert {row[kind] for row in archive["tables"]["WorkbenchEntityRefs"]} > {"machine", "operator"}
    assert calendar["columns"] == {name: archive["columns"][name] for name in calendar["columns"]}
    assert calendar["tables"]["WorkbenchEntityRefs"] == [
        row for row in archive["tables"]["WorkbenchEntityRefs"] if row[kind] in ("machine", "operator")]
    assert all(calendar["tables"][name] == archive["tables"][name] for name in calendar["tables"] if name != "WorkbenchEntityRefs")
    with pytest.raises(sqlite3.IntegrityError, match="run admission is immutable"):
        case.conn.execute("UPDATE WorkbenchRunJobs SET dispositions_json='[]' WHERE run_ref=?", (run_ref,))
    case.conn.rollback()
    for statement in ("UPDATE WorkbenchRunDecisionReadModels SET process_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', scope_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', calendar_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', official_arrangements_json='{}' WHERE run_ref=?",
                      "DELETE FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"):
        with pytest.raises(sqlite3.IntegrityError, match="run read model is permanent"):
            case.conn.execute(statement, (run_ref,))
    case.conn.rollback()

    assert WorkbenchRunWorker(case.conn, clock=datetime.now).execute(run_ref, admit_claim=nullcontext(True))["state"] == "complete"
    finished = dict(case.conn.execute(sql, (run_ref,)).fetchone())
    assert json.loads(finished["header_json"])["state"] == "complete" and finished["process_json"] is not None
    assert {name: finished[name] for name in ("scope_json", "calendar_json", "official_arrangements_json")} == {
        name: admitted[name] for name in ("scope_json", "calendar_json", "official_arrangements_json")}
    assert "default_resource_cohorts" in json.loads(finished["official_json"])
    assert "arrangements" not in json.loads(finished["official_json"])
    for statement in ("UPDATE WorkbenchRunDecisionReadModels SET header_json='{}' WHERE run_ref=?",
                      "DELETE FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"):
        with pytest.raises(sqlite3.IntegrityError, match="run read model is permanent"):
            case.conn.execute(statement, (run_ref,))
    case.conn.rollback()


def test_durable_value_unwraps_enum_dict_keys_and_rejects_collisions():
    from enum import Enum

    from core.models.workbench_run_job import durable_value

    class Code(Enum):
        ALPHA = "alpha"
        BAD = (1, 2)

    assert durable_value({Code.ALPHA: 1, "beta": Code.ALPHA}) == {"alpha": 1, "beta": "alpha"}
    with pytest.raises(ValueError, match="collide"):
        durable_value({Code.ALPHA: 1, "alpha": 2})
    with pytest.raises(TypeError, match="text or integer"):
        durable_value({Code.BAD: 1})


def test_production_facts_capture_and_scoped_archive_make_zero_schema_queries(job_case, monkeypatch):
    from core.infrastructure import schema_declaration
    from core.services.workbench.facts.production_capture import (
        SCOPED_ARCHIVE_TABLES,
        ProductionFactsCapture,
        validate_production_archive,
    )

    case = job_case
    expected_tables = {
        row[0] for row in case.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    batch_ref = case.ref("batch", "B1")
    parse_calls = 0
    original_parse = schema_declaration._parse_schema

    def count_parse(schema_sql):
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(schema_sql)

    monkeypatch.setattr(schema_declaration, "_parse_schema", count_parse)
    schema_declaration._bundled_schema.cache_clear()

    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        capture = ProductionFactsCapture(case.conn)
        scope = resolve_active_scope(case.conn, batch_refs=[batch_ref])
        capture.bind_scope(scope)
        archive = capture.scoped_archive([batch_ref])
        validate_production_archive(archive)
        batches = capture.business_table("Batches")
    finally:
        case.conn.set_trace_callback(None)

    assert parse_calls == 1
    assert capture.scope == scope
    assert set(schema_declaration.declared_capture_tables()) == expected_tables
    assert "sqlite_sequence" in schema_declaration.declared_capture_tables()
    assert set(archive["tables"]) == SCOPED_ARCHIVE_TABLES
    assert len(batches) == 1
    assert statements
    assert not any("sqlite_master" in sql.lower() for sql in statements)
    assert not any("table_info" in sql.lower() for sql in statements)


def test_run_preview_write_token_expiry_is_capped_by_input_ref_expiry(job_case):
    from tests.workbench.run_jobs_support import RUN_NOW
    from web.public_token_registry import resolve_public_token_with_expiry
    from web.routes.workbench.preflight import INPUT_SCOPE, admit_preflight_input_token
    from web.routes.workbench.write_context import _SCOPE as WRITE_SCOPE

    case = job_case
    ref = case.preflight(ttl=120)
    _, input_expires = resolve_public_token_with_expiry(INPUT_SCOPE, ref, message="expired", field="input_ref")
    admitted = admit_preflight_input_token(ref)
    first = service(case.conn).preview(admitted, now=RUN_NOW)
    second = service(case.conn).preview(admitted, now=RUN_NOW)
    token = first["write_context"]["write_token"]
    assert token and second["write_context"]["write_token"] == token
    _, write_expires = resolve_public_token_with_expiry(WRITE_SCOPE, token, message="expired", field="write_token")
    assert write_expires <= input_expires


def test_accept_revalidates_input_ref_under_write_lock_after_concurrent_retry_saw_expiry(job_case, monkeypatch):
    import threading
    from contextlib import closing

    from core.services.workbench.commands import WorkbenchCommandService
    from tests.workbench.run_jobs_support import connection
    from web.public_token_registry import drop_public_token
    from web.routes.workbench.preflight import INPUT_SCOPE

    case = job_case
    ref, token = case.intent()
    key = "concurrent-expired-input-ref-001"
    prefetched = threading.Event()
    retry_done = threading.Event()
    original_commit = WorkbenchCommandService._commit

    def pause_before_lock(cmd_svc, *args, **kwargs):
        if cmd_svc.conn is case.conn:
            prefetched.set()
            assert retry_done.wait(timeout=10), "retry request did not finish"
        return original_commit(cmd_svc, *args, **kwargs)

    monkeypatch.setattr(WorkbenchCommandService, "_commit", pause_before_lock)

    first_outcome = {}

    def run_first():
        with case.app.app_context():
            try:
                first_outcome["result"] = service(case.conn).accept(ref, token, key)
            except WorkbenchCommandRejected as exc:
                first_outcome["error"] = exc

    worker_thread = threading.Thread(target=run_first)
    worker_thread.start()
    assert prefetched.wait(timeout=10), "first request did not finish prefetch"
    # 首请求已完成锁外 prefetch，此时原检查票到期（写票仍在注册表中）；同键重试在第二条真实连接先拿到 409 snapshot_stale。
    drop_public_token(INPUT_SCOPE, ref)
    with closing(connection(case.path)) as retry_conn:
        with pytest.raises(WorkbenchCommandRejected) as retry_err:
            service(retry_conn).accept(ref, token, key)
    assert (retry_err.value.code, retry_err.value.status) == ("snapshot_stale", 409)
    retry_done.set()
    worker_thread.join(timeout=10)
    assert not worker_thread.is_alive()
    assert "error" in first_outcome
    assert (first_outcome["error"].code, first_outcome["error"].status) == ("snapshot_stale", 409)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0


def test_accept_prefers_input_already_used_over_expired_ticket_and_rejection_skips_wake(job_case, monkeypatch):
    """同一检查票并发先用后锁内优先报 input_already_used；HTTP 确定拒绝绝不无效唤醒 worker。"""
    import threading
    from contextlib import closing
    from types import SimpleNamespace

    from flask import Blueprint, g

    from core.services.workbench.commands import WorkbenchCommandService
    from tests.workbench.run_jobs_support import connection
    from web.public_token_registry import drop_public_token
    from web.routes.workbench.preflight import INPUT_SCOPE
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = job_case
    ref, token = case.intent()
    prefetched = threading.Event()
    used_done = threading.Event()
    original_commit = WorkbenchCommandService._commit

    def pause_before_lock(cmd_svc, *args, **kwargs):
        if cmd_svc.conn is case.conn:
            prefetched.set()
            assert used_done.wait(timeout=10), "concurrent accept did not finish"
        return original_commit(cmd_svc, *args, **kwargs)

    monkeypatch.setattr(WorkbenchCommandService, "_commit", pause_before_lock)
    outcome = {}

    def run_loser():
        with case.app.app_context():
            try:
                outcome["result"] = service(case.conn).accept(ref, token, "concurrent-used-loser-001")
            except WorkbenchCommandRejected as exc:
                outcome["error"] = exc

    thread = threading.Thread(target=run_loser)
    thread.start()
    assert prefetched.wait(timeout=10)
    # 另一条真实连接先用同一 input_ref 提交受理，随后原检查票过期：原线程拿锁后必须报 input_already_used。
    with closing(connection(case.path)) as winner_conn:
        winner = service(winner_conn).accept(ref, token, "concurrent-used-winner-001")
        assert winner["result"] == "accepted"
    drop_public_token(INPUT_SCOPE, ref)
    used_done.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert isinstance(outcome.get("error"), WorkbenchCommandRejected)
    assert outcome["error"].code == "input_already_used"

    # HTTP 确定拒绝（错票 stale_write）不得调用 dispatcher.wake()。
    wakes = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: wakes.append(True))
    bp = Blueprint("workbench_run_wake_test", __name__)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = case.conn

    client = case.app.test_client()
    resp = client.post(
        "/api/workbench/v1/scheduling/runs",
        json={"input_ref": ref, "write_token": "bad-token", "request_key": "reject-no-wake-001"},
    )
    assert resp.status_code == 409 and resp.get_json()["error"]["code"] == "stale_write"
    assert wakes == []

    # BM-5：运行器未开通时，坏票仍须在 Step-0 先返 409 stale_write，合法票才返 503 run_worker_not_connected。
    fresh_ref, fresh_token = case.intent()
    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad_disabled:
        disabled_svc.accept(fresh_ref, "bad-token", "bm5-disabled-bad-token-01")
    assert (bad_disabled.value.code, bad_disabled.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as valid_disabled:
        disabled_svc.accept(fresh_ref, fresh_token, "bm5-disabled-valid-token-01")
    assert (valid_disabled.value.code, valid_disabled.value.status) == ("run_worker_not_connected", 503)


def test_run_preview_admits_input_ref_before_sql_once_and_accept_uses_confirm_live(job_case, monkeypatch):
    """F1：preview 进 SQL 前完成 input_ref 类型与令牌一次性准入（[]/{} 返 400 非 500、过期票不进库）；accept 锁内仅 confirm_live。"""
    from types import SimpleNamespace

    from flask import Blueprint, g

    from web.routes.workbench import preflight as preflight_routes
    from web.routes.workbench import write_context
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = job_case
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: None)
    bp = Blueprint("workbench_run_preview_admission_test", __name__)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = case.conn

    client = case.app.test_client()

    # 1. 非字符串 input_ref（[] / {}）与过期字符串均在查库前直接拒绝，零 SQL。
    sql_log = []
    case.conn.set_trace_callback(sql_log.append)
    try:
        for bad_ref in ([], {}, ""):
            resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": bad_ref})
            assert resp.status_code == 400, resp.get_data(as_text=True)
            assert resp.get_json()["error"]["code"] == "invalid_input"
        expired_resp = client.post(
            "/api/workbench/v1/scheduling/runs/preview", json={"input_ref": "expired-nonexistent-preflight-ref"}
        )
        assert expired_resp.status_code == 409, expired_resp.get_data(as_text=True)
        assert expired_resp.get_json()["error"]["code"] == "snapshot_stale"
    finally:
        case.conn.set_trace_callback(None)
    assert sql_log == []

    # 2. 合法 preview 仅解析一次 preflight 续读令牌（不再二次查表取 expires_at）。
    valid_ref = case.preflight()
    resolve_calls = []
    orig_resolve = preflight_routes.resolve_public_token_with_expiry

    def tracked_resolve(*args, **kwargs):
        resolve_calls.append(args)
        return orig_resolve(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(preflight_routes, "resolve_public_token_with_expiry", tracked_resolve)
        preview_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": valid_ref})
    assert preview_resp.status_code == 200, preview_resp.get_data(as_text=True)
    assert len(resolve_calls) == 1
    write_token = preview_resp.get_json()["data"]["write_context"]["write_token"]

    # 3. accept 锁内直接调 confirm_live，不重复走 confirm_snapshot。
    live_calls = []
    orig_confirm_live = write_context.AdmittedWriteContext.confirm_live

    def tracked_live(self):
        live_calls.append(self.token)
        return orig_confirm_live(self)

    with monkeypatch.context() as patch:
        patch.setattr(write_context.AdmittedWriteContext, "confirm_live", tracked_live)
        patch.setattr(
            write_context.AdmittedWriteContext,
            "confirm_snapshot",
            lambda _self, _snap: pytest.fail("accept 锁内不应再重复核对 {'input_ref': input_ref} 快照"),
        )
        accept_resp = client.post(
            "/api/workbench/v1/scheduling/runs",
            json={"input_ref": valid_ref, "write_token": write_token, "request_key": "f1-confirm-live-0001"},
        )
    assert accept_resp.status_code == 202, accept_resp.get_data(as_text=True)
    assert live_calls == [write_token]


def test_real_create_app_run_preview_admits_expired_input_ref_before_opening_db(db_env, monkeypatch):
    """OD10 + MINOR 4：真实 create_app() 下 POST /scheduling/runs/preview 延迟开库（坏票/过期真票开库 0 次，
    有效活票开库 1 次）；同路径 GET/HEAD 正常挂库并按无效排产编号返 400 invalid_input。"""
    import time

    from app import create_app
    from core.infrastructure.database import get_connection
    from tests.workbench.preflight_support import ref_for as preflight_batch_ref
    from tests.workbench.preflight_support import seed as seed_preflight
    from web import public_token_registry as registry_mod
    from web.bootstrap import factory

    app = create_app()
    with get_connection(db_env) as conn:
        seed_preflight(conn)
        batch_ref = preflight_batch_ref(conn)
    client = app.test_client()
    base_now = time.time()
    fake_now = [base_now]
    monkeypatch.setattr(registry_mod.time, "time", lambda: fake_now[0])

    # 先通过真实 preflight 签发两张真票（不做删库/删边车等假构造）。
    preflight_payload = {
        "batch_refs": [batch_ref],
        "start_date": "2026-09-09",
        "end_date": "2026-09-09",
        "ready_check": True,
        "missing_resource_policy": "auto_assign",
        "completed_policy": "preserve_actuals",
    }
    first_pre = client.post("/api/workbench/v1/scheduling/preflight", json=preflight_payload)
    assert first_pre.status_code == 200, first_pre.get_data(as_text=True)
    expired_ref = first_pre.get_json()["data"]["input_ref"]

    # 推进时钟越过 900s TTL，使第一张真票真实过期，再签第二张活票。
    fake_now[0] = base_now + 901.0
    second_pre = client.post("/api/workbench/v1/scheduling/preflight", json=preflight_payload)
    assert second_pre.status_code == 200, second_pre.get_data(as_text=True)
    live_ref = second_pre.get_json()["data"]["input_ref"]

    connect_calls = []
    orig_get_connection = factory.get_connection

    def tracked_get_connection(*args, **kwargs):
        connect_calls.append(args)
        return orig_get_connection(*args, **kwargs)

    monkeypatch.setattr(factory, "get_connection", tracked_get_connection)

    # 1. 非法格式与已过期真票在开库前直接拒绝（400/409），开库次数严格为 0。
    bad_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": []})
    assert bad_resp.status_code == 400 and bad_resp.get_json()["error"]["code"] == "invalid_input"
    assert len(connect_calls) == 0

    stale_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": expired_ref})
    assert stale_resp.status_code == 409, stale_resp.get_data(as_text=True)
    assert stale_resp.get_json()["error"]["code"] == "snapshot_stale"
    assert len(connect_calls) == 0

    # 2. 有效活票通过纯内存准入后按需打开正式库 1 次并成功返回 200。
    live_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": live_ref})
    assert live_resp.status_code == 200, live_resp.get_data(as_text=True)
    assert len(connect_calls) == 1

    # 3. MINOR 4：同路径 GET / HEAD 精确不走延迟开库白名单，正常挂 g.db 进入 get_scheduling_run 返 400 invalid_input。
    connect_calls.clear()
    get_resp = client.get("/api/workbench/v1/scheduling/runs/preview")
    assert get_resp.status_code == 400 and get_resp.get_json()["error"]["code"] == "invalid_input"
    assert len(connect_calls) == 1

    connect_calls.clear()
    head_resp = client.head("/api/workbench/v1/scheduling/runs/preview")
    assert head_resp.status_code == 400
    assert len(connect_calls) == 1
