"""Phase 1 lock-free bundle preparation, Phase 2/3 worker persistence, and real app admission boundaries."""

import json
import sqlite3
from contextlib import closing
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
from core.services.workbench.run import worker as worker_module
from core.services.workbench.run.compute import compute_prepared_run
from core.services.workbench.run.preflight_facts import ArchivedPreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.refs import new_ref
from data.repositories.workbench_preflight_facts_repo import SCOPED_TABLE_PREDICATES
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.solve_host_support import solve_host as _solve_host  # noqa: F401
from tests.workbench.wb_catalog_support import all_rows, publish_official_plan
from tests.workbench.wb_run_support import (
    StepClock,
    assert_terminal_writes_hold_no_json,
    install_runtime,
    ledger_plan_binds,
    observe_worker_transactions,
    terminal_stamps,
    wait_runtime_idle,
)
from tests.workbench.wb_run_support import job_case as _job_case  # noqa: F401
from tests.workbench.wb_run_support import owned_case as _owned_case  # noqa: F401
from tests.workbench.wb_run_support import run_job_service as service
from web.bootstrap.workbench_run_runtime import WorkbenchRunRuntime
from web.public_token_registry import MAX_PREVIEW_SLOTS, PreviewRecord, get_preview_registry
from web.routes.workbench.preflight import INPUT_SCOPE


def _evict_scope_token(app, scope: str, token: str) -> None:
    """用真实预览登记表填满 128 槽容量，触发 OrderedDict LRU 淘汰且不依赖时钟。"""
    registry = get_preview_registry(app)
    for idx in range(MAX_PREVIEW_SLOTS):
        registry.register(
            PreviewRecord(
                scope=scope,
                target_identity=("evict", idx),
                normalized_input={"idx": idx},
                preview_output_digest=f"evict-{idx}",
            )
        )
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        registry.resolve(scope, token, stale_message="evicted")
    assert rejected.value.code == "stale_write"


def test_admission_refuses_execution_facts_over_the_stored_read_limit(job_case, monkeypatch):
    # CandidateStore.capture 按 MAX_FACT_BYTES 读回保存的报工原件；超过上限的原件在 Phase 1 准备阶段即按最终字节数拒收，
    # 不留下任何排产记录。
    from core.services.workbench.run import jobs as jobs_module

    case = job_case
    for seq in range(2, 40):
        case.operation("B1", seq=seq)
    case.conn.commit()
    first = case.prepare_bundle(key="run-request-execution-limit-01")
    normalized_bytes = len(first.normalized_input_json.encode("utf-8"))
    execution_bytes = len(first.execution_json.encode("utf-8"))
    assert execution_bytes > normalized_bytes + 1000
    monkeypatch.setattr(jobs_module, "MAX_FACT_BYTES", (normalized_bytes + execution_bytes) // 2)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        case.prepare_bundle(key="run-request-execution-limit-02")
    assert (rejected.value.code, rejected.value.status) == ("candidate_capacity_exceeded", 413)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


def test_prepared_bundle_reads_stored_date_text_and_detaches_from_connection(job_case, solve_host):
    """Phase 1 产出的 PreparedSolveBundle 保留 DATE 原文、100% 脱离数据库连接，关掉受理连接后仍可独立完成求解。"""
    case = job_case
    bundle = case.prepare_bundle(key="prepared-detached-bundle-01")
    assert bundle.named_tables["Batches"][0]["due_date"] == "2026-09-25"
    assert isinstance(bundle.business.facts, ArchivedPreflightFacts)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0

    case.conn.close()
    solved = compute_prepared_run(bundle.business, run_ref=bundle.run_ref, solve_host=solve_host)
    assert solved.state == "complete"
    assert len(solved.candidates) >= 1


_SELECTION_KEYS = {
    "primary_objective",
    "target_objectives",
    "selected_candidate_ref",
    "objective_winners",
    "objective_winner_reasons",
    "objective_field_order",
    "selected_score",
    "reason_code",
    "scoring_scope",
    "evidence_state",
    "strategy_cards",
}
_PROCESS_KEYS = {
    "version",
    "primary_objective",
    "target_objectives",
    "search_depth_tier",
    "elapsed_ms",
    "stop_reason",
    "budget_decodes",
    "consumed_decodes",
    "reused_decodes",
    "first_complete_seq",
    "targets",
    "scopes",
}
_PROCESS_TARGET_KEYS = {
    "objective_status",
    "allotted_decodes",
    "consumed_decodes",
    "first_improvement_seq",
    "last_improvement_seq",
    "winner_reason_code",
    "event_total_count",
    "field_order",
    "stages",
    "points",
}


def test_real_solve_persists_candidates_receipt_read_models_and_impacts(job_case):
    """真实排产端到端：Phase 1 零写入备包后，worker 经真实求解宿主一帧求解并单事务落库；候选工件、回执、读模型表头与过程、
    影响账单逐层按保存键表落库。手选新批次 B2，已发布的 B1 作为正式计划在用底盘自动带入，所以走三张策略卡。"""
    case = job_case
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T08:45:00",
            }
        ],
    )
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.commit()
    bundle = case.prepare_bundle(key="real-solve-end-to-end-01", settings=case.settings("B2"))
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    out = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute_bundle(bundle)
    assert out.state in ("complete", "partial") and out.result_persisted is True, out
    run_ref = bundle.run_ref

    artifacts = {
        ref: json.loads(text)
        for ref, text in case.conn.execute(
            "SELECT candidate_ref, artifact_json FROM WorkbenchRunCandidates WHERE run_ref=?", (run_ref,)
        )
    }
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

    receipt = json.loads(
        case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0]
    )
    assert set(receipt) == {"result_persisted", "state", "error", "candidates", "selection", "operation_effort"}
    assert {row["candidate_ref"] for row in receipt["candidates"]} == set(artifacts)
    selection = receipt["selection"]
    assert set(selection) == _SELECTION_KEYS
    assert selection["selected_candidate_ref"] in artifacts
    job_row = case.conn.execute(
        "SELECT run_seq, selected_candidate_ref FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)
    ).fetchone()
    assert tuple(job_row) == (1, selection["selected_candidate_ref"])
    cards = selection["strategy_cards"]
    assert set(cards) == {
        "insert_only",
        "rush_minimal_shift",
        "global_reoptimize",
        "default_comparison",
        "primary_winner_relation",
    }
    assert set(cards["insert_only"]) == {"available", "reason", "conflicts"}
    assert set(cards["rush_minimal_shift"]) == {
        "available",
        "cut_status",
        "unmet_rush_batch_ids",
        "unknown_rush_batch_ids",
        "machine_change_count",
        "reused_from_role",
        "failure_reason",
    }
    assert set(cards["global_reoptimize"]) == {"reused_from_role", "reused_label"}
    assert set(cards["default_comparison"]) == {"comparison_mode", "reference_candidate_ref"}

    header_json, process_json = case.conn.execute(
        "SELECT header_json, process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)
    ).fetchone()
    header, process = json.loads(header_json), json.loads(process_json)
    assert header["selection"] == selection and header["state"] == out.state
    assert set(process) == _PROCESS_KEYS
    assert process["version"] == UNIFIED_PROCESS_VERSION == "unified-optimization-process-v2"
    assert process["target_objectives"] == selection["target_objectives"]
    assert set(process["targets"]) == set(process["target_objectives"])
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
        assert set(scope) == {
            "objective_scope",
            "components_known",
            "is_complete",
            "scheduled_operation_refs",
            "complete_batch_refs",
        }

    impact_targets = {
        ref
        for (ref,) in case.conn.execute(
            "SELECT DISTINCT target_ref FROM WorkbenchPlanImpacts WHERE target_kind='run_candidate'"
        )
    }
    assert impact_targets == set(artifacts)


