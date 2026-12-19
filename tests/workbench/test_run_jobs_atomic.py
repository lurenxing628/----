"""Failure injection at actual SQLite transaction boundaries; original rows survive."""

import json
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta

import pytest

from core.infrastructure.solve_host import SolveHost
from core.models.duration import DAY_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_artifact import ORIGIN_FIELDS, UNIFIED_PROCESS_VERSION
from core.services.workbench.facts.archived_calendar import archived_calendar_tables, captured_calendar_tables
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.candidate_artifact import (
    ARTIFACT_FIELDS,
    COMPLETION_FIELDS,
    EVALUATION_FIELDS,
    METRICS_FIELDS,
    RESULT_TRACE_FIELDS,
    SCORING_SCOPE_FIELDS,
    SUMMARY_FIELDS,
    admit_artifact,
)
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import decode_capture_row
from core.services.workbench.facts.decision_read_models import decode_model, public_job_status
from core.services.workbench.facts.production_capture import resolve_active_scope
from core.services.workbench.run import result_preparation, terminal
from core.services.workbench.run import worker as worker_module
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.run.worker_recovery import recover_unfinished_runs
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories import workbench_run_repo as run_repo_module
from data.repositories import workbench_run_result_repo as result_repo_module
from data.repositories.workbench_preflight_facts_repo import SCOPED_TABLE_PREDICATES
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.solve_host_support import solve_host as _solve_host  # noqa: F401
from tests.workbench.execution_ledger_support import all_rows, publish_official_plan
from tests.workbench.ledger_plan_binds_support import ledger_plan_binds
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401
from tests.workbench.run_jobs_support import service
from tests.workbench.terminal_tx_observer import (
    StepClock,
    assert_terminal_writes_hold_no_json,
    observe_transactions,
    terminal_stamps,
)
from web.public_token_registry import drop_public_token
from web.routes.workbench.preflight import INPUT_SCOPE


def test_worker_reuses_the_admission_dispositions_without_reclassifying(job_case, monkeypatch, solve_host):
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run import input as run_input

    case = job_case
    accepted = case.accept(key="worker-reuses-admitted-dispositions")
    admitted = CandidateStore(case.conn).dispositions(accepted["run_ref"])
    assert admitted

    def reclassify(*_args, **_kwargs):
        raise AssertionError("worker 只读受理时存档的处置，不再重新分类")

    monkeypatch.setattr(run_input, "classify_rows", reclassify)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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


def test_archived_compute_reads_stored_date_text(job_case, solve_host):
    """归档读源的 DATE 列就是存储原文，worker 从同一受理归档算出候选。"""
    case = job_case
    accepted = case.accept(key="archived-thread-vs-process-01")
    repo = WorkbenchRunRepository(case.conn)
    row = repo.get(accepted["run_ref"])
    assert row is not None

    archived = ArchivedFactsCapture(json.loads(row["conditions_archive_json"]))
    assert archived.table("Batches")[0]["due_date"] == "2026-09-25"

    capture = decode_capture_row(accepted["run_ref"], row)
    facts = admit_generation_facts(capture)
    solved = worker_module.compute_archived_run(row, capture, facts, solve_host=solve_host)
    assert isinstance(solved, worker_module.ArchivedRunComputation)
    fields = run_repo_module.DECISION_BASELINE_FIELDS
    admission = decode_model(repo.decision_read_model(accepted["run_ref"], fields), fields)
    prepared = result_preparation.prepare_run_result(
        solved.computation, run=row, capture=capture, admission=admission, facts=facts, disposition=solved.disposition
    )
    assert len(prepared.candidates) >= 1
    assert prepared.result_body.state == "complete"


_SELECTION_KEYS = {"primary_objective", "target_objectives", "selected_candidate_ref", "objective_winners",
                   "objective_winner_reasons", "objective_field_order", "selected_score", "reason_code",
                   "scoring_scope", "evidence_state", "strategy_cards"}
_PROCESS_KEYS = {"version", "primary_objective", "target_objectives", "search_depth_tier", "elapsed_ms", "stop_reason",
                 "budget_decodes", "consumed_decodes", "reused_decodes", "first_complete_seq", "targets", "scopes"}
_PROCESS_TARGET_KEYS = {"objective_status", "allotted_decodes", "consumed_decodes", "first_improvement_seq",
                        "last_improvement_seq", "winner_reason_code", "event_total_count", "field_order", "stages",
                        "points"}


def test_real_solve_persists_candidates_receipt_read_models_and_impacts(job_case):
    """真实排产端到端：受理后 worker 经真实求解宿主一帧求解，候选工件、回执、读模型表头与过程、影响账单逐层按保存键表落库。
    手选新批次 B2，已发布的 B1 作为正式计划在用底盘自动带入，所以走三张策略卡。"""
    case = job_case
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.commit()
    accepted = case.accept(key="real-solve-end-to-end-01", settings=case.settings("B2"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert out["state"] in ("complete", "partial"), out
    run_ref = accepted["run_ref"]

    artifacts = {ref: json.loads(text) for ref, text in case.conn.execute(
        "SELECT candidate_ref, artifact_json FROM WorkbenchRunCandidates WHERE run_ref=?", (run_ref,))}
    assert artifacts
    for artifact in artifacts.values():
        assert admit_artifact(artifact) is artifact
        assert set(artifact) == set(ARTIFACT_FIELDS)
        assert set(artifact["summary"]) == set(SUMMARY_FIELDS)
        assert set(artifact["metrics"]) == {*METRICS_FIELDS, "completion"}
        assert set(artifact["metrics"]["completion"]) == set(COMPLETION_FIELDS)
        assert artifact["results"] and all(set(row) == set(RESULT_TRACE_FIELDS) for row in artifact["results"])
        assert set(artifact["evaluations"]) == set(artifact["target_objectives"])
        for evaluation in artifact["evaluations"].values():
            assert set(evaluation) == set(EVALUATION_FIELDS)
            assert set(evaluation["scoring_scope"]) == set(SCORING_SCOPE_FIELDS)
            assert len(evaluation["score"]) == len(evaluation["field_order"])
        assert set(artifact["origin"]) == set(ORIGIN_FIELDS)
        assert type(artifact["first_found_seq"]) is int and artifact["first_found_seq"] > 0

    receipt = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0])
    assert set(receipt) == {"result_persisted", "state", "error", "candidates", "selection", "operation_effort"}
    assert {row["candidate_ref"] for row in receipt["candidates"]} == set(artifacts)
    selection = receipt["selection"]
    assert set(selection) == _SELECTION_KEYS
    assert selection["selected_candidate_ref"] in artifacts
    cards = selection["strategy_cards"]
    assert set(cards) == {"insert_only", "rush_minimal_shift", "global_reoptimize", "default_comparison",
                          "primary_winner_relation"}
    assert set(cards["insert_only"]) == {"available", "reason", "conflicts"}
    assert set(cards["rush_minimal_shift"]) == {"available", "cut_status", "unmet_rush_batch_ids",
                                                "unknown_rush_batch_ids", "machine_change_count", "reused_from_role",
                                                "failure_reason"}
    assert set(cards["global_reoptimize"]) == {"reused_from_role", "reused_label"}
    assert set(cards["default_comparison"]) == {"comparison_mode", "reference_candidate_ref"}

    header_json, process_json = case.conn.execute(
        "SELECT header_json, process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()
    header, process = json.loads(header_json), json.loads(process_json)
    assert header["selection"] == selection and header["state"] == out["state"]
    assert set(process) == _PROCESS_KEYS
    assert process["version"] == UNIFIED_PROCESS_VERSION == "unified-optimization-process-v2"
    assert process["target_objectives"] == selection["target_objectives"]
    assert set(process["targets"]) == set(process["target_objectives"])
    # 快速运行的副方向可以没有阶段，所以阶段按全部方向合起来要求非空；每个方向都有自己的点。
    stages = []
    for target in process["targets"].values():
        assert set(target) == _PROCESS_TARGET_KEYS
        assert target["points"]
        for point in target["points"]:
            assert set(point) == {"seq", "phase", "search_objective", "scope_ref", "flags", "score"}
            assert point["scope_ref"] in process["scopes"]
        stages.extend(target["stages"])
    assert stages
    assert all(set(stage) == {"phase", "first_seq", "last_seq", "decodes", "improvements"} for stage in stages)
    for scope in process["scopes"].values():
        assert set(scope) == {"objective_scope", "components_known", "is_complete", "scheduled_operation_refs",
                              "complete_batch_refs"}

    impact_targets = {ref for (ref,) in case.conn.execute(
        "SELECT DISTINCT target_ref FROM WorkbenchPlanImpacts WHERE target_kind='run_candidate'")}
    assert impact_targets == set(artifacts)


def test_admission_prepares_outside_the_lock_and_replays_the_committed_receipt(job_case, monkeypatch):
    from core.services.material.stage_availability import MaterialReadiness
    from core.services.scheduler.execution import execution_ledger_adapter
    from core.services.workbench.run import jobs, preflight_facts
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    case = job_case
    # 有一版正式计划：受理照常读它的版本归档（批次头、待料工序与撤出登记），这些版本表同样只读活跃闭包。
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.conn.commit()
    ref, token = case.intent()
    input_checks = []
    input_admitted = WorkbenchRunRepository.input_admitted

    def checked_input(repo, input_ref):
        input_checks.append(input_ref)
        return input_admitted(repo, input_ref)

    monkeypatch.setattr(WorkbenchRunRepository, "input_admitted", checked_input)
    table_reads, preparations, statements = Counter(), Counter(), []
    material_indexes = []
    initialize_materials = MaterialReadiness.__init__

    def materials_once(readiness, **tables):
        material_indexes.append(readiness)
        initialize_materials(readiness, **tables)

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
    with ledger_plan_binds(monkeypatch) as recorded:
        accepted = service(case.conn).accept(ref, token, "run-request-00000001")
    case.conn.set_trace_callback(None)
    assert accepted["replayed"] is False and input_checks == [ref]
    assert table_reads and set(table_reads.values()) == {1}
    # 受理的检查与准备都在写锁外做完：锁里查询只有命令框架的回执查询，写入只有 3 条业务写入和 1 条回执写入。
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
    assert [sql.split()[2].split("(")[0] for sql in locked if sql.startswith("INSERT")] == [
        "WorkbenchRunJobs", "WorkbenchRunDecisionReadModels", "WorkbenchHistoryEntries", "WorkbenchCommandReceipts"]
    # 随历史增长的表只读活跃闭包，每张都走主键或索引查找（只扫传参的 json_each 虚表）。
    captured = {sql.split(' FROM "', 1)[1].split('"', 1)[0]: sql for sql in statements if sql.startswith("SELECT +")}
    for name in SCOPED_TABLE_PREDICATES:
        plan = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + captured[name])]
        assert all(not detail.startswith("SCAN") or "VIRTUAL TABLE" in detail for detail in plan), (name, plan)
    # 受理的在线读快照按它读到的最新正式头给台账注入一次当前正式计划（``LivePreflightFacts.bind_scope``），台账不再另查。
    official = case.conn.execute('SELECT plan_ref, version FROM "ScheduleHistory"').fetchone()
    assert recorded.live_snapshots() == [[tuple(official)]]
    assert preparations == {"GenerationFacts": 1, "build_schedule_config_snapshot": 1}
    assert len(material_indexes) == 1
    assert not any(sql.upper().startswith("SELECT") and "FROM WORKBENCHRUNJOBS" in sql.upper()
                   and any(field in sql.upper() for field in ("REVISIONS_JSON", "CONDITIONS_ARCHIVE_JSON", "EXECUTION_JSON", "BASELINE_JSON"))
                   for sql in statements)
    assert set(accepted) == {"ok", "result", "run_ref", "receipt_ref", "replayed"}
    actual = service(case.conn).get(accepted["run_ref"])
    assert actual["scope_summary"]["run_options"]["search_depth_tier"] == "deep"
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
    # 检查票之后失活：同键同意图仍按永久回执原样重放。
    drop_public_token(INPUT_SCOPE, ref)
    assert service(case.conn).accept(ref, token, "run-request-00000001") == replayed
    assert all_rows(case.conn) == after
    assert not case.conn.in_transaction
    for invalid_tier in (True, "quick"):
        with pytest.raises(WorkbenchCommandRejected) as tier_rejected:
            case.preflight(dict(case.settings(), search_depth_tier=invalid_tier))
        assert tier_rejected.value.code == "invalid_input" and tier_rejected.value.status == 422
    case.config(graph_analysis_mode="off")
    budget_ref, budget_token = case.intent(dict(case.settings(), search_depth_tier="fast"))
    assert budget_ref != ref
    prepare_admission = jobs.WorkbenchRunService._prepare_admission
    def actual_budget(svc, admission, *args):
        prepared = admission.preflight
        assert prepared.config_snapshot.search_depth_tier == "deep"
        assert admission.business_input.config.search_depth_tier == prepared.run_options["search_depth_tier"] == "fast"
        assert admission.business_input.config.graph_analysis_mode == prepared.run_options["graph_analysis_mode"] == "off"
        return prepare_admission(svc, admission, *args)
    monkeypatch.setattr(jobs.WorkbenchRunService, "_prepare_admission", actual_budget)
    budget_run = service(case.conn).accept(budget_ref, budget_token, "run-request-00000003")
    assert service(case.conn).get(budget_run["run_ref"])["scope_summary"]["run_options"]["search_depth_tier"] == "fast"
    assert case.conn.execute("SELECT config_value FROM ScheduleConfig WHERE config_key='search_depth_tier'").fetchone()[0] == "deep"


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
            rows = repo.capture_table("WorkbenchEntityRefs")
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