def test_admission_prepares_outside_the_lock_and_replays_in_memory_runtime(job_case, monkeypatch):
    from core.models.schedule_config_runtime_snapshot import default_schedule_config_snapshot

    case = job_case
    case.app.config["DATABASE_PATH"] = str(case.path)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T08:45:00",
            }
        ],
    )
    case.conn.commit()

    rt = WorkbenchRunRuntime(case.app)
    rt._ready = True
    ref = case.intent()
    before = all_rows(case.conn)
    statements = []
    case.conn.set_trace_callback(statements.append)
    with ledger_plan_binds(monkeypatch) as recorded:
        accepted = service(case.conn, input_consumed=rt.is_input_consumed).accept(
            ref, "run-request-00000001", runtime=rt
        )
    case.conn.set_trace_callback(None)
    assert set(accepted) == {"ok", "result", "run_ref", "receipt_ref"}
    assert accepted["ok"] is True and accepted["result"] == "accepted"
    assert "BEGIN IMMEDIATE" not in statements
    assert all_rows(case.conn) == before

    # 随历史增长的表只读活跃闭包，每张都走主键或索引查找（只扫传参的 json_each 虚表）。
    captured = {sql.split(' FROM "', 1)[1].split('"', 1)[0]: sql for sql in statements if sql.startswith("SELECT +")}
    for name in SCOPED_TABLE_PREDICATES:
        plan = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + captured[name])]
        assert all(not detail.startswith("SCAN") or "VIRTUAL TABLE" in detail for detail in plan), (name, plan)
    official = case.conn.execute('SELECT plan_ref, version FROM "ScheduleHistory"').fetchone()
    assert recorded.live_snapshots() == [[tuple(official)]]

    mem = rt.get_memory_run_status(accepted["run_ref"])
    assert mem is not None
    assert mem["scope_summary"]["run_options"]["search_depth_tier"] == "standard"

    # 同键重放直接从内存槽返回，零 SQL 语句。
    statements.clear()
    case.conn.set_trace_callback(statements.append)
    replayed = service(case.conn, input_consumed=rt.is_input_consumed).accept(ref, "run-request-00000001", runtime=rt)
    case.conn.set_trace_callback(None)
    assert replayed == accepted and statements == []

    # 槽位占用期间不同 request_key 返回 409 scheduling_busy 并带 active_run_ref。
    with pytest.raises(WorkbenchCommandRejected) as busy:
        service(case.conn, input_consumed=rt.is_input_consumed).accept(ref, "run-request-00000002", runtime=rt)
    assert (busy.value.code, busy.value.status) == ("scheduling_busy", 409)
    assert busy.value.conflicts == [{"code": "scheduling_busy", "active_run_ref": accepted["run_ref"]}]

    # 淘汰原检查票后，同键仍从内存槽重放。
    _evict_scope_token(case.app, INPUT_SCOPE, ref)
    assert (
        service(case.conn, input_consumed=rt.is_input_consumed).accept(ref, "run-request-00000001", runtime=rt)
        == accepted
    )
    assert not case.conn.in_transaction

    # 搜索深度档位校验与档位透传（归档配置仍为默认 standard）。
    for invalid_tier in (True, "quick"):
        with pytest.raises(WorkbenchCommandRejected) as tier_rejected:
            case.preflight(dict(case.settings(), search_depth_tier=invalid_tier))
        assert tier_rejected.value.code == "invalid_input" and tier_rejected.value.status == 422
    default_cfg = default_schedule_config_snapshot()
    budget_bundle = case.prepare_bundle(
        key="run-request-00000003", settings=dict(case.settings(), search_depth_tier="fast")
    )
    assert budget_bundle.business.config.search_depth_tier == budget_bundle.run_options["search_depth_tier"] == "fast"
    assert budget_bundle.business.config.graph_analysis_mode == default_cfg.graph_analysis_mode
    assert budget_bundle.public_head["scope_summary"]["run_options"]["search_depth_tier"] == "fast"
    assert budget_bundle.schedule_config["search_depth_tier"] == "standard"


def test_completion_writes_pre_encoded_results_and_status_reads_stay_narrow(job_case, monkeypatch, solve_host):
    case = job_case
    bundle = case.prepare_bundle(key="run-request-status-0002")
    captured_scope = bundle.public_head["scope_summary"]
    assert captured_scope["operation_count"] == 1
    assert (captured_scope["run_options"]["primary_objective"], captured_scope["objective_label"]) == (
        "min_overdue",
        "最少超期",
    )

    completed = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=solve_host).execute_bundle(bundle)
    assert completed.state == "complete" and completed.result_persisted is True

    receipt_json = case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (bundle.run_ref,)
    ).fetchone()[0]
    assert set(json.loads(receipt_json)) == {
        "result_persisted",
        "state",
        "error",
        "candidates",
        "selection",
        "operation_effort",
    }

    # status 只读窄列，不碰大 JSON 归档与明细任务表。
    status_reads = []
    original_status = WorkbenchRunRepository.status

    def small_read(method, observed):
        def read(repo, ref):
            def authorize(action, table, column, _database, _trigger):
                if action == sqlite3.SQLITE_READ:
                    observed.append((table, column))
                    if (
                        table == "WorkbenchRunCandidateTasks"
                        or (
                            table == "WorkbenchRunJobs"
                            and column
                            in (
                                "normalized_input_json",
                                "conditions_archive_json",
                                "execution_json",
                                "dispositions_json",
                            )
                        )
                        or (table == "WorkbenchRunReceipts" and column == "result_json")
                    ):
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            repo.conn.set_authorizer(authorize)
            try:
                return method(repo, ref)
            finally:
                repo.conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)

        return read

    monkeypatch.setattr(WorkbenchRunRepository, "status", small_read(original_status, status_reads))
    persisted_status = service(case.conn).get(bundle.run_ref)
    assert persisted_status["state"] == "complete" and len(persisted_status["candidates"]) == 1
    assert status_reads
    assert all(table != "WorkbenchRunCandidateTasks" for table, _column in status_reads)
    assert (
        case.conn.execute(
            "SELECT COUNT(*) FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (bundle.run_ref,)
        ).fetchone()[0]
        == 1
    )
    assert (
        case.conn.execute(
            "SELECT COUNT(*) FROM WorkbenchRunCandidateReadModels WHERE run_ref=?", (bundle.run_ref,)
        ).fetchone()[0]
        == 1
    )


def _observed_end(case, bundle, solve_host, monkeypatch):
    """One worker execution under observation, tracing every SQLite connection the worker opens."""
    clock = StepClock(datetime(2026, 9, 10, 12, 1))
    worker = WorkbenchRunWorker(str(case.path), clock=clock, solve_host=solve_host)
    with observe_worker_transactions(monkeypatch) as (log, opened):
        outcome = worker.execute_bundle(bundle)
    return outcome, log, opened, clock


def test_success_end_writes_only_columns_encoded_before_its_transaction(job_case, solve_host, monkeypatch):
    """成功终态：候选、读模型、影响账单、归档与回执都在写事务外编码；终态单次 BEGIN IMMEDIATE 内标准库 JSON 编解码
    0 次，任务与回执两处终态时刻逐字相等。"""
    case = job_case
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T08:45:00",
            }
        ],
    )
    case.batch("B2")
    case.operation("B2", seq=1)
    case.conn.commit()
    bundle = case.prepare_bundle(key="zero-json-success-01", settings=case.settings("B2"))
    outcome, log, opened, clock = _observed_end(case, bundle, solve_host, monkeypatch)
    assert outcome.state in ("complete", "partial") and outcome.result_persisted is True, outcome
    assert len(opened) == 1
    (end,) = assert_terminal_writes_hold_no_json(log, ends=1)
    assert end.runs("INSERT INTO WorkbenchRunJobs")
    assert end.runs("INSERT INTO WorkbenchRunCandidates") and end.runs("INSERT INTO WorkbenchPlanImpacts")
    assert end.runs("INSERT INTO WorkbenchRunDecisionReadModels")
    assert clock.readings == 2
    finished_at = (clock.start + timedelta(milliseconds=2)).isoformat(timespec="microseconds")
    assert terminal_stamps(case.conn, bundle.run_ref) == (finished_at, finished_at)


def test_business_rejection_end_writes_zero_rows_and_opens_zero_connections(job_case, solve_host, monkeypatch):
    """确定性业务拒绝（1 个 8 小时工作日排 3 件各 8 小时）：只返失败结果，零数据库连接、零写库。"""
    case = job_case
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=28800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    bundle = case.prepare_bundle(
        key="zero-json-rejection-01", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-09")
    )
    outcome, log, opened, _clock = _observed_end(case, bundle, solve_host, monkeypatch)
    assert (outcome.state, outcome.error["code"], outcome.result_persisted) == (
        "failed",
        "schedule_window_exceeded",
        False,
    )
    assert opened == [] and log.write_transactions() == []
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