def test_completion_writes_pre_encoded_results_and_repeat_returns_the_status_dto(job_case, monkeypatch, solve_host):
    case = job_case
    accepted = case.accept()
    captured_scope = service(case.conn).get(accepted["run_ref"])["scope_summary"]
    # 受理摘要：所选批次的全部工序与受理时的主目标（内部码只在 run_options 里，界面读它的中文名）。
    assert captured_scope["operation_count"] == 1
    assert (captured_scope["run_options"]["primary_objective"], captured_scope["objective_label"]) == ("min_overdue", "最少超期")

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

    terminals, finished_entries = [], []
    original_terminal, original_finished = worker_module.prepare_run_terminal, terminal.record_run_finished

    def prepare_terminal(*args):
        prepared = original_terminal(*args)
        terminals.append((args, prepared))
        return prepared

    def record_finished(conn, entry, receipt_ref):
        finished_entries.append(entry)
        return original_finished(conn, entry, receipt_ref)

    monkeypatch.setattr(run_repo_module, "canonical_json", encode_once)
    monkeypatch.setattr(result_repo_module, "canonical_json", encode_once)
    monkeypatch.setattr(result_preparation, "_prepare_result_artifacts", capture_artifacts)
    monkeypatch.setattr(result_preparation, "build_decision_read_models", capture_models)
    monkeypatch.setattr(worker_module, "prepare_run_result", prepare_once)
    monkeypatch.setattr(WorkbenchRunWorker, "_persist", persist_encoded)
    monkeypatch.setattr(worker_module, "prepare_run_terminal", prepare_terminal)
    monkeypatch.setattr(terminal, "record_run_finished", record_finished)
    completed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(next_run["run_ref"], admit_claim=nullcontext(True))
    assert len(packets) == len(artifacts) == len(models) == 1
    packet = packets[0]
    (terminal_args, prepared_terminal), = terminals
    assert set(prepared_terminal.result) == {"state", "result_json", "error_json"}
    assert packet.result_body is artifacts[0][1]
    # The receipt and history entry are encoded from the prepared body and digests outside the completion transaction;
    # the transaction writes that entry as it is, and neither archive nor receipt is decoded back.
    assert terminal_args[1] is packet.result_body and terminal_args[2] is packet.entry_digests
    assert len(finished_entries) == 1 and finished_entries[0] is prepared_terminal.entry
    assert json.loads(prepared_terminal.result["result_json"]) == packet.result_body.document()
    storage_json = [prepared_terminal.result["result_json"], prepared_terminal.result["error_json"]]
    assert packet.candidates and len(packet.candidates) == len(artifacts[0][0])
    assert [c["candidate_ref"] for c in packet.candidates] == [c["candidate_ref"] for c in artifacts[0][0]]
    for encoded, raw in zip(packet.candidates, artifacts[0][0]):
        assert set(encoded) == {"candidate_ref", "key", "sequence", "strategy_role", "task_count", "artifact_json", "tasks"}
        assert json.loads(encoded["artifact_json"]) == raw["artifact"]
        assert json.loads(encoded["artifact_json"])["target_objectives"] == artifacts[0][1].selection["target_objectives"]
        storage_json.append(encoded["artifact_json"])
        assert encoded["tasks"] and len(encoded["tasks"]) == len(raw["tasks"])
        assert [t["op_id"] for t in encoded["tasks"]] == [t["op_id"] for t in raw["tasks"]]
        for task, raw_task in zip(encoded["tasks"], raw["tasks"]):
            assert set(task) == {
                "row_ref", "operation_ref", "ordinal", "op_id", "source", "machine_id", "operator_id",
                "start_us", "end_us", "retention_reason",
            }
            for field in ("op_id", "source", "machine_id", "operator_id", "retention_reason"):
                assert task[field] == raw_task[field]
            start, end = raw_task["start_time"], raw_task["end_time"]
            assert (task["start_us"], task["end_us"]) == (datetime_to_us(start), datetime_to_us(end))
    assert len(packet.read_models["candidate_models"]) == len(models[0]["candidate_models"]) > 0
    assert [c["candidate_ref"] for c in packet.read_models["candidate_models"]] == [
        c["candidate_ref"] for c in models[0]["candidate_models"]
    ]
    for encoded, raw in [(packet.read_models["run_model"], models[0]["run_model"])] + list(zip(
            packet.read_models["candidate_models"], models[0]["candidate_models"])):
        for key, value in encoded.items():
            if key.endswith("_json"):
                assert value is None and raw[key[:-5]] is None or json.loads(value) == raw[key[:-5]]
                if value is not None:
                    storage_json.append(value)
        assert not any(key in encoded for key in ("header", "context", "memberships", "calendar", "official", "process",
                                                   "summary", "preparation", "completion", "arrangements"))
    assert len(packet.read_models["side_batches"]) == len(models[0]["side_batches"]) > 0
    assert [(r["side_key"], r["batch_ref"]) for r in packet.read_models["side_batches"]] == [
        (r["side_key"], r["batch_ref"]) for r in models[0]["side_batches"]
    ]
    for row, raw_row in zip(packet.read_models["side_batches"], models[0]["side_batches"]):
        for field in ("side_key", "batch_ref", "batch_label", "status", "deferred_count", "unplanned_count"):
            assert row[field] == raw_row[field]
        assert json.loads(row["detail_json"]) == raw_row["detail"]
        storage_json.append(row["detail_json"])
    assert len(packet.read_models["operation_catalog"]) == len(models[0]["operation_catalog"]) > 0
    assert [r["operation_ref"] for r in packet.read_models["operation_catalog"]] == [
        r["operation_ref"] for r in models[0]["operation_catalog"]
    ]
    for row, raw_row in zip(packet.read_models["operation_catalog"], models[0]["operation_catalog"]):
        for field in ("operation_ref", "batch_ref", "batch_label", "sequence", "saved_machine_ref"):
            assert row[field] == raw_row[field]
        assert json.loads(row["label_json"]) == raw_row["label"]
        storage_json.append(row["label_json"])
    assert len(packet.read_models["side_operations"]) == len(models[0]["side_operations"]) > 0
    assert [(r["side_key"], r["operation_ref"]) for r in packet.read_models["side_operations"]] == [
        (r["side_key"], r["operation_ref"]) for r in models[0]["side_operations"]
    ]
    for row, raw_row in zip(packet.read_models["side_operations"], models[0]["side_operations"]):
        for field in (
            "side_key", "operation_ref", "arranged", "deferred", "allocation_state", "is_remaining",
            "start_us", "end_us", "machine_identity", "operator_identity", "supplier_identity",
            "source", "setup_us", "required_us",
        ):
            assert row[field] == raw_row[field]
        assert json.loads(row["resource_refs_json"]) == raw_row["resource_refs"]
        storage_json.append(row["resource_refs_json"])
        if row["arrangement_json"] is not None:
            assert json.loads(row["arrangement_json"]) == raw_row["arrangement"]
            storage_json.append(row["arrangement_json"])
        else:
            assert raw_row["arrangement"] is None
        assert json.loads(row["preparation_json"]) == raw_row["preparation"]
        storage_json.append(row["preparation_json"])
    assert Counter(encoded for during, encoded in encodings if during == "prepare") == Counter(storage_json)
    assert not any(during == "persist" for during, encoded in encodings)
    receipt_json = case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0]
    assert receipt_json == prepared_terminal.result["result_json"]
    # 优化过程只存一份：决策读模型的 process_json；回执只有身份、选择与工时，不再重复保存过程或旧摘要。
    assert set(json.loads(receipt_json)) == {"result_persisted", "state", "error", "candidates", "selection",
                                             "operation_effort"}
    assert json.loads(packet.read_models["run_model"]["process_json"]) == artifacts[0][2]
    assert completed["state"] == "complete"
    persisted_status = service(case.conn).get(next_run["run_ref"])
    assert persisted_status["state"] == "complete" and len(persisted_status["candidates"]) == 1
    called = []
    monkeypatch.setattr(worker_module, "compute_archived_run", lambda *args, **kwargs: called.append(True))
    repeated = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(
        next_run["run_ref"], admit_claim=nullcontext(True))
    assert repeated == {"run_ref": next_run["run_ref"], "state": "complete"} and called == []
    assert status_reads and ownership_reads
    assert all(table != "WorkbenchRunCandidateTasks" for table, column in status_reads + ownership_reads)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0] == 1
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels WHERE run_ref=?", (next_run["run_ref"],)).fetchone()[0] == 1


def test_claim_barrier_reads_the_run_head_but_no_admitted_archive(job_case, solve_host):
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

    outcome = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(run_ref, admit_claim=observed_barrier())
    assert outcome["state"] == "complete"
    job_columns = {column for table, column in inside if table == "WorkbenchRunJobs"}
    assert {"request_key", "input_ref", "state"} <= job_columns
    assert not job_columns & {"normalized_input_json", "revisions_json", "conditions_archive_json", "execution_json", "dispositions_json"}


def test_recovery_interrupts_every_unfinished_run_and_points_its_history_entry_at_the_receipt(job_case):
    """重启恢复把每个未完成的排产写成中断终态，历史条目随之改为中断并指向它的回执。"""
    case = job_case
    runs = sorted(case.accept(key=key)["run_ref"] for key in ("recovery-history-run-01", "recovery-history-run-02"))
    assert recover_unfinished_runs(
        case.conn,
        clock=datetime.now,
    ) == {"recovered": runs, "scheduling_busy": False}
    for ref in runs:
        receipt_ref = case.conn.execute("SELECT receipt_ref FROM WorkbenchRunReceipts WHERE run_ref=?", (ref,)).fetchone()[0]
        assert service(case.conn).get(ref)["state"] == "interrupted"
        assert tuple(case.conn.execute("SELECT state, receipt_ref FROM WorkbenchHistoryEntries WHERE entry_ref=?",
                                       ("run:" + ref,)).fetchone()) == ("interrupted", receipt_ref)


_ARCHIVE_ADMISSION = (decode_capture_row, admit_generation_facts)


def _observed_end(case, run_ref, solve_host):
    """One worker execution under observation, with a clock whose every reading differs."""
    clock = StepClock(datetime(2026, 9, 10, 12, 1))
    worker = WorkbenchRunWorker(case.conn, clock=clock, solve_host=solve_host)
    with observe_transactions(case.conn, counted=_ARCHIVE_ADMISSION) as log:
        try:
            outcome = worker.execute(run_ref, admit_claim=nullcontext(True))
        except RuntimeError as exc:
            outcome = exc
    return outcome, log, clock


def _assert_one_finish_time(case, run_ref, clock):
    """Claim and end are the worker's only two clock readings; the job, receipt and history entry all keep the end's."""
    assert clock.readings == 2
    finished_at = (clock.start + timedelta(milliseconds=2)).isoformat(timespec="microseconds")
    assert terminal_stamps(case.conn, run_ref) == (finished_at,) * 3


def test_success_end_writes_only_columns_encoded_before_its_transaction(job_case, solve_host):
    """成功终态：候选、读模型、影响账单、回执与历史条目都在写事务外编码；终态写事务内标准库 JSON 编解码 0 次，
    任务、回执与历史条目三处终态时刻逐字相等，受理归档只准入一次。"""
    case = job_case
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.commit()
    run_ref = case.accept(key="zero-json-success-01", settings=case.settings("B2"))["run_ref"]
    outcome, log, clock = _observed_end(case, run_ref, solve_host)
    assert outcome["state"] in ("complete", "partial"), outcome
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert end.runs("INSERT INTO WorkbenchRunCandidates") and end.runs("INSERT INTO WorkbenchPlanImpacts")
    assert end.runs("UPDATE WorkbenchRunDecisionReadModels")
    assert (log.calls("decode_capture_row"), log.calls("admit_generation_facts")) == (1, 1)
    _assert_one_finish_time(case, run_ref, clock)


def test_business_rejection_end_writes_only_columns_encoded_before_its_transaction(job_case, solve_host):
    """确定性业务拒绝（1 个 8 小时工作日排 3 件各 8 小时）：失败表头、回执与历史条目在写事务外编码，写事务内零 JSON。"""
    case = job_case
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=28800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref = case.accept(
        key="zero-json-rejection-01", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-09")
    )["run_ref"]
    outcome, log, clock = _observed_end(case, run_ref, solve_host)
    assert (outcome["state"], outcome["error"]["code"]) == ("failed", "schedule_window_exceeded"), outcome
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert end.runs("UPDATE WorkbenchRunDecisionReadModels SET header_json=")
    assert (log.calls("decode_capture_row"), log.calls("admit_generation_facts")) == (1, 1)
    _assert_one_finish_time(case, run_ref, clock)


def test_interrupted_end_reuses_the_one_archive_admission(job_case):
    """求解宿主已关闭（``KernelClosedError``）：中断终态复用计算前那一次归档准入，写事务内零 JSON。"""
    case = job_case
    run_ref = case.accept(key="zero-json-interrupted-01")["run_ref"]
    closed = SolveHost()
    closed.close()
    outcome, log, clock = _observed_end(case, run_ref, closed)
    assert (outcome["state"], outcome["error"]["code"]) == ("interrupted", "run_interrupted"), outcome
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert end.runs("UPDATE WorkbenchRunDecisionReadModels SET header_json=")
    assert (log.calls("decode_capture_row"), log.calls("admit_generation_facts")) == (1, 1)
    _assert_one_finish_time(case, run_ref, clock)