def test_interrupted_end_writes_zero_rows_and_opens_zero_connections(job_case, monkeypatch):
    """求解宿主已关闭（``KernelClosedError``）：只返中断结果，零数据库连接、零写库。"""
    case = job_case
    bundle = case.prepare_bundle(key="zero-json-interrupted-01")
    closed = SolveHost()
    closed.close()
    outcome, log, opened, _clock = _observed_end(case, bundle, closed, monkeypatch)
    assert (outcome.state, outcome.error["code"], outcome.result_persisted) == ("interrupted", "run_interrupted", False)
    assert opened == [] and log.write_transactions() == []
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


@pytest.mark.parametrize("stage", ("compute_prepared_run", "prepare_run_result"))
def test_uncaught_failure_end_writes_zero_rows_and_returns_failed_outcome(job_case, monkeypatch, solve_host, stage):
    """求解中途或组装结果时未捕获异常：execute_bundle 返回 failed 且 result_persisted=False，零数据库连接、零写库。"""
    case = job_case
    bundle = case.prepare_bundle(key="zero-json-uncaught-01")

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom during compute")

    monkeypatch.setattr(worker_module, stage, explode)
    outcome, log, opened, _clock = _observed_end(case, bundle, solve_host, monkeypatch)
    assert (outcome.state, outcome.error["code"], outcome.result_persisted) == (
        "failed",
        "candidate_computation_failed",
        False,
    )
    assert opened == [] and log.write_transactions() == []
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


_RUN_KEY = "run-request-00000001"


@pytest.mark.parametrize(
    "method,path,endpoint_name,failure",
    [
        ("GET", "/runs/" + "a" * 48, "run_api_failures.get_scheduling_run", RuntimeError("run service broke")),
        ("POST", "/runs", "run_api_failures.accept_scheduling_run", RuntimeError("run service broke")),
    ],
    ids=["read-unexpected", "accept-unexpected"],
)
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
    app.extensions["aps.ensure_request_db"] = lambda: None
    bp = Blueprint("run_api_failures", __name__)
    scheduling_jobs.register_scheduling_job_routes(bp)
    app.register_blueprint(bp)
    body = {"input_ref": "input", "request_key": _RUN_KEY} if method == "POST" else None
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
    (record,) = [item for item in caplog.records if item.getMessage() == expected_log]
    assert record.exc_info[1] is failure