@pytest.mark.parametrize("stage", ("compute_candidate_run", "prepare_run_result"))
def test_uncaught_failure_end_reuses_the_one_archive_admission(job_case, monkeypatch, solve_host, stage):
    """求解中途或求解成功后组装结果时未捕获异常：失败终态先落盘再原样上抛，复用同一次归档准入，写事务内零 JSON。"""
    case = job_case
    run_ref = case.accept(key="zero-json-uncaught-01")["run_ref"]

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom during compute")

    monkeypatch.setattr(worker_module, stage, explode)
    outcome, log, clock = _observed_end(case, run_ref, solve_host)
    assert isinstance(outcome, RuntimeError) and str(outcome) == "boom during compute"
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert end.runs("UPDATE WorkbenchRunDecisionReadModels SET header_json=")
    assert (log.calls("decode_capture_row"), log.calls("admit_generation_facts")) == (1, 1)
    assert service(case.conn).get(run_ref)["error"]["code"] == "candidate_computation_failed"
    _assert_one_finish_time(case, run_ref, clock)


def test_batch_recovery_takes_one_finish_time_and_writes_only_encoded_columns(job_case):
    """重启批量恢复：读快照关闭后整批只取一次时刻、逐条准入归档并在写事务外编码，一个写事务落完全部中断终态且事务内
    零 JSON；没有未完成任务时不取时刻、不开写事务。"""
    case = job_case
    queued = case.accept(key="zero-json-recovery-01")["run_ref"]
    running = case.accept(key="zero-json-recovery-02")["run_ref"]
    WorkbenchRunRepository(case.conn).claim(running, "lost-executor", "2026-09-10T12:00:30.000000")
    case.conn.commit()
    clock = StepClock(datetime(2026, 9, 10, 12, 1))
    with observe_transactions(case.conn, counted=_ARCHIVE_ADMISSION) as log:
        outcome = recover_unfinished_runs(case.conn, clock=clock)
    runs = sorted((queued, running))
    assert outcome == {"recovered": runs, "scheduling_busy": False}
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert len(log.write_transactions()) == 1
    assert sum(sql.lstrip().startswith("INSERT INTO WorkbenchRunReceipts") for sql in end.statements) == len(runs)
    assert (log.calls("decode_capture_row"), log.calls("admit_generation_facts")) == (len(runs), len(runs))
    assert clock.readings == 1
    finished_at = (clock.start + timedelta(milliseconds=1)).isoformat(timespec="microseconds")
    for ref in runs:
        assert service(case.conn).get(ref)["state"] == "interrupted"
        assert terminal_stamps(case.conn, ref) == (finished_at,) * 3

    idle = StepClock(datetime(2026, 9, 10, 12, 2))
    with observe_transactions(case.conn) as log:
        assert recover_unfinished_runs(case.conn, clock=idle) == {"recovered": [], "scheduling_busy": False}
    assert idle.readings == 0 and log.write_transactions() == []