def test_run_preview_admission_issues_do_not_mutate_preflight_blockers_and_block_prepare(job_case):
    from core.services.workbench.run.jobs import WorkbenchRunService
    from tests.workbench.wb_run_support import RUN_NOW
    from web.routes.workbench.preflight import (
        admit_preflight_input_token,
        evaluate_preflight_input,
        load_preflight_input,
    )

    case = job_case
    ref_ok = case.preflight()
    observed = []

    def tracking_resolver(loaded, admitted_input, *, material_day, evaluated_at):
        prepared = evaluate_preflight_input(
            loaded, admitted_input, material_day=material_day, evaluated_at=evaluated_at
        )
        observed.append(prepared)
        return prepared

    run_svc = WorkbenchRunService(
        case.conn,
        integration_enabled=True,
        input_loader=load_preflight_input,
        input_resolver=tracking_resolver,
        input_admitter=admit_preflight_input_token,
        clock=lambda: RUN_NOW,
    )
    valid_preview = run_svc.preview(admit_preflight_input_token(ref_ok), now=RUN_NOW)
    assert valid_preview["capabilities"]["scheduling.run"] is True and valid_preview["blocked_reasons"] == []
    assert len(observed) == 1

    # 受监听的 Batches 变为待料后，旧检查票因处置语义变化被 snapshot_stale 拦截，绝不放行。
    case.conn.execute("UPDATE Batches SET ready_status='no' WHERE batch_id='B1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as stale_after_change:
        run_svc.prepare_bundle(ref_ok, run_ref=new_ref(), request_key="run-request-admission-stale-change-01")
    assert stale_after_change.value.code == "snapshot_stale"

    # 待料不可排状态下重新预检：capabilities["scheduling.run"] 为 False，preflight.blockers 保持不可变元组不被原地污染。
    ref_bad = case.preflight()
    preview = run_svc.preview(admit_preflight_input_token(ref_bad), now=RUN_NOW)
    assert isinstance(observed[-1].blockers, tuple)
    assert preview["capabilities"]["scheduling.run"] is False
    assert preview["blocked_reasons"]
    with pytest.raises(WorkbenchCommandRejected) as blocked_prepare:
        run_svc.prepare_bundle(ref_bad, run_ref=new_ref(), request_key="run-request-admission-blocked-01")
    assert blocked_prepare.value.code == "constraint_conflict"

    # 纯内存验票：错票/淘汰票在读库与预检前直接拒绝 snapshot_stale。
    calls_before_bad_ref = len(observed)
    with pytest.raises(WorkbenchCommandRejected) as bad_ref:
        run_svc.prepare_bundle("unknown-input-ref", run_ref=new_ref(), request_key="run-request-admission-bad-ref-01")
    assert bad_ref.value.code == "snapshot_stale"
    assert len(observed) == calls_before_bad_ref


def test_decision_read_model_row_is_written_once_as_full_immutable_terminal_row(job_case, solve_host):
    """终态单事务一次性写满决策读模型行（含 header_json、process_json 与日历归档），随后对任务行与读模型的任何修改或删除均被触发器拒绝。"""
    case = job_case
    bundle = case.prepare_bundle(key="decision-row-lifecycle-01")
    result = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=solve_host).execute_bundle(bundle)
    assert result.state == "complete" and result.result_persisted is True
    run_ref = bundle.run_ref

    finished = dict(
        case.conn.execute("SELECT * FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()
    )
    assert "dispositions_json" not in finished
    assert all(
        finished[name + "_json"] is not None
        for name in (
            "scope",
            "header",
            "context",
            "memberships",
            "calendar",
            "official",
            "official_arrangements",
            "official_occupancy",
            "process",
            "actual_background",
        )
    )
    assert json.loads(finished["header_json"])["state"] == "complete"
    assert "default_resource_cohorts" in json.loads(finished["official_json"])
    assert "arrangements" not in json.loads(finished["official_json"])
    assert "missing_candidate_reference" not in json.loads(finished["context_json"])

    archive = json.loads(
        case.conn.execute(
            "SELECT conditions_archive_json FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)
        ).fetchone()[0]
    )
    calendar = json.loads(finished["calendar_json"])
    kind = archive["columns"]["WorkbenchEntityRefs"].index("kind")
    assert {row[kind] for row in archive["tables"]["WorkbenchEntityRefs"]} > {"machine", "operator"}
    assert calendar["columns"] == {name: archive["columns"][name] for name in calendar["columns"]}
    assert calendar["tables"]["WorkbenchEntityRefs"] == [
        row for row in archive["tables"]["WorkbenchEntityRefs"] if row[kind] in ("machine", "operator")
    ]
    assert all(
        calendar["tables"][name] == archive["tables"][name]
        for name in calendar["tables"]
        if name != "WorkbenchEntityRefs"
    )
    assert captured_calendar_tables(ArchivedFactsCapture(archive)) == archived_calendar_tables(calendar)

    with pytest.raises(sqlite3.IntegrityError, match="run ledger is permanent"):
        case.conn.execute("UPDATE WorkbenchRunJobs SET dispositions_json='[]' WHERE run_ref=?", (run_ref,))
    case.conn.rollback()
    for statement in (
        "UPDATE WorkbenchRunDecisionReadModels SET header_json='{}' WHERE run_ref=?",
        "UPDATE WorkbenchRunDecisionReadModels SET process_json='{}' WHERE run_ref=?",
        "UPDATE WorkbenchRunDecisionReadModels SET scope_json='{}' WHERE run_ref=?",
        "UPDATE WorkbenchRunDecisionReadModels SET calendar_json='{}' WHERE run_ref=?",
        "DELETE FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="run read model is permanent"):
            case.conn.execute(statement, (run_ref,))
    case.conn.rollback()


def test_accept_replays_same_key_when_input_ref_evicted_during_preparing_and_rejects_unconsumed_evicted_ticket(
    job_case, monkeypatch
):
    """首请求在淘汰前已过准入进入 preparing 并 publish_prepared，同键并发等待者唤醒后精确重放同一受理；从未消费的已淘汰检查票在空闲运行时上必返 409 snapshot_stale 且自然保持 idle。"""
    import threading

    from core.services.workbench.run import jobs
    from tests.workbench.wb_run_support import run_connection as connection

    case = job_case
    case.app.config["DATABASE_PATH"] = str(case.path)
    rt = WorkbenchRunRuntime(case.app)
    rt._ready = True
    ref = case.intent()
    key = "concurrent-evicted-input-ref-001"
    entered = threading.Event()
    release = threading.Event()
    prepare_admission = jobs.prepare_candidate_admission

    def pause_in_phase_one(*, prepared):
        if prepared.preflight_facts.conn is case.conn:
            entered.set()
            assert release.wait(timeout=10), "test did not release preparing"
        return prepare_admission(prepared=prepared)

    monkeypatch.setattr(jobs, "prepare_candidate_admission", pause_in_phase_one)

    first_outcome, second_outcome = {}, {}

    def run_first():
        with case.app.app_context():
            try:
                first_outcome["result"] = service(case.conn, input_consumed=rt.is_input_consumed).accept(
                    ref, key, runtime=rt
                )
            except WorkbenchCommandRejected as exc:
                first_outcome["error"] = exc

    def run_second():
        with case.app.app_context(), closing(connection(case.path)) as retry_conn:
            try:
                second_outcome["result"] = service(retry_conn, input_consumed=rt.is_input_consumed).accept(
                    ref, key, runtime=rt
                )
            except WorkbenchCommandRejected as exc:
                second_outcome["error"] = exc

    t1 = threading.Thread(target=run_first)
    t2 = threading.Thread(target=run_second)
    t1.start()
    try:
        assert entered.wait(timeout=10), "first request did not reach preparing"
        assert rt.status["phase"] == "preparing"
        # 首请求已在淘汰前过准入并占用 preparing 槽位；此时淘汰检查票并放行同键第二请求等待。
        _evict_scope_token(case.app, INPUT_SCOPE, ref)
        t2.start()
    finally:
        release.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive()
    # 首请求在淘汰前已过 input_admitter 并成功 publish_prepared，同键第二请求等待后精确重放同一受理。
    assert first_outcome["result"] == second_outcome["result"]
    assert rt.status["phase"] == "solving"

    # 在全新独立空闲运行时上，从未消费的已淘汰检查票必报 409 snapshot_stale 且自然保持 idle。
    rt2 = WorkbenchRunRuntime(case.app)
    rt2._ready = True
    evicted_ref = case.intent()
    _evict_scope_token(case.app, INPUT_SCOPE, evicted_ref)
    with pytest.raises(WorkbenchCommandRejected) as stale:
        service(case.conn, input_consumed=rt2.is_input_consumed).accept(
            evicted_ref, "evicted-fresh-key-01", runtime=rt2
        )
    assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
    assert rt2.status["phase"] == "idle"
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


def test_accept_prefers_input_already_used_over_evicted_ticket_and_disabled_worker_returns_503(owned_case):
    """同一检查票经真实后台工作线程完成首单回到 idle 后即便又被 LRU 淘汰，仍优先报 input_already_used；未开通运行器时直接返 503 run_worker_not_connected。"""
    case = owned_case
    rt = install_runtime(case)
    ref = case.intent()

    first = service(case.conn, input_consumed=rt.is_input_consumed).accept(ref, "used-winner-0001", runtime=rt)
    assert first["result"] == "accepted"
    assert wait_runtime_idle(rt, 20), rt.status
    _evict_scope_token(case.app, INPUT_SCOPE, ref)

    with pytest.raises(WorkbenchCommandRejected) as used:
        service(case.conn, input_consumed=rt.is_input_consumed).accept(ref, "used-loser-00002", runtime=rt)
    assert (used.value.code, used.value.status) == ("input_already_used", 409)
    assert rt.status["phase"] == "idle"

    fresh_ref = case.intent()
    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as disabled:
        disabled_svc.accept(fresh_ref, "disabled-worker-req-01", runtime=None)
    assert (disabled.value.code, disabled.value.status) == ("run_worker_not_connected", 503)


def test_real_create_app_run_preview_admits_evicted_input_ref_before_opening_db(db_env, monkeypatch):
    """OD10 + 零开库路径：真实 create_app_core() 下 POST /scheduling/runs/preview 延迟开库（坏格式与被 128 槽淘汰的
    真票开库 0 次，有效活票开库 1 次）；GET/HEAD /scheduling/runs/preview 在 _DEFERRED_DB_ROUTE_ENDPOINTS 下先验 run_ref
    返 400 invalid_input 且开库 0 次。"""
    from core.infrastructure.database import get_connection
    from tests.workbench.wb_run_support import preflight_ref_for as preflight_batch_ref
    from tests.workbench.wb_run_support import preflight_seed as seed_preflight
    from web.bootstrap import factory

    app = factory.create_app_core()
    with get_connection(db_env) as conn:
        seed_preflight(conn)
        batch_ref = preflight_batch_ref(conn)
    client = app.test_client()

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
    evicted_ref = first_pre.get_json()["data"]["input_ref"]

    # 填满 PreviewRegistry 128 槽触发真实 OrderedDict LRU 淘汰，不依赖任何墙钟或私有 time 钩子。
    _evict_scope_token(app, INPUT_SCOPE, evicted_ref)

    second_pre = client.post("/api/workbench/v1/scheduling/preflight", json=preflight_payload)
    assert second_pre.status_code == 200, second_pre.get_data(as_text=True)
    live_ref = second_pre.get_json()["data"]["input_ref"]

    connect_calls, orig_get_connection = [], factory.get_connection
    monkeypatch.setattr(
        factory,
        "get_connection",
        lambda *args, **kwargs: connect_calls.append(args) or orig_get_connection(*args, **kwargs),
    )

    # 1. 非法格式与已被 LRU 淘汰的真票在开库前直接拒绝（400/409），开库次数严格为 0。
    bad_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": []})
    assert bad_resp.status_code == 400 and bad_resp.get_json()["error"]["code"] == "invalid_input"
    assert len(connect_calls) == 0

    stale_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": evicted_ref})
    assert stale_resp.status_code == 409, stale_resp.get_data(as_text=True)
    assert stale_resp.get_json()["error"]["code"] == "snapshot_stale"
    assert len(connect_calls) == 0

    # 2. 有效活票通过纯内存准入后按需打开正式库 1 次并成功返回 200。
    live_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": live_ref})
    assert live_resp.status_code == 200, live_resp.get_data(as_text=True)
    assert live_resp.get_json()["data"]["capabilities"]["scheduling.run"] is False
    assert len(connect_calls) == 1

    # 3. GET / HEAD /scheduling/runs/preview 命中 _DEFERRED_DB_ROUTE_ENDPOINTS，先校验 run_ref 返 400 且开库 0 次。
    connect_calls.clear()
    get_resp = client.get("/api/workbench/v1/scheduling/runs/preview")
    assert get_resp.status_code == 400 and get_resp.get_json()["error"]["code"] == "invalid_input"
    assert len(connect_calls) == 0

    connect_calls.clear()
    head_resp = client.head("/api/workbench/v1/scheduling/runs/preview")
    assert head_resp.status_code == 400
    assert len(connect_calls) == 0


def _remark(round_number):
    """第二条连接上的一次真实写事务：只改批次备注（非排产工作字段），库的写入标记随之前进。"""

    def write(other):
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"第 {round_number} 轮并发改备注",))
        other.execute("COMMIT")

    return write


def _unrelated_log(other):
    """域外提交：只写操作日志，不推进排产预检来源修订。"""
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO OperationLogs(log_level, module, action) VALUES ('INFO', 'test', 'unrelated-run-drift')")
    other.execute("COMMIT")


@pytest.mark.parametrize(
    "rounds,expected",
    [
        pytest.param([_unrelated_log], "prepared", id="unrelated-domain-commits-once"),
        pytest.param([_remark(1), None], "prepared", id="one-drift-recomputes-once"),
        pytest.param([_remark(1), _remark(2)], "snapshot_stale", id="two-drifts-stale"),
    ],
)
def test_prepare_bundle_holds_no_sqlite_lock_and_settles_concurrent_writes(job_case, monkeypatch, rounds, expected):
    """回滚日志（DELETE）模式下 prepare_bundle 停在业务准备阶段（不开事务）时不持任何 SQLite 锁：第二条连接 200ms 忙等的
    BEGIN IMMEDIATE→写→COMMIT 立即成功。放行后库已变就重读重算一轮；两轮都变按 409 snapshot_stale 拒绝且零写入。"""
    import threading

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.run import jobs, preflight_facts
    from tests.workbench.wb_run_support import run_connection as connection

    case = job_case
    key = "lock-free-prepare-0001"
    ref = case.intent()
    pauses = [(threading.Event(), threading.Event()) for _ in rounds]
    seen, at_stamp = [], []
    prepare_admission = jobs.prepare_candidate_admission
    build_bundle = jobs.WorkbenchRunService._build_bundle
    read_at_stamp = preflight_facts.read_at_stamp

    def marked_read_at_stamp(conn, stamp, reader):
        at_stamp.append(conn)
        try:
            return read_at_stamp(conn, stamp, reader)
        finally:
            at_stamp.pop()

    def pause_in_phase_one(*, prepared):
        if prepared.preflight_facts.conn is case.conn:
            paused, resume = pauses[len(seen)]
            phase = {
                "transaction": has_active_transaction_on_current_thread(),
                "in_transaction": case.conn.in_transaction,
                "bare": [],
                "at_stamp": [],
            }
            seen.append(phase)
            case.conn.set_trace_callback(lambda sql: phase["at_stamp" if case.conn in at_stamp else "bare"].append(sql))
            paused.set()
            assert resume.wait(timeout=10), "the concurrent writer did not finish"
        try:
            return prepare_admission(prepared=prepared)
        except BaseException:
            if prepared.preflight_facts.conn is case.conn:
                case.conn.set_trace_callback(None)
            raise

    def traced_build_bundle(self, *args, **kwargs):
        try:
            return build_bundle(self, *args, **kwargs)
        finally:
            if self.conn is case.conn:
                case.conn.set_trace_callback(None)

    monkeypatch.setattr(preflight_facts, "read_at_stamp", marked_read_at_stamp)
    monkeypatch.setattr(jobs, "prepare_candidate_admission", pause_in_phase_one)
    monkeypatch.setattr(jobs.WorkbenchRunService, "_build_bundle", traced_build_bundle)
    outcome = {}

    def run_prepare():
        with case.app.app_context():
            try:
                outcome["bundle"] = service(case.conn).prepare_bundle(ref, run_ref=new_ref(), request_key=key)
            except WorkbenchCommandRejected as exc:
                outcome["error"] = exc
            finally:
                case.conn.set_trace_callback(None)

    with closing(connection(case.path)) as other:
        other.execute("PRAGMA busy_timeout=200")
        assert {conn.execute("PRAGMA journal_mode").fetchone()[0] for conn in (case.conn, other)} == {"delete"}
        worker = threading.Thread(target=run_prepare)
        worker.start()
        try:
            for (paused, resume), action in zip(pauses, rounds):
                assert paused.wait(timeout=10), "prepare_bundle did not reach its preparation"
                if action is not None:
                    action(other)
                settled = all_rows(other)
                resume.set()
        finally:
            for _, resume in pauses:
                resume.set()
            worker.join(timeout=20)
    assert not worker.is_alive()
    assert [(phase["transaction"], phase["in_transaction"], phase["bare"]) for phase in seen] == [
        (False, False, [])
    ] * len(rounds)
    if expected == "prepared":
        assert "bundle" in outcome and outcome["bundle"].request_key == key
        assert any(phase["at_stamp"] for phase in seen), seen
    else:
        assert (outcome["error"].code, outcome["error"].status) == ("snapshot_stale", 409)
    assert all_rows(case.conn) == settled
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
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
        case.ref("batch", "B1"), {"pinned": True}, request_key="work-scope-pin-b1-0001"
    )
    assert pinned["result"] == "committed", pinned