def test_worker_computes_and_persists_without_live_production_capture(job_case, monkeypatch, solve_host):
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
    completed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert completed["state"] == "complete"
    assert captures == [] and not tables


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
    from web.routes.workbench.preflight import (
        admit_preflight_input_token,
        evaluate_preflight_input,
        load_preflight_input,
    )
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = job_case
    ref_ok = case.preflight()
    observed = []

    def tracking_resolver(loaded, admitted_input, *, material_day, evaluated_at):
        prepared = evaluate_preflight_input(loaded, admitted_input, material_day=material_day, evaluated_at=evaluated_at)
        observed.append(prepared)
        return prepared

    run_svc = WorkbenchRunService(
        case.conn,
        integration_enabled=True,
        input_loader=load_preflight_input,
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
    case.config(search_depth_tier="quick")
    with pytest.raises(WorkbenchCommandRejected) as stale_after_config:
        run_svc.accept(ref_ok, real_token, "run-request-admission-stale-config-01")
    assert stale_after_config.value.code == "snapshot_stale"

    # 非法配置下重新预检：不签发写票，且 admission.issues 不原地污染 preflight.blockers。
    ref_bad = case.preflight()
    preview = run_svc.preview(admit_preflight_input_token(ref_bad), now=RUN_NOW)
    assert not observed[-1].blockers
    assert preview["write_context"]["capabilities"]["scheduling.run"] is False
    assert preview["write_context"]["write_token"] is None
    assert preview["write_context"]["blocked_reasons"]

    # 第 0 步纯内存验票：错票/过期票在读库与预检前直接拒绝 stale_write。
    calls_before_bad_token = len(observed)
    with pytest.raises(WorkbenchCommandRejected) as bad_token:
        run_svc.accept(ref_bad, "unused-write-token", "run-request-admission-bad-token-01")
    assert bad_token.value.code == "stale_write"
    assert len(observed) == calls_before_bad_token


def test_decision_read_model_row_is_admitted_once_and_finished_once(job_case, solve_host):
    """受理一次写下决策读模型行（无表头）与任务行处置列；终态只补写一次表头与结论列，受理范围、处置和日历归档不再改写。"""
    case = job_case
    run_ref = case.accept(key="decision-row-lifecycle-01")["run_ref"]
    sql = "SELECT * FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"
    admitted = dict(case.conn.execute(sql, (run_ref,)).fetchone())
    assert admitted["header_json"] is None and admitted["process_json"] is None
    assert "dispositions_json" not in admitted
    assert all(admitted[name + "_json"] is not None for name in ("scope", "context", "memberships", "calendar",
                                                                  "official", "official_arrangements", "official_occupancy"))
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
    # 完结从已解码的运行归档取日历表（``captured_calendar_tables``），与从受理保存的日历部分读回的是同一份。
    assert captured_calendar_tables(ArchivedFactsCapture(archive)) == archived_calendar_tables(calendar)
    with pytest.raises(sqlite3.IntegrityError, match="run admission is immutable"):
        case.conn.execute("UPDATE WorkbenchRunJobs SET dispositions_json='[]' WHERE run_ref=?", (run_ref,))
    case.conn.rollback()
    for statement in ("UPDATE WorkbenchRunDecisionReadModels SET process_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', scope_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', calendar_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', official_arrangements_json='{}' WHERE run_ref=?",
                      "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}', official_occupancy_json='{}' WHERE run_ref=?",
                      "DELETE FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"):
        with pytest.raises(sqlite3.IntegrityError, match="run read model is permanent"):
            case.conn.execute(statement, (run_ref,))
    case.conn.rollback()

    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=solve_host).execute(run_ref, admit_claim=nullcontext(True))
    assert result["state"] == "complete"
    finished = dict(case.conn.execute(sql, (run_ref,)).fetchone())
    assert json.loads(finished["header_json"])["state"] == "complete" and finished["process_json"] is not None
    admitted_columns = ("scope_json", "calendar_json", "official_arrangements_json", "official_occupancy_json")
    assert {name: finished[name] for name in admitted_columns} == {name: admitted[name] for name in admitted_columns}
    assert "default_resource_cohorts" in json.loads(finished["official_json"])
    assert "arrangements" not in json.loads(finished["official_json"])
    for statement in ("UPDATE WorkbenchRunDecisionReadModels SET header_json='{}' WHERE run_ref=?",
                      "DELETE FROM WorkbenchRunDecisionReadModels WHERE run_ref=?"):
        with pytest.raises(sqlite3.IntegrityError, match="run read model is permanent"):
            case.conn.execute(statement, (run_ref,))
    case.conn.rollback()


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
        archive = capture.scoped_archive(capture.prepare_scoped_archive([batch_ref], baseline_version=None, busy_operations={}))
        validate_production_archive(archive)
        batches = capture.table("Batches")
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

    from core.services.workbench.run import jobs
    from tests.workbench.run_jobs_support import connection

    case = job_case
    ref, token = case.intent()
    key = "concurrent-expired-input-ref-001"
    prefetched = threading.Event()
    retry_done = threading.Event()
    prepare_admission = jobs.prepare_candidate_admission

    def pause_in_phase_two(*, prepared):
        if prepared.preflight_facts.conn is case.conn:
            prefetched.set()
            assert retry_done.wait(timeout=10), "retry request did not finish"
        return prepare_admission(prepared=prepared)

    monkeypatch.setattr(jobs, "prepare_candidate_admission", pause_in_phase_two)

    first_outcome = {}

    def run_first():
        with case.app.app_context():
            try:
                first_outcome["result"] = service(case.conn).accept(ref, token, key)
            except WorkbenchCommandRejected as exc:
                first_outcome["error"] = exc

    worker_thread = threading.Thread(target=run_first)
    worker_thread.start()
    assert prefetched.wait(timeout=10), "first request did not reach its preparation"
    # 首请求停在不开事务的第二阶段，此时原检查票到期（写票仍在）；同键重试在第二条真实连接只查两次回执即 409 snapshot_stale。
    drop_public_token(INPUT_SCOPE, ref)
    retry_reads = []
    with closing(connection(case.path)) as retry_conn, pytest.raises(WorkbenchCommandRejected) as retry_err:
        retry_conn.set_trace_callback(retry_reads.append)
        service(retry_conn).accept(ref, token, key)
    assert (retry_err.value.code, retry_err.value.status) == ("snapshot_stale", 409)
    assert [sql.split(" FROM ")[1].split()[0] for sql in retry_reads if sql.startswith("SELECT")] == ["WorkbenchCommandReceipts"] * 2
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
    from types import SimpleNamespace

    from flask import Blueprint, g

    from core.services.workbench.run import jobs
    from tests.workbench.run_jobs_support import connection
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = job_case
    ref, token = case.intent()
    prefetched = threading.Event()
    used_done = threading.Event()
    prepare_admission = jobs.prepare_candidate_admission

    def pause_in_phase_two(*, prepared):
        if prepared.preflight_facts.conn is case.conn:
            prefetched.set()
            assert used_done.wait(timeout=10), "concurrent accept did not finish"
        return prepare_admission(prepared=prepared)

    monkeypatch.setattr(jobs, "prepare_candidate_admission", pause_in_phase_two)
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

    # HTTP 确定拒绝不得调用 dispatcher.wake()：活检查票配坏写票返 409 stale_write。
    wakes = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: wakes.append(True))
    bp = Blueprint("workbench_run_wake_test", __name__)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = case.conn

    fresh_ref, fresh_token = case.intent()
    resp = case.app.test_client().post(
        "/api/workbench/v1/scheduling/runs",
        json={"input_ref": fresh_ref, "write_token": "bad-token", "request_key": "reject-no-wake-001"},
    )
    assert resp.status_code == 409 and resp.get_json()["error"]["code"] == "stale_write"
    assert wakes == []

    # BM-5：运行器未开通时，坏票仍须在 Step-0 先返 409 stale_write，合法票才返 503 run_worker_not_connected。
    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad_disabled:
        disabled_svc.accept(fresh_ref, "bad-token", "bm5-disabled-bad-token-01")
    assert (bad_disabled.value.code, bad_disabled.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as valid_disabled:
        disabled_svc.accept(fresh_ref, fresh_token, "bm5-disabled-valid-token-01")
    assert (valid_disabled.value.code, valid_disabled.value.status) == ("run_worker_not_connected", 503)


def test_run_preview_admits_input_ref_before_sql_once_and_accept_uses_confirm_live(job_case, monkeypatch):
    """F1：preview 进 SQL 前完成 input_ref 类型与令牌一次性准入（[]/{} 返 400 非 500、过期票不进库）；accept 锁内仅 confirm_live；
    A9：受理后正式计划换版，原活票预览在现场重查前按永久消费拒绝。"""
    from types import SimpleNamespace

    from flask import Blueprint, g

    from core.services.workbench.run import jobs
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
    resolve_calls, orig_resolve = [], preflight_routes.resolve_public_token_with_expiry
    with monkeypatch.context() as patch:
        patch.setattr(preflight_routes, "resolve_public_token_with_expiry",
                      lambda *args, **kwargs: resolve_calls.append(args) or orig_resolve(*args, **kwargs))
        preview_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": valid_ref})
    assert preview_resp.status_code == 200, preview_resp.get_data(as_text=True)
    assert len(resolve_calls) == 1
    write_token = preview_resp.get_json()["data"]["write_context"]["write_token"]

    # 3. accept 锁内直接调 confirm_live，不重复走 confirm_snapshot。
    live_calls, orig_confirm_live = [], write_context.AdmittedWriteContext.confirm_live
    with monkeypatch.context() as patch:
        patch.setattr(write_context.AdmittedWriteContext, "confirm_live",
                      lambda ticket: live_calls.append(ticket.token) or orig_confirm_live(ticket))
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

    # 4. 受理后正式计划换了版本：原活票预览先按永久消费拒绝，409 input_already_used，零次现场重查。
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"}])
    case.conn.commit()
    with monkeypatch.context() as patch:
        patch.setattr(jobs.WorkbenchRunService, "_resolve", lambda *_args: pytest.fail("已用检查票不应再做现场重查"))
        used_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": valid_ref})
    assert (used_resp.status_code, used_resp.get_json()["error"]["code"]) == (409, "input_already_used")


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

    connect_calls, orig_get_connection = [], factory.get_connection
    monkeypatch.setattr(factory, "get_connection",
                        lambda *args, **kwargs: connect_calls.append(args) or orig_get_connection(*args, **kwargs))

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


def _remark(round_number):
    """第二条连接上的一次真实写事务：只改批次备注（非排产工作字段），库的写入标记随之前进。"""

    def write(other, _case, _ref, _token):
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"第 {round_number} 轮并发改备注",))
        other.execute("COMMIT")

    return write