def _resync_external_cycle(case):
    """工艺把外协组 G 的整段周期从 2 天改成 3 天，再经公开批次工序同步更新 B1：第 2 道按模板替换，新工序冻结新的外协
    上下文。"""
    from tests.workbench.wb_trial_support import revise_template_hours, sync_operations

    revise_template_hours(case.conn, {}, groups={"G": 3})
    _, replaced = sync_operations(case, "B1", "work-scope-external-sync-0002")
    assert (
        case.conn.execute("SELECT total_us FROM BatchExternalContexts WHERE operation_id=?", (replaced,)).fetchone()[0]
        == 3 * DAY_US
    )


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
    from tests.workbench.wb_trial_support import record_template_births, settle_part_template, sync_operations

    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G','P1',2,2,'merged',172800000000,'S1')"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',1,'T1','Turning','internal',0,900000000)"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,"
        "setup_us,unit_us) VALUES ('P1',2,'T1','Turning','external','S1','G',NULL,NULL)"
    )
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    first, external = sync_operations(case, "B1", "work-scope-external-sync-0001")
    assert first == case.op_id
    return first, external


@pytest.mark.parametrize("change", [*_WORK_CHANGES, *_NON_WORK_CHANGES])
def test_continued_preflight_rejects_work_changes_and_admits_non_work_edits(job_case, change):
    """检查票续用时现场已变（指纹变了）：排产工作范围变了（交期、优先级、工时、钉死、按新工艺同步来的外协冻结上下文）
    预览与受理备包都按检查已变 409 拒绝且零写入；只改备注、展示名，或关闭齐套检查时改齐套日，预览与备包照常放行。"""
    from core.services.workbench.run.preflight import PREFLIGHT_CHANGED, PreflightService
    from tests.workbench.wb_run_support import RUN_NOW
    from web.routes.workbench.preflight import admit_preflight_input_token

    case = job_case
    first, external = _external_route(case)
    if change == "pinned":
        publish_official_plan(
            case.conn,
            1,
            [
                {
                    "op_id": first,
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "start_time": "2026-09-09T08:00:00",
                    "end_time": "2026-09-09T08:45:00",
                },
                {
                    "op_id": external,
                    "machine_id": None,
                    "operator_id": None,
                    "start_time": "2026-09-09T08:45:00",
                    "end_time": "2026-09-11T08:45:00",
                },
            ],
        )
        case.conn.commit()
    settings = case.settings(ready_check=change != "ready_date_unchecked")
    ref = case.intent(settings)
    admitted = admit_preflight_input_token(ref)
    {**_WORK_CHANGES, **_NON_WORK_CHANGES}[change](case)
    live = PreflightService(case.conn).evaluate_input(
        settings, material_day=RUN_NOW.date().isoformat(), evaluated_at=RUN_NOW
    )
    assert live.fingerprint != admitted.fingerprint
    if change in _WORK_CHANGES:
        before = all_rows(case.conn)
        for attempt in (
            lambda: service(case.conn).preview(admitted, now=RUN_NOW),
            lambda: service(case.conn).prepare_bundle(ref, run_ref=new_ref(), request_key="work-scope-changed-0001"),
        ):
            with pytest.raises(WorkbenchCommandRejected) as stale:
                attempt()
            assert (stale.value.code, stale.value.status, str(stale.value)) == (
                "snapshot_stale",
                409,
                PREFLIGHT_CHANGED,
            )
        assert all_rows(case.conn) == before
    else:
        preview = service(case.conn).preview(admitted, now=RUN_NOW)
        assert preview["capabilities"]["scheduling.run"] is True, preview
        bundle = service(case.conn).prepare_bundle(ref, run_ref=new_ref(), request_key="non-work-edit-0001")
        assert bundle.input_ref == ref