def _accept_on_other(key):
    """第二条连接在受理停住时用同一检查票与写票完成自己的受理并提交。"""

    def accept(other, _case, ref, token):
        accepted = service(other).accept(ref, token, key)
        assert accepted["replayed"] is False
        return accepted

    return accept


@pytest.mark.parametrize("rounds,expected", [
    pytest.param([_remark(1), None], "accepted", id="one-drift-recomputes-once"),
    pytest.param([_remark(1), _remark(2)], "snapshot_stale", id="two-drifts-stale"),
    pytest.param([_remark(1), _accept_on_other("lock-free-accept-0001")], "replayed", id="same-key-committed"),
    pytest.param([_remark(1), _accept_on_other("lock-free-other-key-01")], "input_already_used", id="other-key-used-input"),
])
def test_accept_prepares_holding_no_sqlite_lock_and_settles_concurrent_writes(job_case, monkeypatch, rounds, expected):
    """回滚日志（DELETE）模式下受理停在第二阶段（业务准备，不开事务）时不持任何 SQLite 锁：第二条连接 200ms 忙等的
    BEGIN IMMEDIATE→写→COMMIT 立即成功。从停住到这一轮第二阶段算完（业务准备、归档切片补读与各列编码），受理连接只在
    同戳补读（``read_at_stamp``）的短读事务里发 SQL。放行后库已变就重读重算一轮；两轮都变按 409 snapshot_stale 拒绝且
    零写入；第二轮期间同键请求已提交则原样重放，别的请求用掉了同一检查票则 409 input_already_used。"""
    import threading

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.commands import WorkbenchCommandService
    from core.services.workbench.run import jobs, preflight_facts
    from tests.workbench.run_jobs_support import connection

    case = job_case
    key = "lock-free-accept-0001"
    ref, token = case.intent()
    pauses = [(threading.Event(), threading.Event()) for _ in rounds]
    seen, at_stamp = [], []
    prepare_admission = jobs.prepare_candidate_admission
    read_at_stamp = preflight_facts.read_at_stamp
    execute_prefetched = WorkbenchCommandService.execute_prefetched

    def marked_read_at_stamp(conn, stamp, reader):
        at_stamp.append(conn)
        try:
            return read_at_stamp(conn, stamp, reader)
        finally:
            at_stamp.pop()

    def pause_in_phase_two(*, prepared):
        if prepared.preflight_facts.conn is case.conn:
            paused, resume = pauses[len(seen)]
            phase = {"transaction": has_active_transaction_on_current_thread(),
                     "in_transaction": case.conn.in_transaction, "bare": [], "at_stamp": []}
            seen.append(phase)
            case.conn.set_trace_callback(lambda sql: phase["at_stamp" if case.conn in at_stamp else "bare"].append(sql))
            paused.set()
            assert resume.wait(timeout=10), "the concurrent writer did not finish"
        return prepare_admission(prepared=prepared)

    def phase_two_ends_with_prefetch(self, *, prefetch, **command):
        def traced_prefetch(ticket):
            try:
                return prefetch(ticket)
            finally:
                if self.conn is case.conn:
                    case.conn.set_trace_callback(None)

        return execute_prefetched(self, prefetch=traced_prefetch, **command)

    monkeypatch.setattr(preflight_facts, "read_at_stamp", marked_read_at_stamp)
    monkeypatch.setattr(jobs, "prepare_candidate_admission", pause_in_phase_two)
    monkeypatch.setattr(WorkbenchCommandService, "execute_prefetched", phase_two_ends_with_prefetch)
    outcome = {}

    def run_accept():
        with case.app.app_context():
            try:
                outcome["result"] = service(case.conn).accept(ref, token, key)
            except WorkbenchCommandRejected as exc:
                outcome["error"] = exc

    concurrent = []
    with closing(connection(case.path)) as other:
        other.execute("PRAGMA busy_timeout=200")
        assert {conn.execute("PRAGMA journal_mode").fetchone()[0] for conn in (case.conn, other)} == {"delete"}
        worker = threading.Thread(target=run_accept)
        worker.start()
        for (paused, resume), action in zip(pauses, rounds):
            assert paused.wait(timeout=10), "the accept did not reach its preparation"
            if action is not None:
                concurrent.append(action(other, case, ref, token))
            settled = all_rows(other)
            resume.set()
        worker.join(timeout=20)
    assert not worker.is_alive()
    # 每一轮都真的停在了第二阶段：受理线程没有事务；停住之后直到这一轮第二阶段算完，这条连接在同戳补读之外一条 SQL
    # 也没发，而每一轮都确实补读过（归档切片按算出的忙工序在同一标记补读）。
    assert [(phase["transaction"], phase["in_transaction"], phase["bare"]) for phase in seen] == [
        (False, False, [])] * len(rounds)
    assert all(phase["at_stamp"] for phase in seen), seen
    runs = case.conn.execute("SELECT run_ref, request_key FROM WorkbenchRunJobs").fetchall()
    if expected == "accepted":
        assert outcome["result"]["replayed"] is False
        assert [tuple(row) for row in runs] == [(outcome["result"]["run_ref"], key)]
    else:
        if expected == "replayed":
            assert outcome["result"] == {**concurrent[-1], "replayed": True}
        else:
            assert (outcome["error"].code, outcome["error"].status) == (expected, 409)
        # 留下的只有第二条连接受理的那次排产。
        assert [row["request_key"] for row in runs] == {
            "snapshot_stale": [], "replayed": [key], "input_already_used": ["lock-free-other-key-01"]}[expected]
        # 最后一次并发提交之后这次受理什么都没写。
        assert all_rows(case.conn) == settled
    assert not case.conn.in_transaction


def _sql(statement):
    """直接写库改一项批次、工序或资源编辑同样能写入的值。"""

    def change(case):
        case.conn.execute(statement)
        case.conn.commit()

    return change


def _pin_planned_batch(case):
    """经批次钉死服务钉死当前正式计划里的 B1。"""
    from core.services.workbench.batch.pinning import WorkbenchBatchPinService

    pinned = WorkbenchBatchPinService(case.conn).set_pin(
        case.ref("batch", "B1"), {"pinned": True}, request_key="work-scope-pin-b1-0001")
    assert pinned["result"] == "committed", pinned