@pytest.mark.parametrize("drifts", [1, 2])
def test_run_preview_rechecks_once_when_its_stamp_read_meets_a_commit(job_case, drifts):
    """授权预览第二阶段的同戳补读撞上另一条连接刚提交的写入：整轮重读重检一次照常放行；连续两轮都撞上按 409 snapshot_stale 拒绝。"""
    from core.services.workbench.run.jobs import WorkbenchRunService
    from tests.workbench.wb_run_support import RUN_NOW
    from tests.workbench.wb_run_support import run_connection as connection
    from web.routes.workbench.preflight import (
        admit_preflight_input_token,
        evaluate_preflight_input,
        load_preflight_input,
    )

    case = job_case
    ref = case.preflight()
    rounds = []

    def drifting_resolver(loaded, admitted_input, *, material_day, evaluated_at):
        if len(rounds) < drifts:
            with closing(connection(case.path)) as other:
                other.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"第 {len(rounds) + 1} 轮",))
                other.commit()
        rounds.append(loaded.facts.stamp)
        return evaluate_preflight_input(loaded, admitted_input, material_day=material_day, evaluated_at=evaluated_at)

    run_svc = WorkbenchRunService(
        case.conn,
        integration_enabled=True,
        input_loader=load_preflight_input,
        input_resolver=drifting_resolver,
        input_admitter=admit_preflight_input_token,
        clock=lambda: RUN_NOW,
    )
    if drifts == 1:
        preview = run_svc.preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert preview["capabilities"]["scheduling.run"] is True, preview
    else:
        with pytest.raises(WorkbenchCommandRejected) as stale:
            run_svc.preview(admit_preflight_input_token(ref), now=RUN_NOW)
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
    assert len(rounds) == 2 and rounds[0] != rounds[1]
    assert not case.conn.in_transaction


def test_j02_clock_rollback_preserves_run_history_read_and_monotonic_run_seq(job_case, solve_host):
    """J02：Win7 校时回拨导致 finished_at < started_at < accepted_at 不误报 500，且后落库的记录仍按单调递增 run_seq 排序。"""
    case = job_case
    b1 = case.prepare_bundle(key="j02-clock-rollback-01")
    step_back = iter((datetime(2026, 9, 10, 11, 50, 0), datetime(2026, 9, 10, 11, 40, 0)))
    outcome1 = WorkbenchRunWorker(str(case.path), clock=lambda: next(step_back), solve_host=solve_host).execute_bundle(
        b1
    )
    assert outcome1.state == "complete" and outcome1.result_persisted is True
    status = service(case.conn).get(b1.run_ref)
    assert status["state"] == "complete"
    assert status["finished_at"] < status["started_at"] < status["accepted_at"]

    b2 = case.prepare_bundle(key="j02-clock-rollback-02", clock=lambda: datetime(2026, 9, 10, 9, 0, 0))
    outcome2 = WorkbenchRunWorker(
        str(case.path), clock=lambda: datetime(2026, 9, 10, 9, 1, 0), solve_host=solve_host
    ).execute_bundle(b2)
    assert outcome2.state == "complete" and outcome2.result_persisted is True
    rows = case.conn.execute("SELECT run_ref, run_seq FROM WorkbenchRunJobs ORDER BY run_seq").fetchall()
    assert [tuple(row) for row in rows] == [(b1.run_ref, 1), (b2.run_ref, 2)]