def _resync_external_cycle(case):
    """工艺把外协组 G 的整段周期从 2 天改成 3 天，再经公开批次工序同步更新 B1：第 2 道按模板替换，新工序冻结新的外协
    上下文。"""
    from tests.workbench.trial_support import revise_template_hours, sync_operations

    revise_template_hours(case.conn, "work-scope-external-cycle-01", {}, groups={"G": 3})
    _, replaced = sync_operations(case, "B1", "work-scope-external-sync-0002")
    assert case.conn.execute("SELECT total_us FROM BatchExternalContexts WHERE operation_id=?",
                             (replaced,)).fetchone()[0] == 3 * DAY_US


_WORK_CHANGES = {
    "due_date": _sql("UPDATE Batches SET due_date='2026-09-30' WHERE batch_id='B1'"),
    "priority": _sql("UPDATE Batches SET priority='urgent' WHERE batch_id='B1'"),
    "unit_hours": _sql("UPDATE BatchOperations SET unit_us=1800000000 WHERE batch_id='B1' AND seq=1"),
    "pinned": _pin_planned_batch,
    "external_resync": _resync_external_cycle,
}
_NON_WORK_CHANGES = {
    "remark": _sql("UPDATE Batches SET remark='只改备注' WHERE batch_id='B1'"),
    "display_name": _sql("UPDATE Machines SET name='改名车床' WHERE machine_id='M1'"),
    "ready_date_unchecked": _sql("UPDATE Batches SET ready_date='2026-09-12' WHERE batch_id='B1'"),
}


def _external_route(case):
    """P1 的工艺：第 1 道车削与 B1 现有第 1 道一致（B1 的第 1 道生于它），第 2 道送供应商 S1 的单道合并外协组 G（整段
    周期 2 天）。经公开批次工序同步，B1 保留第 1 道、按模板新建第 2 道并冻结它的外协上下文。返回两道的工序编号。"""
    from tests.workbench.trial_support import record_template_births, settle_part_template, sync_operations

    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                      "VALUES ('G','P1',2,2,'merged',172800000000,'S1')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
                      "VALUES ('P1',1,'T1','Turning','internal',0,900000000)")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,"
                      "setup_us,unit_us) VALUES ('P1',2,'T1','Turning','external','S1','G',0,0)")
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    first, external = sync_operations(case, "B1", "work-scope-external-sync-0001")
    assert first == case.op_id
    return first, external


@pytest.mark.parametrize("change", [*_WORK_CHANGES, *_NON_WORK_CHANGES])
def test_continued_preflight_rejects_work_changes_and_admits_non_work_edits(job_case, change):
    """检查票续用时现场已变（指纹变了）：排产工作范围变了（交期、优先级、工时、钉死、按新工艺同步来的外协冻结上下文）
    预览与受理都按检查已变 409 拒绝且零写入；只改备注、展示名，或关闭齐套检查时改齐套日，预览照常签票、受理照常开始。"""
    from core.services.workbench.run.preflight import PREFLIGHT_CHANGED, PreflightService
    from tests.workbench.run_jobs_support import RUN_NOW
    from web.routes.workbench.preflight import admit_preflight_input_token

    case = job_case
    first, external = _external_route(case)
    if change == "pinned":
        # 钉死只对当前正式计划里的批次开放：检查票签发前先把 B1 的两道发布成第 1 版正式计划。
        publish_official_plan(case.conn, 1, [
            {"op_id": first, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
            {"op_id": external, "machine_id": None, "operator_id": None,
             "start_time": "2026-09-09T08:45:00", "end_time": "2026-09-11T08:45:00"},
        ])
        case.conn.commit()
    settings = case.settings(ready_check=change != "ready_date_unchecked")
    ref, token = case.intent(settings)
    admitted = admit_preflight_input_token(ref)
    {**_WORK_CHANGES, **_NON_WORK_CHANGES}[change](case)
    live = PreflightService(case.conn).evaluate_input(settings, material_day=RUN_NOW.date().isoformat(),
                                                       evaluated_at=RUN_NOW)
    # 改动真的让检查指纹变了：续用走的是逐项比对，而不是指纹相同的直通。
    assert live.fingerprint != admitted.fingerprint
    if change in _WORK_CHANGES:
        before = all_rows(case.conn)
        for attempt in (lambda: service(case.conn).preview(admitted, now=RUN_NOW),
                        lambda: service(case.conn).accept(ref, token, "work-scope-changed-0001")):
            with pytest.raises(WorkbenchCommandRejected) as stale:
                attempt()
            assert (stale.value.code, stale.value.status, str(stale.value)) == ("snapshot_stale", 409, PREFLIGHT_CHANGED)
        assert all_rows(case.conn) == before
    else:
        preview = service(case.conn).preview(admitted, now=RUN_NOW)
        assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
        accepted = service(case.conn).accept(ref, token, "non-work-edit-0001")
        assert accepted["result"] == "accepted" and accepted["replayed"] is False


@pytest.mark.parametrize("drifts", [1, 2])
def test_run_preview_rechecks_once_when_its_stamp_read_meets_a_commit(job_case, drifts):
    """授权预览第二阶段的同戳补读（范围外报工按算出的下界读）撞上另一条连接刚提交的写入：整轮重读重检一次照常签票；
    连续两轮都撞上按 409 snapshot_stale 拒绝。"""
    from core.services.workbench.run.jobs import WorkbenchRunService
    from tests.workbench.run_jobs_support import RUN_NOW, connection
    from web.routes.workbench.preflight import (
        admit_preflight_input_token,
        evaluate_preflight_input,
        load_preflight_input,
    )
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = job_case
    ref = case.preflight()
    rounds = []

    def drifting_resolver(loaded, admitted_input, *, material_day, evaluated_at):
        # 第二阶段一开始：第一阶段读完的事实已封存，另一条连接这时提交一次只改备注的写入。
        if len(rounds) < drifts:
            with closing(connection(case.path)) as other:
                other.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"第 {len(rounds) + 1} 轮",))
                other.commit()
        rounds.append(loaded.facts.stamp)
        return evaluate_preflight_input(loaded, admitted_input, material_day=material_day, evaluated_at=evaluated_at)

    run_svc = WorkbenchRunService(
        case.conn, integration_enabled=True, input_loader=load_preflight_input, input_resolver=drifting_resolver,
        input_admitter=admit_preflight_input_token, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: RUN_NOW,
    )
    if drifts == 1:
        preview = run_svc.preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
    else:
        with pytest.raises(WorkbenchCommandRejected) as stale:
            run_svc.preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
    # 两轮各在自己的读事务里读到了新的写入标记。
    assert len(rounds) == 2 and rounds[0] != rounds[1]
    assert not case.conn.in_transaction
