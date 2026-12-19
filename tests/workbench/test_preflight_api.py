"""Real preflight API read-only, field, scope, execution and token contracts."""

import re
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure import wire_codec
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.run.preflight_facts import LivePreflightFacts, PreflightFactsView
from core.services.workbench.run.preflight_result import project_preflight_public_data
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.preflight_support import BASE, checked, payload, ref_for
from tests.workbench.preflight_support import pf as pf_fixture  # noqa: F401
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.run_jobs_support import RUN_NOW
from tests.workbench.run_jobs_support import job_case as job_case_fixture  # noqa: F401
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, evaluate_preflight_input, load_preflight_input
from web.runtime_host import install_wall_clock


def continued(conn, admitted, *, material_day, evaluated_at):
    """续用检查票的两段，与预览、受理同一条路：读事务里读完事实，再不开事务重做检查。"""
    with LivePreflightFacts.open(conn) as facts:
        loaded = load_preflight_input(conn, admitted, facts=facts)
    return evaluate_preflight_input(loaded, admitted, material_day=material_day, evaluated_at=evaluated_at)


def test_read_only_zero_hours_and_unavailable_worker(pf, monkeypatch):
    import json
    from collections import Counter

    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
    from web.public_token_registry import resolve_public_token
    from web.routes.workbench.preflight import INPUT_SCOPE

    pf.conn.execute("UPDATE Batches SET due_date='2026-09-09',ready_date=NULL WHERE batch_id='PF-0000'")
    pf.conn.commit()
    from core.infrastructure.database import get_connection
    from core.models.content import content_text
    from core.services.workbench.facts.production_capture import (
        ProductionFactsCapture,
        resolve_active_scope,
        table_rows,
        validate_production_archive,
    )

    native = get_connection(":memory:")
    try:
        pf.conn.backup(native)
        native.execute("BEGIN")
        previous = native.execute("SELECT due_date,ready_date FROM Batches WHERE batch_id='PF-0000'").fetchone()
        capture = ProductionFactsCapture(native)
        capture.bind_scope(resolve_active_scope(native, extra_batch_ids=["PF-0000"]))
        # 产品连接与捕获读到的 DATE 列都是存储原文。
        raw = next(row for row in capture.table("Batches") if row["batch_id"] == "PF-0000")
        assert (raw["due_date"], raw["ready_date"]) == tuple(previous) == ("2026-09-09", None)
        batch_ref = next(
            row["ref"]
            for row in capture.table("WorkbenchEntityRefs")
            if row["kind"] == "batch" and row["entity_key"] == "PF-0000" and row["active"] == 1
        )
        scoped = json.loads(content_text(capture.scoped_archive(capture.prepare_scoped_archive([batch_ref], baseline_version=None, busy_operations={}))))
        assert set(scoped) == {"columns", "tables", "revisions"}
        saved = table_rows(scoped, "Batches")
        assert [row["batch_id"] for row in saved] == ["PF-0000"]
        assert saved[0]["due_date"] == "2026-09-09"
        assert raw["ready_date"] is saved[0]["ready_date"] is None
        validate_production_archive(scoped)
        assert capture.matches_admitted(ArchivedFactsCapture(scoped))
        with pytest.raises(ValueError, match="Corrupt production facts archive"):
            validate_production_archive({key: value for key, value in scoped.items() if key != "columns"})
        recorded = capture.revisions_record()
        assert capture.matches_recorded(recorded)
        with pytest.raises(ValueError, match="Corrupt production facts archive"):
            capture.matches_recorded({"revisions": {}})
    finally:
        native.close()
    table_reads = Counter()
    capture_table = WorkbenchPreflightFactsRepository.capture_table

    def captured(repo, name):
        table_reads[name] += 1
        return capture_table(repo, name)

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", captured)
    data = checked(pf)
    # 提交时可以不带物料齐套规则：规范后的输入和回执的生效配置都按整批齐套记下。
    assert "material_strategy" not in payload(pf)
    assert data["normalized_input"]["material_strategy"] == data["effective_config"]["material_strategy"] == "strict"
    first_reads = dict(table_reads)
    assert {"Batches", "BatchOperations"} <= set(first_reads)
    assert set(first_reads.values()) == {1}
    table_reads.clear()
    repeated = checked(pf)
    assert dict(table_reads) == first_reads
    assert repeated["input_ref"] != data["input_ref"]
    with pf.application.app_context():
        first_binding = resolve_public_token(INPUT_SCOPE, data["input_ref"],
            message="Preflight input is unavailable", field="input_ref")
        repeated_binding = resolve_public_token(INPUT_SCOPE, repeated["input_ref"],
            message="Preflight input is unavailable", field="input_ref")
    assert repeated_binding["fingerprint"] == first_binding["fingerprint"]
    fingerprint = json.loads(first_binding["fingerprint"])
    assert fingerprint[0] == "preflight-v2" and isinstance(fingerprint[1], dict)
    assert data["counts"]["ready_tasks"] == 1
    assert data["counts"]["blocked_tasks"] == 0
    assert data["calendar_check"] == "not_evaluated"
    assert data["effective_start"] == "2026-09-09T00:00:00"
    assert data["effective_end_exclusive"] == "2026-09-10T00:00:00"
    assert data["write_context"]["capabilities"]["scheduling.run"] is False
    assert data["write_context"]["write_token"] is None
    reasons = {row["code"] for row in data["run_blocked_reasons"]}
    assert data["run_blocked"] is True and "schedule_not_computed" in reasons
    assert "execution_projection_source" not in data and "execution_ledger_unavailable" not in reasons
    staged = checked(pf, material_strategy="stage")
    assert staged["normalized_input"]["material_strategy"] == staged["effective_config"]["material_strategy"] == "stage"


def test_unpadded_stored_due_date_is_rejected_at_scheduling_admission_like_delivery(job_case):
    from core.models.batch import parse_stored_due_date

    # 存量不补零的交期：排产准入与交付读取同一口径判为日期无效，不会一边排上、一边报交期无效。
    job_case.conn.execute("UPDATE Batches SET due_date='2026-9-9' WHERE batch_id='B1'")
    job_case.conn.commit()
    preview = run_service(job_case.conn).preview(admit_preflight_input_token(job_case.preflight()), now=RUN_NOW)
    assert [row["code"] for row in preview["write_context"]["blocked_reasons"]] == ["invalid_batch_date"]
    assert parse_stored_due_date("2026-9-9")[2:] == ("invalid", "due_date_invalid")


def test_non_text_stored_batch_dates_are_preserved_and_rejected_at_admission(job_case):
    from core.infrastructure.database import get_connection
    from core.models.workbench_run_compute import CandidateRunInputError
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.facts.run_input_rows import batch_model, batch_ready_date
    from tests.workbench.run_jobs_support import JobCase

    conn = get_connection(str(job_case.path))
    try:
        native_case = JobCase(conn)
        for bad_due in (20261015, b"\xff\xfe"):
            job_case.conn.execute("UPDATE Batches SET due_date=?, ready_date=NULL WHERE batch_id='B1'", (bad_due,))
            job_case.conn.commit()
            conn.execute("BEGIN")
            try:
                capture = ProductionFactsCapture(conn)
                row = next(item for item in capture.table("Batches") if item["batch_id"] == "B1")
                assert row["due_date"] == bad_due
                assert conn.execute("SELECT due_date FROM Batches WHERE batch_id='B1'").fetchone()[0] is not None
            finally:
                conn.rollback()
            preview = run_service(conn).preview(admit_preflight_input_token(native_case.preflight()), now=RUN_NOW)
            assert preview["write_context"]["capabilities"]["scheduling.run"] is False
            assert preview["write_context"]["blocked_reasons"] == [
                {
                    "code": "invalid_batch_date",
                    "message": "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。",
                    "summary_title": "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。",
                    "subject_kind": "global",
                }
            ]

        job_case.conn.execute(
            "UPDATE Batches SET due_date='2026-10-15', ready_date=20261005 WHERE batch_id='B1'"
        )
        job_case.conn.commit()
        conn.execute("BEGIN")
        try:
            capture = ProductionFactsCapture(conn)
            row = next(item for item in capture.table("Batches") if item["batch_id"] == "B1")
            assert row["ready_date"] == 20261005
            with pytest.raises(CandidateRunInputError) as exc_info:
                batch_model(row, ready_date_invalid=batch_ready_date(row)[1])
            assert exc_info.value.code == "invalid_batch_date"
        finally:
            conn.rollback()
        preview = run_service(conn).preview(admit_preflight_input_token(native_case.preflight()), now=RUN_NOW)
        assert preview["write_context"]["capabilities"]["scheduling.run"] is False
        assert preview["write_context"]["blocked_reasons"]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "change,stale",
    [
        (
            f"INSERT OR REPLACE INTO SystemConfig(config_key,config_value) "
            f"VALUES ('{SCHEDULING_PREFERENCES_KEY}','{{\"objective\":\"min_overdue\"}}')",
            False,
        ),
        (
            "UPDATE Batches SET remark='检查后只改备注' WHERE batch_id='B1'",
            False,
        ),
        (
            "UPDATE Machines SET status='inactive' WHERE machine_id='M1'",
            True,
        ),
    ],
)
def test_input_ref_uses_the_run_worker_facts_scope(pf, change, stale):
    # 检查到开始之间：排产不读的表或只改备注不改变处置语义与阻断码的改动照常受理；改变处置语义或阻断码则判 stale。
    data = checked(pf)
    pf.conn.execute(change)
    pf.conn.commit()
    material_day = date.today().isoformat()
    with pf.application.app_context():
        admitted_input = admit_preflight_input_token(data["input_ref"])
        if stale:
            with pytest.raises(WorkbenchCommandRejected, match="有变化"):
                continued(pf.conn, admitted_input, material_day=material_day, evaluated_at=RUN_NOW)
            return
        with LivePreflightFacts.open(pf.conn) as facts:
            loaded = load_preflight_input(pf.conn, admitted_input, facts=facts)
        # 两次重做检查都只用第一阶段读完的同一份事实。
        first, second = (
            evaluate_preflight_input(loaded, admitted_input, material_day=material_day, evaluated_at=RUN_NOW)
            for _ in range(2)
        )
    assert first.run_input.settings == second.run_input.settings == data["normalized_input"]
    assert first.run_input.settings["batch_refs"] == sorted([ref_for(pf.conn, "B1"), ref_for(pf.conn)])
    assert first.preflight_facts is second.preflight_facts is facts
    assert first.capture is second.capture is facts.capture
    assert first.evaluation_rows and all("op_id" in row for row in first.evaluation_rows)
    first_tasks = project_preflight_public_data(first)["tasks"]
    assert first_tasks and all("op_id" not in row for row in first_tasks)


@pytest.mark.parametrize("piece_id", [None, "piece-A"])
def test_excluded_operation_is_shared_by_preflight_input_and_partial_candidate(candidate_case, piece_id):
    """缺设备且选了“缺资源就不排”：这道工序跳过，后序因前序未排一起跳过；排产检查与排产输入同一份处置，候选只排上一道、不能采用。"""
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.run_candidate_adoption_support import service
    from tests.workbench.run_candidate_support import api, compute, read

    case = candidate_case
    if piece_id is not None:
        case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.operation(seq=2, piece_id=piece_id, machine_id=None)
    case.operation(seq=3, piece_id=piece_id)
    case.conn.commit()
    settings = case.settings(missing_resource_policy="exclude")
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    ))
    assert data["counts"]["ready_tasks"] == 1
    assert data["counts"]["skipped_tasks"] == 2
    assert data["blockers"] == []
    assert [item["message"] for item in data["warnings"] if item["code"] == "skipped_not_adoptable"] == [
        "这批有工序本次跳过，且不符合按工序齐套暂缓条件，排出的结果只能查看、不能采用。请先处理跳过原因后再正式排产。"]
    row = next(row for row in data["tasks"] if row["sequence"] == 2)
    assert row["status"] == "skipped"
    assert {item["code"] for item in row["issues"]} == {"machine_missing"}
    downstream = next(row for row in data["tasks"] if row["sequence"] == 3)
    assert downstream["status"] == "skipped"
    assert [item["code"] for item in downstream["issues"]] == ["predecessor_excluded"]
    _run_ref, candidates = compute(case, settings)
    assert candidates
    client = api(case)
    summary = read(client, "/candidates/" + candidates[0])["data"]["candidate"]
    assert summary["status"] == "partial" and summary["task_count"] == 1
    denied = service(case.conn).preview(candidates[0])
    assert denied["validation"]["can_adopt"] is False
    assert denied["validation"]["issues"][0]["code"] == "candidate_incomplete"
    assert case.conn.execute("SELECT COUNT(*) FROM Schedule").fetchone()[0] == 0


def test_newly_blocked_head_does_not_repeat_the_exclusion_behind_an_already_blocked_operation(candidate_case):
    """自动派工三道自制链：第 1 道的工种没有可用设备，在内核那一帧里新被阻断；第 2 道缺工时，进帧前已被阻断；第 3 道资料完整。
    第 3 道只因第 2 道排除被跳过、只记一条前道排除：内核只向后传播本帧新增的失效，不把进帧前已阻断的第 2 道再传一遍。"""
    from core.services.workbench.run.preflight import PreflightService

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_NO_MACH','无设备工种','internal')")
    case.conn.execute(
        "UPDATE BatchOperations SET op_type_id='T_NO_MACH', op_type_name='无设备工种', machine_id=NULL WHERE id=?",
        (case.op_id,),
    )
    case.operation(seq=2, unit_us=None)
    case.operation(seq=3)
    case.conn.commit()
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings(missing_resource_policy="auto_assign"), material_day=date.today().isoformat(), evaluated_at=RUN_NOW,
    ))
    tasks = {row["sequence"]: row for row in data["tasks"]}
    assert (tasks[1]["status"], [item["code"] for item in tasks[1]["issues"]]) == (
        "blocked", ["machine_missing", "auto_assign_missing_machine_pool"])
    assert (tasks[2]["status"], [item["code"] for item in tasks[2]["issues"]]) == (
        "blocked", ["hours_missing", "operation_blocked"])
    assert tasks[3]["status"] == "skipped"
    assert [(item["code"], item["predecessor_sequence"]) for item in tasks[3]["issues"]] == [("predecessor_excluded", 2)]


def test_external_cycle_gap_reports_only_an_unset_cycle(pf):
    # 库里外协周期只剩“没填”和合法值两种（表上限定 (0, 36500]），排产检查只报没填。
    from core.services.workbench.facts.production_capture import resolve_active_scope

    with LivePreflightFacts.open(pf.conn) as facts:
        facts.bind_scope(resolve_active_scope(pf.conn, extra_batch_ids=["PF-0000"]))
        checks = facts.checks()
        batch = next(row for row in facts.tables["Batches"] if row["batch_id"] == "PF-0000")
        op = next(row for row in facts.tables["BatchOperations"] if row["batch_id"] == "PF-0000")
        gaps = {cycle: [gap for gap in checks.fields(batch, dict(op, source="external", supplier_id="S1", ext_us=cycle))
                        if gap["code"] == "external_days_missing"] for cycle in (None, 2 * DAY_US)}
    assert [gap["message"] for gap in gaps[None]] == ["外协周期没填，缺设备人员时的规则也补不上。请到基础资料补填周期。"]
    assert gaps[2 * DAY_US] == []


@pytest.mark.parametrize(("patch", "paths", "message"), [
    ({"start_date": "2026-9-09"}, ["start_date"], "排产日期范围必须填完整日期。"),
    ({"end_date": "2026-02-30"}, ["end_date"], "排产日期范围里的日期不存在。"),
    ({"start_date": "1899-12-31"}, ["start_date"], "排产日期范围超出支持的年份。"),
    ({"start_date": "2026-09-10"}, ["end_date"], "结束日期不能早于开始日期。"),
], ids=["shape", "missing-day", "before-1900", "reversed"])
def test_preflight_date_rejection_points_at_the_start_or_end_date(pf, patch, paths, message):
    from tests.workbench.preflight_support import snapshot

    before = snapshot(pf.conn)
    response = pf.post(BASE, json=payload(pf, **patch))
    assert response.status_code == 422, response.get_data(as_text=True)
    error = response.get_json()["error"]
    assert (error["code"], error["message"]) == ("invalid_input", message)
    assert error["fields"] == [{"path": path, "message": message} for path in paths]
    assert snapshot(pf.conn) == before


def test_solve_operation_limit_stops_preflight_and_run_start_by_one_rule(job_case, monkeypatch):
    """选中批次展开后的工序数超过单次求解上限：排产检查和开始排产（授权预览、受理）经同一条规则拒绝，提示指向批次选择。"""
    from types import SimpleNamespace

    from flask import Blueprint, g

    from core.services.workbench.run import preflight as preflight_service
    from web.routes.workbench.preflight import register_preflight_routes
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = job_case
    case.operation(seq=2)
    case.conn.commit()
    dispatched = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: dispatched.append(True))
    bp = Blueprint("solve_limit", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = case.conn

    client = case.app.test_client()
    base = "/api/workbench/v1/scheduling"
    checked = client.post(base + "/preflight", json=case.settings())
    assert checked.status_code == 200, checked.get_json()
    input_ref = checked.get_json()["data"]["input_ref"]
    preview = client.post(base + "/runs/preview", json={"input_ref": input_ref})
    assert preview.status_code == 200, preview.get_json()
    context = preview.get_json()["data"]["write_context"]
    assert context["capabilities"]["scheduling.run"] is True
    # 只把上限调小来代替上万道工序；检查时取得的 input_ref 在开始排产时重新展开，同一条规则照样拦下，
    # 且 R5-OD20 在展开活跃计划范围和装载调度配置之前就短路拦截。
    monkeypatch.setattr(preflight_service, "MAX_SOLVE_OPERATIONS", 1)
    monkeypatch.setattr(
        preflight_service,
        "scope_at_version",
        lambda *_args, **_kwargs: pytest.fail("超过求解上限时不应先展开活跃计划范围"),
    )
    monkeypatch.setattr(
        PreflightFactsView,
        "configuration",
        lambda *_args, **_kwargs: pytest.fail("超过求解上限时不应先装载调度配置"),
    )
    message = "本次排产（含自动带入的在用计划批次）共 2 道工序，超过单次自动排产上限 1 道，排产没有继续。请减少勾选的批次后重新检查。"
    for path, body in (("/preflight", case.settings()), ("/runs/preview", {"input_ref": input_ref}),
                       ("/runs", {"input_ref": input_ref, "write_token": context["write_token"],
                                  "request_key": "run-request-solve-limit"})):
        response = client.post(base + path, json=body)
        assert response.status_code == 422, (path, response.get_json())
        error = response.get_json()["error"]
        assert (error["code"], error["message"]) == ("invalid_input", message)
        assert error["fields"] == [{"path": "batch_refs", "message": message}]
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0


def test_storage_rejection_in_preflight_logs_the_request_ref_shown_to_the_user(pf, monkeypatch, caplog):
    """500 拒绝走共同映射：日志记下的编号就是信封里的编号。"""
    import logging

    from core.models.content import StoredJsonCorrupt
    from core.services.workbench.run.preflight import PreflightService

    def corrupt(service, value, *, material_day, evaluated_at):
        raise StoredJsonCorrupt()

    monkeypatch.setattr(PreflightService, "evaluate_input", corrupt)
    with caplog.at_level(logging.ERROR):
        response = pf.post(BASE, json=payload(pf))
    assert response.status_code == 500, response.get_data(as_text=True)
    error = response.get_json()["error"]
    assert (error["code"], error["fields"]) == ("storage_failure", [])
    record, = [item for item in caplog.records if item.getMessage().startswith("工作台请求失败")]
    assert record.getMessage() == "工作台请求失败 code=storage_failure request_ref=" + error["request_ref"]
    assert isinstance(record.exc_info[1], StoredJsonCorrupt)


def test_continued_check_is_stale_right_after_a_changed_official_version_or_chassis(candidate_case):
    """单批单工序：v1 下留一张没用过的检查票与确认票，另起一轮采用成 v2，旧票的预览与提交即 409 snapshot_stale；
    v2 下再留一张，同版撤出这批后旧票同样即拒。拒绝前只点查回执、运行任务、正式版本与实体引用，不数工序、取指纹、
    读配置或整轮准备。"""
    from core.services.workbench.run.preflight import PREFLIGHT_CHANGED
    from tests.workbench.batch_support import withdraw_batch
    from tests.workbench.test_closed_out_execution_scope import _adopt, _candidate

    case = candidate_case

    def stale_reads(call):
        statements = []
        case.conn.set_trace_callback(statements.append)
        try:
            with pytest.raises(WorkbenchCommandRejected) as stale:
                call()
        finally:
            case.conn.set_trace_callback(None)
        assert (stale.value.code, stale.value.status, str(stale.value)) == ("snapshot_stale", 409, PREFLIGHT_CHANGED)
        return [table for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))
                for table in re.findall(r'\b(?:FROM|JOIN)\s+"?(\w+)"?', sql, re.IGNORECASE)]

    def rejected(ref, token, key):
        preview = stale_reads(lambda: run_service(case.conn).preview(admit_preflight_input_token(ref), now=RUN_NOW))
        accept = stale_reads(lambda: run_service(case.conn).accept(ref, token, key))
        assert preview and accept
        return set(preview) | set(accept)

    _adopt(case, "scope-gate-v1", _candidate(case, "scope-gate-v1", "B1"))
    v1_ref, v1_token = case.intent(case.settings("B1"))
    _adopt(case, "scope-gate-v2", _candidate(case, "scope-gate-v2", "B1"))
    # 拒绝前每条 SELECT 触碰的表只有回执、运行任务和正式版本；不读 BatchOperations、Schedule、ScheduleConfig。
    version = {"WorkbenchCommandReceipts", "WorkbenchRunJobs", "ScheduleHistory"}
    assert rejected(v1_ref, v1_token, "scope-gate-stale-v1") <= version
    v2_ref, v2_token = case.intent(case.settings("B1"))
    withdraw_batch(case.conn, "B1")
    # 同版撤批：另按版本批次减撤出记录核对在用批次的实体引用。
    chassis = {"WorkbenchEntityRefs", "ScheduleVersionBatches", "ScheduleBatchWithdrawals"}
    assert rejected(v2_ref, v2_token, "scope-gate-stale-v2") <= version | chassis
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 2


def test_live_and_archived_preflight_facts_read_only_what_their_source_may(candidate_case):
    """读源状态表：在线事实在读事务里（正常读完之前）拒绝同戳补读；正常退出记下写入标记并封存捕获，未持有的表直接读即拒，
    经 ``captured_tables`` 在写入标记上补读；补读无论正常返回还是中途抛错，退出后捕获与台账都重新封存。第一阶段因业务
    拒绝或意外异常退出时同样封存捕获与台账，且没有写入标记，之后任何补读都拒绝。受理归档的事实没有连接、写入标记和任何
    补读、绑定或物化入口，表都取归档自己的。"""
    import json

    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
    from core.services.workbench.run.preflight_facts import ArchivedPreflightFacts, SelectedBatchMissing
    from tests.workbench.test_closed_out_execution_scope import _adopt, _candidate

    case = candidate_case
    _adopt(case, "read-source-v1", _candidate(case, "read-source-v1", "B1"))
    batch_refs = [case.ref("batch", "B1")]
    capture = ProductionFactsCapture(case.conn)
    with LivePreflightFacts.open(case.conn, capture=capture) as live:
        live.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs))
        live.materialize_preflight()
        with pytest.raises(RuntimeError, match="only once their read transaction"):
            live.read_at_stamp(list)
        assert live.stamp is None and not capture.holds("MachineDowntimes") and not capture.read_seal.sealed
    assert live.stamp is not None and capture.read_seal.sealed and live.ledger.sealed
    with pytest.raises(RuntimeError, match="sealed production facts capture"):
        capture.table("MachineDowntimes")
    downtimes = live.captured_tables(("MachineDowntimes",))["MachineDowntimes"]
    assert downtimes is capture.table("MachineDowntimes") and capture.read_seal.sealed and live.ledger.sealed

    # 补读中途抛错退出：捕获与台账在补读期间解封，退出后照样复封。
    class ReaderBroke(Exception):
        pass

    def broken_reader():
        assert not capture.read_seal.sealed and not live.ledger.sealed
        raise ReaderBroke()

    with pytest.raises(ReaderBroke):
        live.read_at_stamp(broken_reader)
    assert capture.read_seal.sealed and live.ledger.sealed

    # 第一阶段的业务拒绝（所选批次已失效）与意外异常都在读事务里退出：捕获与台账照样封存，没有写入标记。
    for failure in (lambda facts: facts.selected(["no-such-batch-ref"]), lambda facts: 1 / 0):
        rejected = ProductionFactsCapture(case.conn)
        with pytest.raises((SelectedBatchMissing, ZeroDivisionError)):
            with LivePreflightFacts.open(case.conn, capture=rejected) as failed:
                failed.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs))
                failed.materialize_preflight()
                failure(failed)
        assert failed.stamp is None and rejected.read_seal.sealed and failed.ledger.sealed
        with pytest.raises(RuntimeError, match="sealed production facts capture"):
            rejected.table("MachineDowntimes")
        with pytest.raises(RuntimeError, match="only once their read transaction"):
            failed.read_at_stamp(list)

    _candidate(case, "read-source-on-v1", "B1")
    archive = json.loads(case.conn.execute(
        "SELECT conditions_archive_json FROM WorkbenchRunJobs ORDER BY rowid DESC LIMIT 1").fetchone()[0])
    admitted = ArchivedFactsCapture(archive)
    with ArchivedPreflightFacts.open(admitted) as archived:
        for name in ("conn", "stamp", "read_at_stamp", "bind_scope", "materialize_preflight", "materialize_execution",
                     "materialize_ledger_facts", "history_documents"):
            with pytest.raises(AttributeError):
                getattr(archived, name)
        tables = archived.captured_tables(("Batches", "MachineDowntimes"))
        assert tables["Batches"] is admitted.table("Batches") and [row["batch_id"] for row in tables["Batches"]] == ["B1"]
        assert archived.saved_history_documents(1) is admitted.saved_history_documents(1) is not None


def test_unexpected_preflight_failure_logs_the_request_ref_shown_to_the_user(pf, monkeypatch, caplog):
    """排产检查的未预期错误：日志记下的编号就是用户看到的「下方编号」，原始异常留在日志里。"""
    import logging

    from core.services.workbench.run.preflight import PreflightService

    def broken(service, value, *, material_day, evaluated_at):
        raise RuntimeError("preflight evaluation broke")

    monkeypatch.setattr(PreflightService, "evaluate_input", broken)
    with caplog.at_level(logging.ERROR):
        response = pf.post("/api/workbench/v1/scheduling/preflight", json=payload(pf))
    assert response.status_code == 500, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    result = response.get_json()
    error = result["error"]
    assert result["committed"] is False
    assert (error["code"], error["message"]) == ("storage_failure", "排产检查没有完成，没有生成这次排产，也没有改动任何业务数据。"
                                                 "请刷新重试；仍不行请联系维护人员，并告知下方编号。")
    record, = [item for item in caplog.records if item.getMessage().startswith("只读排产前检查失败")]
    assert record.getMessage() == "只读排产前检查失败 request_ref=" + error["request_ref"]
    assert isinstance(record.exc_info[1], RuntimeError)


def test_reviewed_batch_readiness_follows_the_preflight_request_day(pf):
    conn = pf.conn
    conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('RM-DAY','day material','kg')")
    requirement = conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('PF-0000','RM-DAY',10,2,'no',3,0)"
    ).lastrowid
    conn.execute("INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-10-08',8)",
                 (requirement,))
    conn.commit()
    b1_unready = {"batch_ref": ref_for(conn, "B1"), "batch_id": "B1"}
    pf_unready = {"batch_ref": ref_for(conn), "batch_id": "PF-0000"}
    # The remaining 8 arrive on the 8th: PF-0000 is short until midnight and complete from then on;
    # active chassis batch B1 (ready_status='no') is auto-included throughout.
    for moment, expected in (
        (datetime(2026, 10, 7, 23, 59, 59, 900000), [b1_unready, pf_unready]),
        (datetime(2026, 10, 8), [b1_unready]),
    ):
        install_wall_clock(pf.application, lambda moment=moment: moment)
        response = pf.post(BASE, json=payload(pf))
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert sorted(body["data"]["unready_batches"], key=lambda item: item["batch_id"]) == expected
        assert body["data"]["counts"]["unready_batches"] == len(expected)
        assert body["meta"]["as_of"] == moment.isoformat(timespec="seconds")


def _add_m2_o2(case):
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)


def _setup_backdated_unproven_m1_o1(case, *, with_m2_o2=True):
    """建立范围外正定额零时长报工使 M1/O1 在回拨 2026-09-09 起日时进入 unproven 的真实生产基线。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")
    if with_m2_o2:
        _add_m2_o2(case)
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2" if with_m2_o2 else None, operator_id="O2" if with_m2_o2 else None)
    case.conn.commit()
    case.config(auto_assign_enabled="yes")

    def adopt_run(key, *batches, start_date):
        accepted = case.accept(key=key, settings=case.settings(*batches, start_date=start_date))
        result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert result["state"] == "complete", result
        cand_ref = result["candidates"][0]["candidate_ref"]
        outcome = adoption_service(case.conn).adopt(cand_ref, preview(case, cand_ref), key + "-adopt", INTENT)
        return outcome["data"]["official_plan"]["version"]

    v1 = adopt_run("r6-unproven-v1-0001", "B1", "B2", start_date="2026-09-09")
    reported = case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T09:00:00",
        "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 3,
        "effective_processing_hours": 0,
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O1"),
    })
    assert reported["result"] == "committed", reported
    v2 = adopt_run("r6-unproven-v2-0001", "B2", start_date="2026-09-10")
    return b2, v2


def test_backdated_outside_unproven_preset_reduction_cache_and_dependency_propagation(candidate_case, monkeypatch):
    """R6 MAJOR 2 + OD-3：失效预设归约、同快照复用 outside 扫描、前序 unproven 阻断传播后序跳过且清 held。"""
    from core.services.workbench.run import input_execution
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case = candidate_case
    _b2, v2 = _setup_backdated_unproven_m1_o1(case)
    # 1. B5(seq=1 在 M1/O1，seq=2 在 M2/O2) 且把 seq=2 落进 v2 不重排时段：前序被 unproven 阻断后，后序标 skipped 且清 held。
    case.batch("B5")
    b5_1 = case.operation("B5", seq=1, machine_id="M1", operator_id="O1")
    b5_2 = case.operation("B5", seq=2, machine_id="M2", operator_id="O2")
    case.conn.commit()
    v3_acc = case.accept(key="r6-b5-v3-accept-0001", settings=case.settings("B2", "B5", start_date="2026-09-10"))
    v3_res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(v3_acc["run_ref"], admit_claim=nullcontext(True))
    assert v3_res["state"] == "complete", v3_res
    v3_cand = v3_res["candidates"][0]["candidate_ref"]
    adoption_service(case.conn).adopt(v3_cand, adopt_preview(case, v3_cand), "r6-b5-v3-adopt-0001", INTENT)
    assert v2 == 2
    b5_settings = case.settings(
        "B2", "B5", start_date="2026-09-09", end_date="2026-09-15",
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-11T00:00:00"},
    )
    b5_pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        b5_settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    ))
    by_op = {row["sequence"]: row for row in b5_pf["tasks"] if row["batch_id"] == "B5"}
    assert by_op[1]["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in by_op[1]["issues"]}
    assert by_op[2]["status"] == "skipped"
    assert by_op[2]["held"] is None
    assert [item["code"] for item in by_op[2]["issues"]] == ["predecessor_excluded"]
    blocker_codes = {item["code"] for item in b5_pf["blockers"]}
    assert "execution_resource_interval_unknown" in blocker_codes
    assert "operation_blocked" not in blocker_codes
    assert b5_1 != b5_2

    # 2. 撤出 B5 后，O1 停用/离岗后预设 M2/O1 的 B3：失效预设 O1 被归约为 None，自动替补到 M2/O2，预检/受理放行且同快照只扫 1 次 outside。
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B5")
    case.batch("B3")
    b3 = case.operation("B3", machine_id="M2", operator_id="O1")
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.commit()
    scan_calls = []
    real_scan = input_execution.scan_outside_execution

    def counted_scan(*args, **kwargs):
        scan_calls.append(1)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(input_execution, "scan_outside_execution", counted_scan)
    b3_settings = case.settings("B2", "B3", start_date="2026-09-09")
    input_ref = case.preflight(b3_settings)
    scan_calls.clear()
    preview_res = run_service(case.conn).preview(admit_preflight_input_token(input_ref), now=RUN_NOW)
    assert preview_res["write_context"]["blocked_reasons"] == [], preview_res["write_context"]
    assert len(scan_calls) == 1
    b3_acc = case.accept(key="r6-o1-leave-accept-01", settings=b3_settings)
    b3_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(b3_acc["run_ref"], admit_claim=nullcontext(True))
    assert b3_run["state"] == "complete", b3_run
    b3_assigned = case.conn.execute(
        "SELECT machine_id, operator_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?",
        (b3_run["candidates"][0]["candidate_ref"], b3),
    ).fetchone()
    assert tuple(b3_assigned) == ("M2", "O2")

    # 3. M2 停用且 O2 仅可替补至 unproven M1：预设 M2/O2 的 B4 预检与受理一致阻断且不误报 operation_blocked。
    case.batch("B4")
    case.operation("B4", machine_id="M2", operator_id="O2")
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M2'")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    case.conn.commit()
    b4_settings = case.settings("B4", start_date="2026-09-09")
    b4_pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        b4_settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    ))
    b4_task = next(row for row in b4_pf["tasks"] if row["batch_id"] == "B4")
    assert b4_task["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in b4_task["issues"]}
    b4_blocker_codes = {item["code"] for item in b4_pf["blockers"]}
    assert "execution_resource_interval_unknown" in b4_blocker_codes
    assert "operation_blocked" not in b4_blocker_codes
    b4_preview = run_service(case.conn).preview(admit_preflight_input_token(case.preflight(b4_settings)), now=RUN_NOW)
    assert "execution_resource_interval_unknown" in {
        item["code"] for item in b4_preview["write_context"]["blocked_reasons"]
    }
    assert "operation_blocked" not in {
        item["code"] for item in b4_preview["write_context"]["blocked_reasons"]
    }


def test_backdated_unproven_soft_baseline_fill_marks_card_a_infeasible_and_runs_b_c(candidate_case):
    """R2-A1：无预设工序先由 M1/O1 自动排出原槽并采用，随后新增可用 M2/O2 并回拨排产，预检放行、A 记冲突、B 用 M2/O2 排出且可采用。"""
    from core.models.enums import RunCandidateStrategyRole
    from core.services.workbench.run.decision import load_run_decision_summary
    from core.services.workbench.run.decision_source import admit_decision_query
    from core.services.workbench.run.input_execution import UNPROVEN_RESOURCE_MESSAGE
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_decision_support import read_view

    case = candidate_case
    b2, v2 = _setup_backdated_unproven_m1_o1(case, with_m2_o2=False)
    archived_slot = case.conn.execute(
        "SELECT machine_id, operator_id FROM Schedule WHERE version=? AND op_id=?",
        (v2, b2),
    ).fetchone()
    assert tuple(archived_slot) == ("M1", "O1")

    _add_m2_o2(case)
    case.conn.commit()

    settings = case.settings("B2", start_date="2026-09-09", end_date="2026-09-15")
    pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    ))
    assert pf["blockers"] == [], pf["blockers"]
    b2_task = next(row for row in pf["tasks"] if row["batch_id"] == "B2")
    assert b2_task["status"] == "auto_assign_required"

    preview_res = run_service(case.conn).preview(admit_preflight_input_token(case.preflight(settings)), now=RUN_NOW)
    assert preview_res["write_context"]["blocked_reasons"] == [], preview_res["write_context"]

    accepted = case.accept(key="r2-a1-soft-unproven-0001", settings=settings)
    run_res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_res["state"] == "complete", run_res

    summary, _ = read_view(load_run_decision_summary,
        case.conn,
        accepted["run_ref"],
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(),
    )
    roles = [cand["strategy_role"] for cand in summary["candidates"]]
    assert RunCandidateStrategyRole.INSERT_ONLY.value not in roles
    assert RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value in roles
    assert RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value in roles

    sc = summary["selection_basis"]["strategy_cards"]
    assert sc["insert_only"]["available"] is False
    b2_conflicts = [
        item for item in sc["insert_only"]["conflicts"]
        if item["operation_ref"] == b2_task["operation_ref"]
    ]
    assert len(b2_conflicts) == 1, sc["insert_only"]["conflicts"]
    assert b2_conflicts[0]["code"] == "execution_resource_interval_unknown"
    assert b2_conflicts[0]["batch_id"] == "B2"
    assert b2_conflicts[0]["message"] == UNPROVEN_RESOURCE_MESSAGE
    assert sc["rush_minimal_shift"]["cut_status"] == "no_rush_recomputed"

    card_b = next(
        cand for cand in summary["candidates"]
        if cand["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    b2_assigned = case.conn.execute(
        "SELECT machine_id, operator_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?",
        (card_b["candidate_ref"], b2),
    ).fetchone()
    assert tuple(b2_assigned) == ("M2", "O2")

    adopted = adoption_service(case.conn).adopt(
        card_b["candidate_ref"], adopt_preview(case, card_b["candidate_ref"]), "r2-a1-soft-adopt-0001", INTENT
    )
    assert adopted["result"] == "committed", adopted


def test_backdated_unproven_blocks_point_work_across_preflight_admission_solver_adoption_and_trial(candidate_case):
    """Q1 统一口径：范围外 unproven 资源对真零工时点事件在预检、受理、候选采用、试调四处一致阻断。"""
    from dataclasses import replace

    from core.models.schedule_arrangement import arrangement_row
    from core.models.workbench_run_adoption import CandidateAdoptionBlocked
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.candidate_adoption_constraints import validate_adoption_constraints
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_compute_support import prepare_run_input
    from tests.workbench.trial_support import changed as trial_changed
    from tests.workbench.trial_support import create as trial_create

    case = candidate_case
    _setup_backdated_unproven_m1_o1(case)
    case.batch("B_PT_BAD")
    case.operation("B_PT_BAD", setup_us=0, unit_us=0, machine_id="M1", operator_id="O1")
    case.batch("B_PT_OK")
    pt_ok = case.operation("B_PT_OK", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()

    # 1. 预检 + 2. 受理预览：指派给 unproven M1/O1 的真零工时点事件一致阻断。
    bad_settings = case.settings("B2", "B_PT_BAD", start_date="2026-09-09")
    bad_pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        bad_settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    ))
    bad_task = next(row for row in bad_pf["tasks"] if row["batch_id"] == "B_PT_BAD")
    assert bad_task["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in bad_task["issues"]}
    assert "operation_blocked" not in {item["code"] for item in bad_pf["blockers"]}
    bad_preview = run_service(case.conn).preview(admit_preflight_input_token(case.preflight(bad_settings)), now=RUN_NOW)
    assert "execution_resource_interval_unknown" in {
        item["code"] for item in bad_preview["write_context"]["blocked_reasons"]
    }

    # 3. 候选采用 + 4. 试调：先在 M2/O2 生成合法点事件候选，改指派到 M1/O1 在采用复核与试调中一致阻断。
    ok_settings = case.settings("B2", "B_PT_OK", start_date="2026-09-09")
    ok_acc = case.accept(key="r6-pt-ok-accept-0001", settings=ok_settings)
    ok_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(ok_acc["run_ref"], admit_claim=nullcontext(True))
    assert ok_run["state"] == "complete", ok_run
    ok_cand = ok_run["candidates"][0]["candidate_ref"]
    ok_business = prepare_run_input(case.conn, ok_settings, case.projections("B2", "B_PT_OK", start_date="2026-09-09"))
    rows = [arrangement_row(task) for task in CandidateStore(case.conn).tasks(ok_cand)]
    pt_row = next(row for row in rows if row.op_id == pt_ok)
    assert pt_row.start_time == pt_row.end_time
    moved_rows = [
        replace(row, machine_id="M1", operator_id="O1") if row.op_id == pt_ok else row
        for row in rows
    ]
    with pytest.raises(CandidateAdoptionBlocked) as adopt_err:
        validate_adoption_constraints(ok_business, moved_rows)
    assert adopt_err.value.code == "execution_resource_interval_unknown"

    draft = trial_create(case, {"base": {"candidate_ref": ok_cand}}, key="r6-pt-trial-create-01")
    pt_index = next(idx for idx, task in enumerate(draft["tasks"]) if task["batch_id"] == "B_PT_OK")
    moved = trial_changed(
        case, draft, start=draft["tasks"][pt_index]["start"], machine="M1", operator="O1",
        task=pt_index, key="r6-pt-trial-move-001",
    )
    assert "execution_resource_interval_unknown" in {item["code"] for item in moved["validation"]["issues"]}


def test_deferred_piece_batch_keeps_ordinary_batch_dispatch_mode_and_predecessors(candidate_case):
    """Q2：整批待料的分件批次未进入参排范围时，不把同选普通批次的 batch_order/off 强制切为 sgs。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.piece_adoption_support import split
    from tests.workbench.run_compute_support import prepare_run_input

    case = candidate_case
    piece_ops = split(case)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    case.config(dispatch_mode="batch_order", graph_analysis_mode="off")

    shared_op_id = piece_ops[None, 10]
    shared_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(shared_op_id),),
    ).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        b1_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": case.ref("material", "STEEL"),
                "required_quantity": 3,
                "available_quantity": 0,
                "operation_ref": shared_op_ref,
                "arrivals": [],
            }],
        }))

    settings = case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage")
    business = prepare_run_input(case.conn, settings, case.projections("B1", "B2", start_date="2026-09-09"))
    assert business.piece_scope is not None
    assert sorted(business.presets) == [b2]
    assert business.config.dispatch_mode == "batch_order"
    assert business.config.graph_analysis_mode == "off"

    accepted = case.accept(key="r6-q2-deferred-piece", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "partial", run
    scheduled_ops = [
        row[0]
        for row in case.conn.execute(
            "SELECT op_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (run["candidates"][0]["candidate_ref"],),
        )
    ]
    assert scheduled_ops == [b2]


def test_admission_reuses_the_preflight_selection_and_piece_scope(candidate_case, monkeypatch):
    """排产检查筛出的批次、工序与整份分件前后关系交给受理：受理不再筛批次、不再建分件前后关系；同选普通批次时，
    检查按批交出的整份范围与按所选范围单独筛一次的结果相同。"""
    from core.models.workbench_preflight import admit_preflight_input
    from core.services.workbench.run import input as business_input
    from core.services.workbench.run.input import select_scope
    from core.services.workbench.run.input_admission import prepare_candidate_admission
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.piece_adoption_support import split

    case = candidate_case
    split(case)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    run_input = admit_preflight_input(case.settings("B1", "B2", start_date="2026-09-09"))
    reads = []
    prepared = PreflightService(case.conn).evaluate_input(
        run_input.settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    )
    assert not prepared.blockers, prepared.blockers
    expected = select_scope(prepared.preflight_facts, run_input.settings["batch_refs"])
    with monkeypatch.context() as patch:
        selected = PreflightFactsView.selected

        def counted(self, refs):
            reads.append("selected")
            return selected(self, refs)

        def rebuilt(*_args):
            raise AssertionError("admission must reuse the preflight's piece scope")

        patch.setattr(PreflightFactsView, "selected", counted)
        patch.setattr(business_input, "build_piece_adoption_scope", rebuilt)
        admission = prepare_candidate_admission(prepared=prepared)
    assert admission.issues == (), admission.issues
    assert reads == []
    assert expected.piece_scope is not None
    assert prepared.selection.piece_scope == expected.piece_scope
    business = admission.business_input
    assert business.piece_scope is prepared.selection.piece_scope
    assert business.topology.predecessor_ids_by_op_id[b2] == ()


def test_reachable_operation_field_gaps_block_by_canonical_classification(candidate_case):
    """R9 OD-1：公开入口可达的工序字段缺口按规范阻断分类。"""
    from core.services.workbench.run.preflight import PreflightService

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Outsourcing','external');
        INSERT INTO Suppliers(supplier_id,name,status) VALUES ('S_OFF','Stopped Supplier','inactive');
        INSERT INTO Machines(machine_id,name,status) VALUES ('M3','Mill-3','active');
        INSERT INTO Operators(operator_id,name,status) VALUES ('O3','Op-3','active');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T2');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O3','M3');
    """)
    case.batch("B2", ready_date="2026-09-09")
    case.operation(
        "B2",
        seq=1,
        op_type_id="EXT",
        op_type_name="Outsourcing",
        source="external",
        machine_id=None,
        operator_id=None,
        supplier_id="S_OFF",
        ext_us=2 * DAY_US,
    )
    case.conn.commit()

    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2", start_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=RUN_NOW,
    ))
    b2_op = next(item for item in data["tasks"] if item["batch_id"] == "B2")
    assert b2_op["status"] == "blocked"
    assert "supplier_missing" in {item["code"] for item in b2_op["issues"]}
    blocker_codes = {item["code"] for item in data["blockers"]}
    assert "operation_blocked" in blocker_codes


def test_preflight_and_admission_block_held_arrangement_overlapping_actual_occupancies(candidate_case, monkeypatch):
    """R9 MAJOR 2 & OD-7a/7b：不重排保留安排撞上所选执行种子（含多段第 2 段换机）或范围外实占时，
    预检与受理均以 locked_execution_resource_overlap 直接阻断；单次受理预览 closeout_scope 与
    已完工工序 ledger_fact_changes 均只计算一次。"""
    from core.services.scheduler.execution import execution_ledger_guard
    from core.services.workbench.facts import plan_closeout
    from core.services.workbench.run import preflight as preflight_module
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
    from tests.workbench.run_jobs_support import RUN_NOW
    from tests.workbench.run_jobs_support import service as run_service

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2")
    case.batch("B3")
    b3 = case.operation("B3", seq=1, machine_id="M1", operator_id="O1")
    case.conn.commit()

    # v1 排入 B1(M1/O1)、B2(M2/O2)、B3(M1/O1)。
    v1_settings = case.settings("B1", "B2", "B3", start_date="2026-09-09")
    v1_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r9-m2-held-overlap-v1", settings=v1_settings)["run_ref"], admit_claim=nullcontext(True)
    )
    assert v1_run["state"] == "complete", v1_run
    v1_cand = v1_run["candidates"][0]["candidate_ref"]
    v1_adopted = candidate_adoption(case.conn).adopt(
        v1_cand, adopt_preview(case, v1_cand), "r9-m2-held-overlap-adopt-v1", INTENT
    )
    v1 = v1_adopted["data"]["official_plan"]["version"]
    b2_start, b2_end = case.conn.execute(
        "SELECT start_time, end_time FROM Schedule WHERE version=? AND op_id=?", (v1, b2)
    ).fetchone()
    b2_start_dt = datetime.fromisoformat(b2_start)
    b2_end_dt = datetime.fromisoformat(b2_end)
    mid_dt = b2_start_dt + (b2_end_dt - b2_start_dt) / 2

    # 1. B1 实际两段完工：第 1 段在 M1/O1，第 2 段换到 M2/O2 且刚好压在 B2 的原计划时段上。
    assert case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start=b2_start_dt.isoformat(timespec="seconds"),
            actual_end=mid_dt.isoformat(timespec="seconds"),
            effective_processing_hours=(mid_dt - b2_start_dt).total_seconds() / 3600,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )["result"] == "committed"
    assert case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            2,
            actual_start=mid_dt.isoformat(timespec="seconds"),
            actual_end=b2_end_dt.isoformat(timespec="seconds"),
            effective_processing_hours=(b2_end_dt - mid_dt).total_seconds() / 3600,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["result"] == "committed"

    # 设不重排时段保留 B2：勾选 B1 + B2 + B3（撞所选多段种子第 2 段），预检与受理都必须拦下。
    hold_settings = case.settings(
        "B1",
        "B2",
        "B3",
        start_date="2026-09-09",
        end_date="2026-09-15",
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"},
    )
    pf_selected = PreflightService(case.conn).evaluate_input(
        hold_settings, material_day="2026-09-09", evaluated_at=RUN_NOW
    )
    overlap_blockers = [
        item for item in pf_selected.blockers if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(overlap_blockers) == 1, pf_selected.blockers
    assert overlap_blockers[0]["batch_id"] == "B2"
    assert "disposition_target" not in overlap_blockers[0], overlap_blockers[0]

    # 同步核验 OD-7a / OD-7b：单次受理预览中 closeout_scope 与已完工 B1 的 ledger_fact_changes 均仅调用一次。
    input_ref = case.preflight(hold_settings)
    closeout_calls = []
    orig_preflight_closeout = preflight_module.closeout_scope
    orig_plan_closeout = plan_closeout.closeout_scope

    def count_closeout(*args, **kwargs):
        closeout_calls.append(1)
        return orig_plan_closeout(*args, **kwargs)

    fact_change_calls = []
    orig_ledger_fact_changes = execution_ledger_guard.ledger_fact_changes

    def count_fact_changes(projection, *args, **kwargs):
        fact_change_calls.append(projection.operation_ref)
        return orig_ledger_fact_changes(projection, *args, **kwargs)

    monkeypatch.setattr(preflight_module, "closeout_scope", count_closeout)
    monkeypatch.setattr(plan_closeout, "closeout_scope", count_closeout)
    monkeypatch.setattr(execution_ledger_guard, "ledger_fact_changes", count_fact_changes)

    adm_preview = run_service(case.conn).preview(admit_preflight_input_token(input_ref), now=RUN_NOW)
    assert adm_preview["write_context"]["capabilities"]["scheduling.run"] is False
    assert "locked_execution_resource_overlap" in {
        item["code"] for item in adm_preview["write_context"]["blocked_reasons"]
    }
    assert len(closeout_calls) == 1, f"closeout_scope called {len(closeout_calls)} times"
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(case.op_id),),
    ).fetchone()[0]
    assert fact_change_calls.count(b1_ref) == 1, fact_change_calls
    monkeypatch.setattr(preflight_module, "closeout_scope", orig_preflight_closeout)

    # 2. 不勾选 B1、只勾选 B2 + B3（B1 作为范围外实占）：预检同样精准拦截 B2 撞范围外实占。
    hold_outside = case.settings(
        "B2",
        "B3",
        start_date="2026-09-09",
        end_date="2026-09-15",
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"},
    )
    pf_outside = PreflightService(case.conn).evaluate_input(
        hold_outside, material_day="2026-09-09", evaluated_at=RUN_NOW
    )
    outside_overlaps = [
        item for item in pf_outside.blockers if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(outside_overlaps) == 1, pf_outside.blockers
    assert outside_overlaps[0]["batch_id"] == "B2"
    assert "disposition_target" not in outside_overlaps[0], outside_overlaps[0]

    # 3. 取消不重排时段后，B2 可重排避开实占，预检不再报 locked_execution_resource_overlap。
    no_hold = case.settings("B1", "B2", "B3", start_date="2026-09-09", end_date="2026-09-15", hold_window=None)
    pf_clear = PreflightService(case.conn).evaluate_input(
        no_hold, material_day="2026-09-09", evaluated_at=RUN_NOW
    )
    assert not pf_clear.blockers, pf_clear.blockers
    assert b3 > 0


def test_preflight_operation_blocked_carries_operation_code_and_ref(job_case):
    """工序级阻断原因（operation_blocked）同时携带唯一业务键 operation_code 与命令身份 operation_ref。"""
    from tests.workbench.preflight_support import create_app

    case = job_case
    case.batch("B3", quantity=2, due_date="2026-09-20")
    case.operation("B3", seq=1, op_code="B3-10", machine_id="M1", operator_id="O1", unit_us=None, setup_us=None)
    case.conn.commit()
    client = create_app(case.conn).test_client()
    gap_res = client.post(BASE, json=case.settings("B3"))
    assert gap_res.status_code == 200, gap_res.get_data(as_text=True)
    pf_gap = gap_res.get_json()["data"]
    op_blockers = [item for item in pf_gap["blockers"] if item["code"] == "operation_blocked"]
    assert len(op_blockers) == 1
    assert op_blockers[0]["operation_code"] == "B3-10"
    assert op_blockers[0]["operation_ref"] == pf_gap["tasks"][0]["operation_ref"]


def test_preflight_blocks_an_operation_whose_total_work_overruns_the_limit(job_case):
    """批次里一道自制工序的换型 + 单件 × 数量超出 250000 小时：排产检查按工序列出超出范围，阻断原因携带工序与批次身份，
    整次检查照常返回。"""
    from tests.workbench.preflight_support import create_app

    case = job_case
    case.batch("B3", quantity=2, due_date="2026-09-20")
    case.operation("B3", seq=1, op_code="B3-10", machine_id="M1", operator_id="O1", setup_us=0, unit_us=200_000 * HOUR_US)
    case.conn.commit()
    response = create_app(case.conn).test_client().post(BASE, json=case.settings("B3"))
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    [task] = data["tasks"]
    assert (task["status"], [(item["code"], item["message"]) for item in task["issues"]]) == ("blocked", [
        ("hours_exceeded", "换型工时 + 单件工时 × 数量（2 件）超过 250000 小时，排产算不了这道工序。"
         "请到批次管理核对这道工序的工时或批次数量。"),
        ("operation_blocked", "这道工序有资料没填或超出范围。请按下面的明细核对补齐后重新检查。")])
    [blocker] = [item for item in data["blockers"] if item["code"] == "operation_blocked"]
    assert (blocker["operation_ref"], blocker["operation_code"], blocker["batch_ref"]) == (
        task["operation_ref"], "B3-10", task["batch_ref"])


def test_invalid_material_stage_binding_blocks_preflight_and_input_preserving_protected_ops(candidate_case):
    """MAJOR-1：开启齐套检查时，跨批用料绑定阻断整次预检与 prepare_business_input（混入正常批同样阻断），且保留已报工保护标记。"""
    from core.models.workbench_preflight import admit_preflight_input
    from core.models.workbench_run_compute import CandidateRunInputError
    from core.services.execution.ledger_reader import project_loaded_fact_map
    from core.services.workbench.facts.production_capture import resolve_active_scope
    from core.services.workbench.run.input import prepare_business_input, select_scope
    from core.services.workbench.run.jobs_facts import materialize_closure
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    op_b1_2 = case.operation("B1", seq=2, op_code="B1-20", machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2 = case.operation("B2", seq=1, op_code="B2-10", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.commit()
    # 先对 B1 第一道工序报工开工，验证已报工工序保持 protected，未开工工序置 blocked。
    accepted = case.accept(key="r7-major1-v1-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = finished["candidates"][0]["candidate_ref"]
    v1 = adoption_service(case.conn).adopt(
        cand_ref, adopt_preview(case, cand_ref), "r7-major1-adopt-01", INTENT
    )["data"]["official_plan"]["version"]
    reported = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert reported["result"] == "committed", reported

    # 给未复核且 ready_status='yes' 的 B1 插入指向外批 B2 工序的坏 BatchMaterialStages 绑定。
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT-M1','测试料','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) VALUES ('B1','MAT-M1',3,3,'yes')"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op_b2),
    )
    case.conn.commit()

    # 1. ready_check=True，混入正常批 B2：预检整次阻断，B1 进入 unready，B1-10 保持 protected，B1-20 置 blocked。
    checked_settings = case.settings("B1", "B2", ready_check=True, material_strategy="stage")
    pf_data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        checked_settings, material_day="2026-09-09", evaluated_at=RUN_NOW
    ))
    stage_blockers = [item for item in pf_data["blockers"] if item["code"] == "material_stage_invalid"]
    assert len(stage_blockers) == 1, pf_data["blockers"]
    assert stage_blockers[0]["batch_id"] == "B1"
    assert stage_blockers[0]["batch_ref"] == case.ref("batch", "B1")
    assert any(item["batch_id"] == "B1" for item in pf_data["unready_batches"])
    b1_tasks = {row["sequence"]: row for row in pf_data["tasks"] if row["batch_id"] == "B1"}
    assert b1_tasks[1]["status"] == "protected"
    assert b1_tasks[2]["status"] == "blocked"
    assert any(item["code"] == "material_stage_invalid" for item in b1_tasks[2]["issues"])

    # 2. prepare_business_input 同样以 material_stage_invalid 拒绝整次排产受理（混入正常批 B2 仍阻断）。
    with LivePreflightFacts.open(case.conn) as facts:
        scope = facts.bind_scope(resolve_active_scope(case.conn, batch_refs=checked_settings["batch_refs"]))
        selection = select_scope(facts, checked_settings["batch_refs"])
        closure = project_loaded_fact_map(materialize_closure(facts, {"B1": [case.op_id, op_b1_2], "B2": [op_b2]}))
        facts.bind_execution(closure)
        with pytest.raises(CandidateRunInputError) as rejected:
            prepare_business_input(
                admit_preflight_input(checked_settings), closure, facts=facts, selection=selection,
                evaluated_at=RUN_NOW, baseline_version=scope.latest_version,
            )
    assert rejected.value.reason == "material_stage_invalid"
    assert rejected.value.issues[0]["batch_id"] == "B1"

    # 3. ready_check=False 时不阻断（不报 material_stage_invalid）。
    unchecked_settings = case.settings("B1", "B2", ready_check=False, material_strategy="strict")
    pf_unchecked = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        unchecked_settings, material_day="2026-09-09", evaluated_at=RUN_NOW
    ))
    assert not any(item["code"] == "material_stage_invalid" for item in pf_unchecked["blockers"])
    assert any(item["batch_id"] == "B1" for item in pf_unchecked["unready_batches"])


def test_same_request_admission_reuses_ready_date_verdict_and_rejects_invalid_protected_batch(candidate_case, monkeypatch):
    """OD-08：同次预检→受理复用 PreparedPreflight.ready_date_invalid_by_batch（只交齐套日无效结论），且真实已报工受保护批次
    的非法齐套日仍被受理拒绝。"""
    from core.services.workbench.facts import run_input_rows
    from core.services.workbench.run import input as input_mod
    from core.services.workbench.run import preflight as preflight_mod
    from core.services.workbench.run.input_admission import prepare_candidate_admission
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2", quantity=2, due_date="2026-09-20", ready_date="2026-09-10")
    case.operation("B2", seq=1, op_code="B2-10", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.commit()

    # 先对 B1 排产采用并登记真实完工报工，使其真正成为已报工受保护批次（完工时间晚于排产起日 00:00，未结案退出）。
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-15")
    accepted = case.accept(key="od08-protected-v1-0001", settings=settings)
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = finished["candidates"][0]["candidate_ref"]
    v1 = adoption_service(case.conn).adopt(
        cand_ref, adopt_preview(case, cand_ref), "od08-protected-adopt-01", INTENT
    )["data"]["official_plan"]["version"]
    reported = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert reported["result"] == "committed", reported

    calls = []
    original = run_input_rows.batch_ready_date

    def counted_ready_date(row):
        calls.append(row["batch_id"])
        return original(row)

    monkeypatch.setattr(run_input_rows, "batch_ready_date", counted_ready_date)
    monkeypatch.setattr(preflight_mod, "batch_ready_date", counted_ready_date)
    monkeypatch.setattr(input_mod, "batch_ready_date", counted_ready_date)

    # 1. 合法齐套日：已报工受保护批次 B1 + 正常可排批次 B2 预检通过，同次受理零二次解析并复用齐套日。
    prepared = preflight_mod.PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=RUN_NOW
    )
    assert not prepared.blockers
    statuses = {row["batch_id"]: row["status"] for row in project_preflight_public_data(prepared)["tasks"]}
    assert statuses == {"B1": "protected", "B2": "eligible"}
    assert prepared.ready_date_invalid_by_batch == {"B1": False, "B2": False}
    admission = prepare_candidate_admission(prepared=prepared)
    assert admission.issues == () and admission.business_input is not None
    assert admission.business_input.batches["B1"].ready_date == "2026-09-09"
    assert admission.business_input.batches["B2"].ready_date == "2026-09-10"
    assert len(calls) == 2 and set(calls) == {"B1", "B2"}

    # 2. 非法齐套日挂在真实已报工受保护批次 B1 上：预检因 B1 受保护跳过行级阻断，同次受理复用无效结论真实拒收。
    calls.clear()
    case.conn.execute("UPDATE Batches SET ready_date='not-a-date' WHERE batch_id='B1'")
    case.conn.commit()
    prepared_bad = preflight_mod.PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=RUN_NOW
    )
    assert not prepared_bad.blockers
    statuses_bad = {row["batch_id"]: row["status"] for row in project_preflight_public_data(prepared_bad)["tasks"]}
    assert statuses_bad == {"B1": "protected", "B2": "eligible"}
    assert prepared_bad.ready_date_invalid_by_batch == {"B1": True, "B2": False}
    admission_bad = prepare_candidate_admission(prepared=prepared_bad)
    assert len(calls) == 2 and set(calls) == {"B1", "B2"}
    assert admission_bad.business_input is None
    assert [item["code"] for item in admission_bad.issues] == ["invalid_batch_date"]


def test_preflight_rejects_duplicate_json_keys_and_invalid_body(pf):
    duplicate_body = (
        '{"batch_refs":["' + ref_for(pf.conn) + '"],'
        '"start_date":"2026-09-09","start_date":"2026-09-10",'
        '"end_date":"2026-09-10","objective":"min_overdue","missing_resource_policy":"block"}'
    )
    for label, kwargs in (
        ("duplicate-keys", {"data": duplicate_body, "content_type": "application/json"}),
        ("malformed-json", {"data": "{bad", "content_type": "application/json"}),
        ("non-object-json", {"data": "[1, 2]", "content_type": "application/json"}),
        ("non-json-body", {"data": "plain-text", "content_type": "text/plain"}),
        ("query-args", {"query_string": {"extra": "1"}, "json": payload(pf)}),
    ):
        resp = pf.post(BASE, **kwargs)
        assert resp.status_code == 400, (label, resp.get_data(as_text=True))
        assert resp.get_json()["error"]["code"] == "invalid_input", label


def test_quoted_padded_op_type_name_passes_preflight_and_runs_preview(job_case):
    """MAJOR-1：工艺路线用引号保留首尾空格的工序展示名（10: " A "）经建批同步与分配设备人员后，预检 eligible 且 runs/preview 签发写票。"""
    from types import SimpleNamespace

    from flask import Blueprint, g

    from tests.workbench.process_commands_support import op_ref as template_op_ref
    from tests.workbench.process_commands_support import run_stage
    from tests.workbench.process_query_support import ref_for as entity_ref_for
    from web.routes.workbench.batches import register_batch_routes
    from web.routes.workbench.preflight import register_preflight_routes
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = job_case
    conn = case.conn
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: None)
    bp = Blueprint("padded_op_name_jobs", __name__)
    register_batch_routes(bp)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = conn

    client = case.app.test_client()

    conn.execute("INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES ('PROC-001', '轴套', NULL, 'no')")
    conn.commit()
    assert run_stage(
        conn,
        "route_confirm",
        {"route": {"mode": "text", "route_raw": '10: " A "'}, "discard_group_refs": []},
        key="major1-route-padded",
    )["result"] == "committed"
    tmpl_ref = template_op_ref(conn, 10, "PROC-001")
    assert run_stage(
        conn,
        "source_confirm",
        {
            "operations": [
                {
                    "ref": tmpl_ref,
                    "source": "internal",
                    "op_type_ref": entity_ref_for(conn, "op_type", "T1"),
                    "supplier_ref": None,
                }
            ],
            "discard_group_refs": [],
        },
        key="major1-source-padded",
    )["result"] == "committed"
    assert run_stage(
        conn,
        "hours_confirm",
        {
            "operations": [{"ref": tmpl_ref, "setup_hours": 0.5, "unit_hours": 0.25}],
            "groups": [],
        },
        key="major1-hours-padded",
    )["result"] == "committed"

    batch_base = "/api/workbench/v1/entities/batch"
    listing = client.get(batch_base)
    assert listing.status_code == 200, listing.get_json()
    create_token = listing.get_json()["data"]["create_context"]["write_token"]
    created = client.post(
        batch_base + "/create",
        json={
            "request_key": "major1-batch-create",
            "write_token": create_token,
            "input": {
                "business_code": "PF-PAD",
                "part_ref": entity_ref_for(conn, "part", "PROC-001"),
                "fields": {
                    "quantity": 3,
                    "priority": "normal",
                    "ready_status": "yes",
                    "due_date": "2026-09-10",
                    "ready_date": None,
                    "remark": "",
                },
            },
        },
    )
    assert created.status_code == 200 and created.get_json()["result"] == "committed", created.get_json()
    batch_ref = created.get_json()["data"]["entity_ref"]

    # 零件工艺已齐，建批同一笔命令就按工艺生成了工序，直接给这道工序指定设备和人员。
    detail = client.get(f"{batch_base}/{batch_ref}").get_json()["data"]
    batch_op_ref = detail["operations"][0]["ref"]
    assigned = client.post(
        f"{batch_base}/{batch_ref}/operation_update",
        json={
            "request_key": "major1-op-assign",
            "write_token": detail["write_context"]["write_token"],
            "input": {
                "operation_ref": batch_op_ref,
                "fields": {
                    "machine_ref": entity_ref_for(conn, "machine", "M1"),
                    "operator_ref": entity_ref_for(conn, "operator", "O1"),
                },
            },
        },
    )
    assert assigned.status_code == 200 and assigned.get_json()["result"] == "committed", assigned.get_json()
    raw_op = dict(conn.execute("SELECT * FROM BatchOperations WHERE batch_id='PF-PAD'").fetchone())
    assert raw_op["op_type_name"] == " A "

    pf_resp = client.post(BASE, json=case.settings("PF-PAD", missing_resource_policy="exclude"))
    assert pf_resp.status_code == 200, pf_resp.get_json()
    pf_data = pf_resp.get_json()["data"]
    assert pf_data["blockers"] == []
    assert [row["status"] for row in pf_data["tasks"]] == ["eligible"]

    preview_resp = client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": pf_data["input_ref"]})
    assert preview_resp.status_code == 200, preview_resp.get_json()
    write_ctx = preview_resp.get_json()["data"]["write_context"]
    assert write_ctx["capabilities"]["scheduling.run"] is True
    assert write_ctx["blocked_reasons"] == []
    assert isinstance(write_ctx["write_token"], str) and write_ctx["write_token"]


def test_preflight_hold_window_admits_subsecond_precision_and_rejects_minute_only(job_case):
    from tests.workbench.preflight_support import create_app
    from web.routes.workbench.preflight import admit_preflight_input_token

    app = create_app(job_case.conn)
    client = app.test_client()
    expected_hold = {"start": "2026-09-09T08:00:00.123456", "end": "2026-09-09T09:00:00.500000"}
    from core.models.workbench_preflight import admit_preflight_input, check_stored_input

    admitted_in = admit_preflight_input(job_case.settings(hold_window=expected_hold))
    norm_in, spec_in = admitted_in.settings, admitted_in.hold_spec
    assert norm_in["hold_window"] == expected_hold
    assert spec_in.mode == "explicit" and spec_in.bounds is not None
    stored_payload = dict(norm_in, search_depth_tier="fast")
    checked = check_stored_input(stored_payload)
    assert checked.hold_spec == spec_in
    assert checked.dates.start == datetime(2026, 9, 9)
    ok = client.post(BASE, json=job_case.settings(hold_window=expected_hold))
    assert ok.status_code == 200, ok.get_json()
    data = ok.get_json()["data"]
    assert data["normalized_input"]["hold_window"] == expected_hold
    assert data["effective_config"]["hold_window"] == expected_hold
    assert data["effective_config"]["hold_window_source"] == "explicit"
    with app.app_context():
        admitted = admit_preflight_input_token(data["input_ref"])
    assert admitted.run_input.hold_spec.mode == "explicit" and admitted.run_input.hold_spec.bounds is not None

    for bad_hold in (
        {"start": "2026-09-09T08:00", "end": "2026-09-09T09:00:00"},
        {"start": "2026-09-09 08:00:00", "end": "2026-09-09T09:00:00"},
        {"start": "2026-09-09T08:00:00.5", "end": "2026-09-09T09:00:00"},
        {"start": "2026-09-09T08:00:00.000000", "end": "2026-09-09T09:00:00"},
    ):
        rejected = client.post(BASE, json=job_case.settings(hold_window=bad_hold))
        assert rejected.status_code == 422, (bad_hold, rejected.get_json())
        err = rejected.get_json()["error"]
        assert err["code"] == "invalid_input" and "精确到分" not in err["message"]


def test_preflight_continuation_returns_409_snapshot_stale_when_selected_batch_deleted_or_rebuilt(candidate_case):
    """#15: 首次无票检查缺批仍回 404 entity_not_found；签票后所选未入版批次被删或同号重建，
    续票预览与持原写票受理统一回 409 snapshot_stale 且零创建运行；同键回执重放与无关 404 保持原契约。"""
    from types import SimpleNamespace

    from flask import Blueprint, g

    from tests.workbench.process_commands_support import op_ref as template_op_ref
    from tests.workbench.process_commands_support import run_stage
    from tests.workbench.process_query_support import ref_for as entity_ref_for
    from web.routes.workbench.batches import register_batch_routes
    from web.routes.workbench.preflight import register_preflight_routes
    from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

    case = candidate_case
    conn = case.conn
    dispatched = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: dispatched.append(True))
    bp = Blueprint("preflight_deleted_batch_r15", __name__)
    register_batch_routes(bp)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = conn

    client = case.app.test_client()
    batch_base = "/api/workbench/v1/entities/batch"
    sched_base = "/api/workbench/v1/scheduling"

    # 建完整零件工艺，便于经公开建批入口创建与同号重建未入版批次。
    conn.execute("INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES ('PROC-001', '端盖', NULL, 'no')")
    conn.commit()
    assert run_stage(
        conn, "route_confirm", {"route": {"mode": "text", "route_raw": "10: 车削"}, "discard_group_refs": []},
        key="preflight-r15-route-01",
    )["result"] == "committed"
    tmpl_ref = template_op_ref(conn, 10, "PROC-001")
    assert run_stage(
        conn,
        "source_confirm",
        {
            "operations": [{
                "ref": tmpl_ref,
                "source": "internal",
                "op_type_ref": entity_ref_for(conn, "op_type", "T1"),
                "supplier_ref": None,
            }],
            "discard_group_refs": [],
        },
        key="preflight-r15-source-01",
    )["result"] == "committed"
    assert run_stage(
        conn,
        "hours_confirm",
        {"operations": [{"ref": tmpl_ref, "setup_hours": 0.5, "unit_hours": 0.25}], "groups": []},
        key="preflight-r15-hours-01",
    )["result"] == "committed"

    def create_public_batch(code: str, key_prefix: str) -> str:
        listing = client.get(batch_base)
        assert listing.status_code == 200, listing.get_json()
        create_token = listing.get_json()["data"]["create_context"]["write_token"]
        created = client.post(
            batch_base + "/create",
            json={
                "request_key": f"{key_prefix}-create",
                "write_token": create_token,
                "input": {
                    "business_code": code,
                    "part_ref": entity_ref_for(conn, "part", "PROC-001"),
                    "fields": {
                        "quantity": 3,
                        "priority": "normal",
                        "ready_status": "yes",
                        "due_date": "2026-09-12",
                        "ready_date": None,
                        "remark": "",
                    },
                },
            },
        )
        assert created.status_code == 200 and created.get_json()["result"] == "committed", created.get_json()
        b_ref = created.get_json()["data"]["entity_ref"]
        det = client.get(f"{batch_base}/{b_ref}").get_json()["data"]
        assigned = client.post(
            f"{batch_base}/{b_ref}/operation_update",
            json={
                "request_key": f"{key_prefix}-assign",
                "write_token": det["write_context"]["write_token"],
                "input": {
                    "operation_ref": det["operations"][0]["ref"],
                    "fields": {
                        "machine_ref": entity_ref_for(conn, "machine", "M1"),
                        "operator_ref": entity_ref_for(conn, "operator", "O1"),
                    },
                },
            },
        )
        assert assigned.status_code == 200 and assigned.get_json()["result"] == "committed", assigned.get_json()
        return b_ref

    def delete_public_batch(b_ref: str, key: str) -> None:
        snap = client.get(batch_base).get_json()["meta"]["snapshot_ref"]
        prev = client.post(
            batch_base + "/bulk-preview",
            json={"scope": {}, "snapshot_ref": snap, "input": {"action": "delete", "refs": [b_ref], "patch": {}}},
        )
        assert prev.status_code == 200, prev.get_json()
        pdata = prev.get_json()["data"]
        confirmed = client.post(
            batch_base + "/bulk-confirm",
            json={
                "request_key": key,
                "write_token": pdata["write_context"]["write_token"],
                "input": {"preview_ref": pdata["preview_ref"]},
            },
        )
        assert confirmed.status_code == 200 and confirmed.get_json()["result"] == "committed", confirmed.get_json()

    # 1. 首次无票检查传入不存在的永久批号：保持 404 entity_not_found。
    missing_settings = {**case.settings("B1"), "batch_refs": ["0" * 48]}
    first_missing = client.post(sched_base + "/preflight", json=missing_settings)
    assert first_missing.status_code == 404, first_missing.get_json()
    assert first_missing.get_json()["error"]["code"] == "entity_not_found"

    # 2. 创建未入版手选批次 B_DEL，先做检查与授权预览拿到 input_ref 与 write_token，再公开删除该批。
    old_ref = create_public_batch("B_DEL", "preflight-r15-v1")
    pf_resp = client.post(sched_base + "/preflight", json=case.settings("B_DEL"))
    assert pf_resp.status_code == 200, pf_resp.get_json()
    input_ref = pf_resp.get_json()["data"]["input_ref"]
    prev_resp = client.post(sched_base + "/runs/preview", json={"input_ref": input_ref})
    assert prev_resp.status_code == 200, prev_resp.get_json()
    write_token = prev_resp.get_json()["data"]["write_context"]["write_token"]
    assert write_token

    delete_public_batch(old_ref, "preflight-r15-del-01")

    for path, body in (
        ("/runs/preview", {"input_ref": input_ref}),
        ("/runs", {"input_ref": input_ref, "write_token": write_token, "request_key": "preflight-r15-accept-deleted-01"}),
    ):
        resp = client.post(sched_base + path, json=body)
        assert resp.status_code == 409, (path, resp.get_json())
        assert resp.get_json()["error"]["code"] == "snapshot_stale"
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert dispatched == []

    # 3. 同批次号公开重建 B_DEL（永久身份改变），旧检查票与旧写票仍均返回 409 snapshot_stale 且零创建运行。
    new_ref = create_public_batch("B_DEL", "preflight-r15-v2")
    assert new_ref != old_ref
    for path, body in (
        ("/runs/preview", {"input_ref": input_ref}),
        ("/runs", {"input_ref": input_ref, "write_token": write_token, "request_key": "preflight-r15-accept-rebuilt-01"}),
    ):
        resp = client.post(sched_base + path, json=body)
        assert resp.status_code == 409, (path, resp.get_json())
        assert resp.get_json()["error"]["code"] == "snapshot_stale"
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert dispatched == []

    # 4. 新票受理成功后，即使之后再删批，既有同键回执仍正常重放；且其他资源的 404 不被误转。
    fresh_pf = client.post(sched_base + "/preflight", json=case.settings("B_DEL"))
    assert fresh_pf.status_code == 200, fresh_pf.get_json()
    fresh_input = fresh_pf.get_json()["data"]["input_ref"]
    fresh_prev = client.post(sched_base + "/runs/preview", json={"input_ref": fresh_input})
    assert fresh_prev.status_code == 200, fresh_prev.get_json()
    fresh_token = fresh_prev.get_json()["data"]["write_context"]["write_token"]
    accept_body = {"input_ref": fresh_input, "write_token": fresh_token, "request_key": "preflight-r15-accept-valid-01"}
    accepted = client.post(sched_base + "/runs", json=accept_body)
    assert accepted.status_code == 202 and accepted.get_json()["replayed"] is False, accepted.get_json()
    assert len(dispatched) == 1

    delete_public_batch(new_ref, "preflight-r15-del-02")
    replayed = client.post(sched_base + "/runs", json=accept_body)
    assert replayed.status_code == 202 and replayed.get_json()["replayed"] is True, replayed.get_json()
    assert replayed.get_json()["run_ref"] == accepted.get_json()["run_ref"]

    other_404 = client.get(sched_base + "/runs/" + ("f" * 48))
    assert other_404.status_code == 404 and other_404.get_json()["error"]["code"] == "entity_not_found"


def test_preflight_pending_predecessor_window_blocks_mandatory_successor_and_warns_paused_successor(candidate_case):
    """免搜索确定性前道窗口：必出固定后道（完工/外协周期）超窗直接硬阻断并同步 KPI/行级 blocked；暂停后道仅告警不阻断 partial。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_jobs_support import service as run_service
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, op_code="B1-20", machine_id="M2", operator_id="O2", unit_us=HOUR_US // 2)
    case.batch("B0", quantity=2, due_date="2026-09-20")
    case.operation("B0", seq=1, op_code="B0-10", machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    case.conn.commit()

    accepted = case.accept(key="pf-window-v1-0001", settings=case.settings("B0", "B1", start_date="2026-09-09"))
    finished = WorkbenchRunWorker(case.conn, clock=lambda: RUN_NOW, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = finished["candidates"][0]["candidate_ref"]
    v1 = adoption_service(case.conn).adopt(
        cand_ref, adopt_preview(case, cand_ref), "pf-window-adopt-01", INTENT
    )["data"]["official_plan"]["version"]

    # 1. B1 第 2 道在 09-09 08:30 开工并登记暂停（非必出种子）：排产起日 09-10 > 09-09 08:30 时仅告警，不阻断 B0 partial 排产。
    assert case.command(
        "create", case.task(v1, op2),
        case.values(1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M2"),
                    actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op2),)
    ).fetchone()[0]
    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5)
    ).register_pause(op2_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="pf-win-pause-0001")
    assert pause_res["result"] == "committed", pause_res

    eval_day2 = datetime(2026, 9, 10, 8, 0)
    pf_paused = PreflightService(case.conn).evaluate_input(
        case.settings("B0", "B1", start_date="2026-09-10", end_date="2026-09-12"),
        material_day="2026-09-10", evaluated_at=eval_day2,
    )
    assert not pf_paused.blockers, pf_paused.blockers
    assert project_preflight_public_data(pf_paused)["counts"]["blocked_tasks"] == 0
    paused_warnings = [w for w in pf_paused.warnings if w["code"] == "predecessor_window_paused_successor_warning"]
    assert len(paused_warnings) == 1, pf_paused.warnings
    assert paused_warnings[0]["batch_id"] == "B1" and paused_warnings[0]["successor_sequence"] == 2
    token_p = issue_preflight_input_token(pf_paused)[0]
    svc = run_service(case.conn, clock=lambda: eval_day2)
    prev_p = svc.preview(admit_preflight_input_token(token_p), now=eval_day2)
    assert prev_p["write_context"]["capabilities"]["scheduling.run"] is True
    acc_p = svc.accept(token_p, prev_p["write_context"]["write_token"], "pf-win-partial-run-01")
    res_p = WorkbenchRunWorker(case.conn, clock=lambda: eval_day2, solve_host=SHARED_SOLVE_HOST).execute(acc_p["run_ref"], admit_claim=nullcontext(True))
    assert res_p["state"] == "partial"

    # 2. B1 第 2 道补齐完工（成为必出种子）：排产起日 09-10 > 09-09 08:30 时当场硬阻断，KPI 与行级 blocked/issues 100% 同步。
    assert case.command(
        "create", case.task(v1, op2),
        case.values(1, actual_start="2026-09-09T09:10:00", actual_end="2026-09-09T09:40:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M2"),
                    actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    pf_mand = PreflightService(case.conn).evaluate_input(
        case.settings("B0", "B1", start_date="2026-09-10", end_date="2026-09-12"),
        material_day="2026-09-10", evaluated_at=eval_day2,
    )
    mand_blockers = [b for b in pf_mand.blockers if b["code"] == "predecessor_window_blocked_by_fixed_successor"]
    assert len(mand_blockers) == 1, pf_mand.blockers
    b1_op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    assert mand_blockers[0]["operation_ref"] == b1_op1_ref
    assert mand_blockers[0]["batch_id"] == "B1"
    assert mand_blockers[0]["successor_sequence"] == 2
    assert mand_blockers[0]["successor_start"] == "2026-09-09 08:30:00"
    pf_mand_data = project_preflight_public_data(pf_mand)
    assert pf_mand_data["counts"]["blocked_tasks"] == 1
    assert pf_mand_data["counts"]["ready_tasks"] == 1
    assert pf_mand_data["counts"]["eligible_tasks"] == 1
    task_map = {row["operation_ref"]: row for row in pf_mand_data["tasks"]}
    assert task_map[b1_op1_ref]["blocked"] is True
    assert any(item["code"] == "predecessor_window_blocked_by_fixed_successor" for item in task_map[b1_op1_ref]["issues"])
    assert task_map[op2_ref]["blocked"] is False


def test_preflight_mandatory_seed_promotes_paused_ancestor_and_blocks_skipped_predecessor(candidate_case):
    """必出种子前道闭包统一回归：
    1. 第 2 道 paused（09-09 08:30 首实开）后接第 3 道完工必出种子（09-10 08:00）：次日 09-10 起排时第 2 道升格为必排硬上界，
       第 1 道当场硬阻断并从 ready_tasks/eligible_tasks 扣除；
    2. protected 必出种子的上游前道在 missing_resource_policy='exclude' 下被跳过时，预检直接产 mandatory_seed_predecessor_skipped 硬阻断。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, op_code="B1-20", machine_id="M2", operator_id="O2", unit_us=HOUR_US // 2)
    op3 = case.operation("B1", seq=3, op_code="B1-30", machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    case.batch("B0", quantity=2, due_date="2026-09-20")
    case.operation("B0", seq=1, op_code="B0-10", machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    case.conn.commit()

    accepted = case.accept(key="pf-mand-closure-v1-01", settings=case.settings("B0", "B1", start_date="2026-09-09"))
    finished = WorkbenchRunWorker(case.conn, clock=lambda: RUN_NOW, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = finished["candidates"][0]["candidate_ref"]
    v1 = adoption_service(case.conn).adopt(
        cand_ref, adopt_preview(case, cand_ref), "pf-mand-closure-adopt-01", INTENT
    )["data"]["official_plan"]["version"]

    # 1. B1 第 2 道在 09-09 08:30 部分报工并暂停，第 3 道在 09-10 08:00 完工（必出种子）：
    #    若第 2 道未升格，第 3 道 09-10 08:00 晚于起日 09-10 00:00 不会拦截第 1 道；升格后第 2 道 09-09 08:30 直接硬阻断第 1 道。
    assert case.command(
        "create", case.task(v1, op2),
        case.values(1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M2"),
                    actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op2),)
    ).fetchone()[0]
    assert WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5)
    ).register_pause(op2_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="pf-mand-pause-op2")["result"] == "committed"
    assert case.command(
        "create", case.task(v1, op3),
        case.values(2, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:40:00",
                    effective_processing_hours=0.5),
    )["result"] == "committed"

    eval_day2 = datetime(2026, 9, 10, 9, 0)
    pf_promoted = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("B0", "B1", start_date="2026-09-10", end_date="2026-09-12"),
        material_day="2026-09-10", evaluated_at=eval_day2,
    ))
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    promoted_blockers = [
        b for b in pf_promoted["blockers"] if b["code"] == "predecessor_window_blocked_by_fixed_successor"
    ]
    assert len(promoted_blockers) == 1, pf_promoted["blockers"]
    assert promoted_blockers[0]["operation_ref"] == op1_ref
    assert promoted_blockers[0]["successor_sequence"] == 2
    assert promoted_blockers[0]["successor_start"] == "2026-09-09 08:30:00"
    # 中间的暂停后道同时是最早固定后道与通往必出种子的那一环：阻断既点名暂停后道，也点名它下游的必出种子。
    assert promoted_blockers[0]["message"] == (
        "这道工序最早只能从 2026-09-10 00:00:00 开始，但同批后道第 2 道（Turning）已在 2026-09-09 08:30:00 实际开工"
        "（当前已暂停），前道无法在后道开工前完工；同时同批后道第 3 道（Turning）已有实际执行记录依赖该前道，不能跳过。"
        "请到现场记录补录前道实际报工、更正或撤销误登记的后道报工，或把排产开始日期调早、调整保留设置。"
    )
    assert not any(w["code"] == "predecessor_window_paused_successor_warning" for w in pf_promoted["warnings"])
    assert pf_promoted["counts"]["blocked_tasks"] == 1
    # 共 4 道：B0-10(eligible) + B1-10(eligible但被阻断) + B1-20(paused eligible) + B1-30(protected) -> ready_tasks=2（已扣除 B1-10）。
    assert pf_promoted["counts"]["ready_tasks"] == 2
    assert pf_promoted["counts"]["eligible_tasks"] == 2
    assert pf_promoted["eligible_tasks"] == 2

    # 2. B1 第 1 道缺授权资源在 missing_resource_policy='exclude' 下变为 skipped，但下游第 3 道为 protected 必出种子：
    #    预检必须产 mandatory_seed_predecessor_skipped 硬阻断，不允许放行到求解才误报漏选前道。
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL, operator_id=NULL WHERE id=?", (case.op_id,))
    case.conn.commit()
    pf_skipped = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("B0", "B1", start_date="2026-09-10", end_date="2026-09-12", missing_resource_policy="exclude"),
        material_day="2026-09-10", evaluated_at=eval_day2,
    ))
    skipped_blockers = [b for b in pf_skipped["blockers"] if b["code"] == "mandatory_seed_predecessor_skipped"]
    assert len(skipped_blockers) == 1, pf_skipped["blockers"]
    assert skipped_blockers[0]["operation_ref"] == op1_ref
    assert skipped_blockers[0]["batch_id"] == "B1"
    assert skipped_blockers[0]["successor_sequence"] == 3
    assert "不能跳过前道单独排" in skipped_blockers[0]["message"]
    assert pf_skipped["counts"]["blocked_tasks"] == 1
    assert pf_skipped["counts"]["skipped_tasks"] == 2
    tasks_by_ref = {row["operation_ref"]: row for row in pf_skipped["tasks"]}
    assert tasks_by_ref[op1_ref]["status"] == "skipped"
    assert tasks_by_ref[op1_ref]["blocked"] is True
    assert tasks_by_ref[op2_ref]["status"] == "skipped"
    assert tasks_by_ref[op2_ref]["blocked"] is False


def test_preflight_continuation_token_detects_same_blocker_code_moving_between_operations(candidate_case):
    """续票阻断签名带永久对象身份：同一错误码从工序 A 移到工序 B 时，续读必须判 409 snapshot_stale。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run.preflight import PreflightService
    from core.shared.local_datetime import datetime_to_us
    from tests.workbench.execution_ledger_support import publish_official_plan
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    op2 = case.operation("B1", seq=2, op_code="B1-20", machine_id="M2", operator_id="O2", unit_us=HOUR_US // 4)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00"},
        {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T08:45:00", "end_time": "2026-09-09T09:30:00"},
    ])
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES ('M1','machine','M1','2026-09-09 08:00:00','2026-09-09 09:00:00',?,?,'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 8)), datetime_to_us(datetime(2026, 9, 9, 9))),
    )
    case.conn.commit()

    hold = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}
    prepared1 = PreflightService(case.conn).evaluate_input(
        case.settings("B1", hold_window=hold), material_day="2026-09-09", evaluated_at=RUN_NOW,
    )
    assert [item["code"] for item in prepared1.blockers] == ["locked_downtime_conflict"]
    assert "disposition_target" not in prepared1.blockers[0], prepared1.blockers[0]
    assert project_preflight_public_data(prepared1)["counts"]["blocked_tasks"] == 1
    token = issue_preflight_input_token(prepared1)[0]

    # 把同一条停机从 M1 挪到 M2：错误码仍是 locked_downtime_conflict，但受阻工序从第 1 道移到第 2 道。
    case.conn.execute("DELETE FROM MachineDowntimes")
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES ('M2','machine','M2','2026-09-09 08:45:00','2026-09-09 09:30:00',?,?,'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 8, 45)), datetime_to_us(datetime(2026, 9, 9, 9, 30))),
    )
    case.conn.commit()

    admitted = admit_preflight_input_token(token)
    with pytest.raises(WorkbenchCommandRejected) as stale:
        continued(case.conn, admitted, material_day="2026-09-09", evaluated_at=RUN_NOW)
    assert stale.value.code == "snapshot_stale"


def test_preflight_piece_common_predecessor_blocked_by_paused_sibling_when_other_branch_is_mandatory(candidate_case):
    """分件分叉充要阻断回归（A1）：共同待排前道 10 同时连向必出分支 P1(次日已完工) 与末端暂停分支 P2(前一日首实开并暂停)；
    次日起排时 10 自身属于必出前道闭包，被 P2 首开上限卡死后必须直接硬阻断而非降级为告警。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import preview as adopt_preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_jobs_support import service as run_service
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=10, unit_us=900000000 WHERE id=?", (case.op_id,))
    p1_op = case.operation("B1", seq=20, piece_id="P1", op_code="B1-P1-20", machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    p2_op = case.operation("B1", seq=20, piece_id="P2", op_code="B1-P2-20", machine_id="M2", operator_id="O2", unit_us=HOUR_US // 2)
    case.conn.commit()

    accepted = case.accept(key="pf-fork-v1-00001", settings=case.settings("B1", start_date="2026-09-09"))
    finished = WorkbenchRunWorker(case.conn, clock=lambda: RUN_NOW, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = finished["candidates"][0]["candidate_ref"]
    v1 = adoption_service(case.conn).adopt(
        cand_ref, adopt_preview(case, cand_ref), "pf-fork-adopt-01", INTENT
    )["data"]["official_plan"]["version"]

    # P1 在次日 09-10 08:00 完工（必出种子），P2 在前一日 09-09 08:30 开工并暂停（末端暂停分支，自身不在 mandatory_ancestors）。
    assert case.command(
        "create", case.task(v1, p1_op),
        case.values(1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T08:30:00",
                    effective_processing_hours=0.5),
    )["result"] == "committed"
    assert case.command(
        "create", case.task(v1, p2_op),
        case.values(0, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M2"),
                    actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    op10_ref, p2_ref = (
        case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
        ).fetchone()[0]
        for op_id in (case.op_id, p2_op)
    )
    assert WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5)
    ).register_pause(p2_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="pf-fork-pause-p2")["result"] == "committed"

    eval_day2 = datetime(2026, 9, 10, 9, 0)
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1", start_date="2026-09-10", end_date="2026-09-12"),
        material_day="2026-09-10", evaluated_at=eval_day2,
    )
    data = project_preflight_public_data(prepared)
    assert data["run_blocked"] is True
    blockers = [b for b in data["blockers"] if b["code"] == "predecessor_window_blocked_by_fixed_successor"]
    assert len(blockers) == 1, data["blockers"]
    assert blockers[0]["operation_ref"] == op10_ref
    assert blockers[0]["successor_operation_ref"] == p2_ref
    assert blockers[0]["successor_sequence"] == 20
    assert blockers[0]["successor_start"] == "2026-09-09 08:30:00"
    assert "不能跳过" in blockers[0]["message"]
    assert not any(w["code"] == "predecessor_window_paused_successor_warning" for w in data["warnings"])
    assert data["counts"]["blocked_tasks"] == 1
    token = issue_preflight_input_token(prepared)[0]
    preview = run_service(case.conn, clock=lambda: eval_day2).preview(admit_preflight_input_token(token), now=eval_day2)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is False


def test_p4_preflight_and_preview_deliver_authoritative_summary_title_and_subject_kind(candidate_case):
    """P4 回归：run_blocked_reasons、warnings 与 runs/preview blocked_reasons 均由后端权威交付 summary_title 与 subject_kind，
    schedule_not_computed 保持首项，不同原因码交付各自清晰的中文标题。"""
    from core.services.workbench.run.preflight import PreflightService
    from web.routes.workbench.preflight import issue_preflight_input_token

    case = candidate_case
    # B1 缺工时（operation_blocked），B_NO_ROUTE 无工序（route_not_generated），同时关闭齐套检查产生全局 warning
    case.conn.execute("UPDATE BatchOperations SET unit_us=NULL WHERE id=?", (case.op_id,))
    case.batch("B_NO_ROUTE")
    case.conn.commit()
    settings = case.settings("B1", "B_NO_ROUTE", start_date="2026-09-09", ready_check=False)
    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=RUN_NOW,
    )
    data = project_preflight_public_data(prepared)

    assert data["run_blocked_reasons"][0]["code"] == "schedule_not_computed"
    assert data["run_blocked_reasons"][0]["subject_kind"] == "global"
    assert data["run_blocked_reasons"][0]["summary_title"] == "尚未生成排产结果。"

    by_code = {item["code"]: item for item in data["run_blocked_reasons"]}
    assert by_code["operation_blocked"]["subject_kind"] == "operation"
    assert by_code["operation_blocked"]["summary_title"] == "工序资料缺项或超出范围"
    assert by_code["route_not_generated"]["subject_kind"] == "batch"
    assert by_code["route_not_generated"]["summary_title"] == "尚未生成工艺"
    assert by_code["operation_blocked"]["summary_title"] != by_code["route_not_generated"]["summary_title"]

    # 逐组核对前先证三组都有内容：两条阻断，提醒里有关闭齐套检查的那条。
    assert [item["code"] for item in data["blockers"]] == ["operation_blocked", "route_not_generated"]
    assert "ready_check_disabled" in {item["code"] for item in data["warnings"]}, data["warnings"]
    for group in (data["run_blocked_reasons"], data["blockers"], data["warnings"]):
        for item in group:
            assert item["subject_kind"] in ("global", "batch", "operation"), item
            assert isinstance(item["summary_title"], str) and item["summary_title"].strip(), item

    # 运行确认预览（含 integration_enabled=False 的全局未开通阻断）同样权威交付
    token = issue_preflight_input_token(prepared)[0]
    preview = run_service(case.conn, enabled=False, clock=lambda: RUN_NOW).preview(
        admit_preflight_input_token(token), now=RUN_NOW,
    )
    preview_by_code = {item["code"]: item for item in preview["write_context"]["blocked_reasons"]}
    assert preview_by_code["operation_blocked"]["subject_kind"] == "operation"
    assert preview_by_code["operation_blocked"]["summary_title"] == "工序资料缺项或超出范围"
    assert preview_by_code["route_not_generated"]["subject_kind"] == "batch"
    assert preview_by_code["route_not_generated"]["summary_title"] == "尚未生成工艺"
    assert preview_by_code["run_worker_not_connected"]["subject_kind"] == "global"
    assert preview_by_code["run_worker_not_connected"]["summary_title"] == "排产功能尚未开通，这次排产不能开始。请联系维护人员。"


def test_preflight_skipped_predecessor_of_a_merged_group_names_the_group_cycle(candidate_case):
    """被跳过的前道下游最近的必出种子是按同组报工推出周期的合并外协组成员（组只当后道）时，阻断说它“所在合并外协组已按
    同组报工固定周期”，不说成它自己有实际执行记录。"""
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_preflight_held_arrangements import _merged_external_batch

    case = candidate_case
    first, second = _merged_external_batch(case)
    case.operation("EXT", seq=5, op_code="EXT-5", machine_id=None, operator_id=None)
    publish_official_plan(case.conn, 1, [
        {"op_id": op_id, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-10T08:00:00"}
        for op_id in (first, second)
    ])
    case.conn.commit()
    # 整组 2 天的实际周期须在报工时钟（2026-09-10 12:00）之前收尾。
    reported = case.command("create", case.task(1, second), case.external_values(
        1, actual_start="2026-09-08T08:00:00", actual_end="2026-09-10T08:00:00"))
    assert reported["result"] == "committed", reported

    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-12", end_date="2026-09-20", hold_window=None,
                      missing_resource_policy="exclude"),
        material_day="2026-09-12", evaluated_at=datetime(2026, 9, 12, 8, 0),
    ))
    tasks = {row["sequence"]: row for row in data["tasks"]}
    assert (tasks[5]["status"], tasks[10]["status"], tasks[20]["status"]) == ("skipped", "protected", "protected")
    blockers = [item for item in data["blockers"] if item["code"] == "mandatory_seed_predecessor_skipped"]
    assert [(item["operation_ref"], item["successor_operation_ref"], item["successor_sequence"]) for item in blockers] == [
        (tasks[5]["operation_ref"], tasks[10]["operation_ref"], 10)
    ]
    assert blockers[0]["message"] == (
        "批次 EXT 第 5 道（Turning）按当前齐套或资源跳过规则未纳入排产，但后道第 10 道（External）所在合并外协组已按同组报工"
        "固定周期，不能跳过前道单独排。请补齐第 5 道资料、调整跳过规则或核对现场报工。"
    )


def test_pinned_successors_of_a_merged_group_name_the_group_report_not_an_actual_finish(candidate_case):
    """合并外协组第 10、20 道只有第 10 道报了完工（整组晚 2 小时开工、晚 2 小时完工），第 20 道没报工、周期按同组报工推出；
    钉死批次里后面的第 30、40 道原安排早于整组完工。两道的前道完工冲突都说第 20 道“所在合并外协组已按同组报工确认实际周期”
    并让人核对同组外协报工，不把按组推出的完工说成第 20 道自己的实际完工。"""
    from core.services.workbench.batch.pinning import WorkbenchBatchPinService
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_preflight_held_arrangements import _merged_external_batch

    case = candidate_case
    first, second = _merged_external_batch(case)
    third = case.operation("EXT", seq=30, op_code="EXT-30")
    fourth = case.operation("EXT", seq=40, op_code="EXT-40")
    publish_official_plan(case.conn, 1, [
        *({"op_id": op_id, "machine_id": None, "operator_id": None,
           "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-10T08:00:00"} for op_id in (first, second)),
        {"op_id": third, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T08:15:00"},
        {"op_id": fourth, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-10T08:15:00", "end_time": "2026-09-10T08:30:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-08T10:00:00", actual_end="2026-09-10T10:00:00"))
    assert reported["result"] == "committed", reported
    pinned = WorkbenchBatchPinService(case.conn).set_pin(
        case.ref("batch", "EXT"), {"pinned": True}, request_key="pf-merged-group-pin-0001"
    )
    assert pinned["result"] == "committed", pinned

    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-10", end_date="2026-09-20", hold_window=None),
        material_day="2026-09-10", evaluated_at=datetime(2026, 9, 10, 12, 0),
    ))
    tasks = {row["sequence"]: row for row in data["tasks"]}
    assert [tasks[seq]["held"]["basis"] for seq in (30, 40)] == ["batch_pinned", "batch_pinned"]
    conflicts = [item for item in data["blockers"] if item["code"] == "locked_predecessor_finish_conflict"]
    group_finish = (
        "，因所在批次已钉死保持原安排，但同批前道第 20 道（External）所在合并外协组已按同组报工确认实际周期，"
        "至 2026-09-10 10:00:00 才完工，晚于这个安排的开工，排产会被拦下。请到现场记录核对同组外协报工时间，或先解除该批次钉死。"
    )
    assert [(item["operation_ref"], item["message"]) for item in conflicts] == [
        (tasks[30]["operation_ref"],
         "这道工序在正式计划里排在 2026-09-10 08:00:00 至 2026-09-10 08:15:00" + group_finish),
        (tasks[40]["operation_ref"],
         "这道工序在正式计划里排在 2026-09-10 08:15:00 至 2026-09-10 08:30:00" + group_finish),
    ]


def test_held_predecessor_after_a_merged_group_reported_start_names_each_successor_basis(candidate_case):
    """第 5 道自制工序原安排 2026-09-08 08:00–09:00、未报工，落在不重排时段里原样保留；第 10、20 道是同一合并外协组，只有
    第 20 道登记了报工、实际 08:00 开工，第 10 道没报工、开始时间按同组报工固定为同一时刻。两道都早于第 5 道的保留完工：
    第 20 道说自己已开工；第 10 道说所在合并外协组已按同组报工固定开始，并让人核对后道同组外协报工，不说成它自己已开工。
    初检与续用检查票重做的检查是同一结论、同一说法。"""
    from core.services.workbench.run.preflight import PreflightService
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_preflight_held_arrangements import _merged_external_batch
    from web.routes.workbench.preflight import issue_preflight_input_token

    case = candidate_case
    first, second = _merged_external_batch(case)
    turning = case.operation("EXT", seq=5, op_code="EXT-5", unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": turning, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T09:00:00"},
        *({"op_id": op_id, "machine_id": None, "operator_id": None,
           "start_time": "2026-09-08T09:00:00", "end_time": "2026-09-10T09:00:00"} for op_id in (first, second)),
    ])
    case.conn.commit()
    # 整组 2 天的实际周期须在报工时钟（2026-09-10 12:00）之前收尾。
    reported = case.command("create", case.task(1, second), case.external_values(
        1, actual_start="2026-09-08T08:00:00", actual_end="2026-09-10T08:00:00"))
    assert reported["result"] == "committed", reported

    # 不重排时段只盖住第 5 道的原安排：整组原安排从 09:00 起、不在时段里，第 10 道不当保留安排核实际周期。
    hold = {"start": "2026-09-08T08:00:00", "end": "2026-09-08T09:00:00"}
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("EXT", start_date="2026-09-08", end_date="2026-09-20", hold_window=hold),
        material_day="2026-09-10", evaluated_at=RUN_NOW,
    )
    admitted = admit_preflight_input_token(issue_preflight_input_token(prepared)[0])
    rechecked = continued(case.conn, admitted, material_day="2026-09-10", evaluated_at=RUN_NOW)

    held_until = "但同批前道第 5 道（Turning）因不重排时段保持原安排至 2026-09-08 09:00:00，"
    expected = {
        10: ("这道工序所在合并外协组已按同组报工固定从 2026-09-08 08:00:00 开始，" + held_until
             + "晚于后道所在合并外协组的固定开始时间。请到现场记录核对后道同组外协报工，或到排产检查把不重排时段改短或不设。"),
        20: ("这道工序已在 2026-09-08 08:00:00 开工，" + held_until
             + "晚于后道实际开工时间。请到现场记录核对前后道报工，或到排产检查把不重排时段改短或不设。"),
    }
    for data in (project_preflight_public_data(prepared), project_preflight_public_data(rechecked)):
        tasks = {row["sequence"]: row for row in data["tasks"]}
        assert tasks[5]["held"] == {"basis": "hold_window", "start": "2026-09-08T08:00:00", "end": "2026-09-08T09:00:00"}
        assert (tasks[10]["status"], tasks[10]["held"], tasks[20]["status"]) == ("protected", None, "protected")
        assert [(item["code"], item["operation_ref"], item["message"]) for item in data["blockers"]] == [
            ("locked_predecessor_finish_conflict", tasks[seq]["operation_ref"], message) for seq, message in expected.items()
        ]
        for seq, message in expected.items():
            assert [item["message"] for item in tasks[seq]["issues"]
                    if item["code"] == "locked_predecessor_finish_conflict"] == [message]


def _checked_and_previewed(case, settings, *, material_day, evaluated_at):
    """同一份设置的排产检查结果与它的检查票在 ``evaluated_at`` 做的运行确认预览阻断。"""
    from core.services.workbench.run.preflight import PreflightService
    from web.routes.workbench.preflight import issue_preflight_input_token

    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=material_day, evaluated_at=evaluated_at)
    preview = run_service(case.conn, clock=lambda: evaluated_at).preview(
        admit_preflight_input_token(issue_preflight_input_token(prepared)[0]), now=evaluated_at,
    )
    return project_preflight_public_data(prepared), preview["write_context"]["blocked_reasons"]


def _titled_operation_reasons(reasons, code, title):
    """``reasons`` 里码为 ``code`` 的原因：先证命中非空，再证每条都是工序级、汇总标题是权威的 ``title``。"""
    hits = [item for item in reasons if item["code"] == code]
    assert hits, reasons
    assert {(item["subject_kind"], item["summary_title"]) for item in hits} == {("operation", title)}, hits
    return hits


def test_wip_predecessor_eta_after_own_and_merged_group_fixed_starts_has_one_neutral_title(candidate_case):
    """第 5 道自制工序 2026-09-08 08:00 报开工未完工、预计 2026-09-10 14:00 完工；第 10、20 道是同一合并外协组，只有第
    20 道登记了 2026-09-08 09:00 至 2026-09-10 09:00 的外协报工，第 10 道按同组报工固定同一开始。两道都早于前道预计
    完工：第 20 道是自己实际开工，第 10 道是合并外协组未报工派生成员。排产检查与运行确认预览里这两条在制预计完工倒置
    阻断都是工序级，汇总标题都是同一句中性的“后道固定开始时间早于前道在制预计完工”，不把派生成员说成实际开工。"""
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_execution_wip_disposition import _set_finish_estimate
    from tests.workbench.test_preflight_held_arrangements import _merged_external_batch

    case = candidate_case
    first, second = _merged_external_batch(case)
    turning = case.operation("EXT", seq=5, op_code="EXT-5", unit_us=HOUR_US)
    publish_official_plan(case.conn, 1, [
        {"op_id": turning, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T09:00:00"},
        *({"op_id": op_id, "machine_id": None, "operator_id": None,
           "start_time": "2026-09-08T09:00:00", "end_time": "2026-09-10T09:00:00"} for op_id in (first, second)),
    ])
    case.conn.commit()
    opened = case.command("create", case.task(1, turning), {
        "actual_start": "2026-09-08T08:00:00",
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    assert opened["result"] == "committed", opened
    _set_finish_estimate(case.conn, operation_ref(case, turning), "2026-09-10T14:00:00",
                         at=datetime(2026, 9, 10, 9), key="pf-wip-eta-turning-0001")
    reported = case.command("create", case.task(1, second), case.external_values(
        1, actual_start="2026-09-08T09:00:00", actual_end="2026-09-10T09:00:00"))
    assert reported["result"] == "committed", reported

    data, preview_reasons = _checked_and_previewed(
        case, case.settings("EXT", start_date="2026-09-10", end_date="2026-09-20", hold_window=None),
        material_day="2026-09-10", evaluated_at=RUN_NOW,
    )
    tasks = {row["sequence"]: row for row in data["tasks"]}
    eta = "但同批前道第 5 道（Turning）正在加工，预计 2026-09-10 14:00:00 才完工，"
    expected = {
        (tasks[10]["operation_ref"],
         "这道工序所在合并外协组已按同组报工固定从 2026-09-08 09:00:00 开始，" + eta
         + "晚于后道所在合并外协组的固定开始时间。请到现场记录核对前道的预计完工时间或后道同组外协报工。"),
        (tasks[20]["operation_ref"],
         "这道工序已在 2026-09-08 09:00:00 开工，" + eta + "晚于后道实际开工时间。请到现场记录核对前道的预计完工时间或后道报工。"),
    }
    for reasons in (data["run_blocked_reasons"], preview_reasons):
        hits = _titled_operation_reasons(
            reasons, "execution_continuation_downstream_before_eta", "后道固定开始时间早于前道在制预计完工")
        assert {(item["operation_ref"], item["message"]) for item in hits} == expected


_HOLD_SEPTEMBER_9 = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}


def _held_material_without_arrival_day(case):
    """B1 第 1 道在不重排时段里原样保留；它的 3 件钢材一件没到，也还没有到料日。"""
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_preflight_held_arrangements import _require_unarrived_material

    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:15:00"}])
    case.conn.commit()
    _require_unarrived_material(case, [])
    return case.settings("B1", hold_window=_HOLD_SEPTEMBER_9), case.op_id


def _held_point_on_a_new_holiday(case):
    """B1 第 1 道是零工时工序，原安排是 2026-09-09 08:00 的开工即完工；之后工作日历把这一天改成休息日。"""
    from tests.workbench.execution_ledger_support import publish_official_plan

    case.conn.execute("UPDATE BatchOperations SET unit_us=0 WHERE id=?", (case.op_id,))
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:00:00"}])
    case.conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,remark,periods_json) "
                      "VALUES ('2026-09-09','holiday',10000,'yes','yes','休息','[]')")
    case.conn.commit()
    return case.settings("B1", hold_window=_HOLD_SEPTEMBER_9), case.op_id


def _merged_group_member_reported_without_finish(case):
    """合并外协组第 10、20 道里第 20 道登记了只有开工、没有完工的外协报工，同组周期核对不了。"""
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_preflight_held_arrangements import _merged_external_batch

    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": op_id, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-10T08:00:00"} for op_id in (first, second)
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, second), {"actual_start": "2026-09-08T08:00:00", "remark": ""})
    assert reported["result"] == "committed", reported
    return case.settings("EXT", start_date="2026-09-10", end_date="2026-09-20", hold_window=None), second


@pytest.mark.parametrize(("arrange", "code", "title", "cause"), [
    pytest.param(_held_material_without_arrival_day, "locked_material_late", "保留安排不满足物料齐套条件",
                 "但本序物料还没到齐。", id="material_without_arrival_day"),
    pytest.param(_held_point_on_a_new_holiday, "locked_point_conflict", "保留零工时安排在当前日历下该时刻不可开工",
                 "这一刻不能开工，最早要到 2026-09-10 08:00:00。", id="point_on_a_new_holiday"),
    pytest.param(_merged_group_member_reported_without_finish, "execution_ledger_requires_reconciliation",
                 "合并外协组报工记录待核对", "外协工序已有报工但还未报齐完工", id="merged_group_report_unreconciled"),
])
def test_held_and_merged_ledger_blockers_deliver_their_authoritative_summary_title(
    candidate_case, arrange, code, title, cause,
):
    """保留安排物料没到齐（没有到料日）、零工时保留安排这一刻按新日历不能开工、合并外协组报工核对不了：排产检查与运行
    确认预览各报一条落在那道工序上、说明这个原因（``cause``）的阻断，汇总标题是这个码的权威标题。"""
    case = candidate_case
    settings, op_id = arrange(case)
    data, preview_reasons = _checked_and_previewed(case, settings, material_day="2026-09-09", evaluated_at=RUN_NOW)
    expected_ref = operation_ref(case, op_id)
    for reasons in (data["run_blocked_reasons"], preview_reasons):
        hits = _titled_operation_reasons(reasons, code, title)
        assert [(item["operation_ref"], cause in item["message"]) for item in hits] == [(expected_ref, True)], hits


#: 后道自己有执行记录（实际开工、开工后暂停）时，三种前道完工依据的码与文案（已开工后道不会早于前道确认完工或同组已报成员
#: 确认完工给出的合并外协周期止点，报工写入口已对全部传递前后道拦截）。
_STARTED_SUCCESSOR_COPY = [
    pytest.param(
        wire_codec.PF_FINISH_CONTINUATION, "execution_continuation_downstream_before_eta",
        "这道工序已在 2026-09-08 08:00:00 开工，但同批前道第 5 道（Turning）正在加工，预计 2026-09-08 09:00:00 才完工，"
        "晚于后道实际开工时间。请到现场记录核对前道的预计完工时间或后道报工。",
        id="continuation",
    ),
    pytest.param(
        wire_codec.PF_FINISH_BATCH_PINNED, "locked_predecessor_finish_conflict",
        "这道工序已在 2026-09-08 08:00:00 开工，但同批前道第 5 道（Turning）因所在批次已钉死保持原安排至 2026-09-08 09:00:00，"
        "晚于后道实际开工时间。请到现场记录核对前后道报工，或先解除该批次钉死。",
        id="batch_pinned",
    ),
    pytest.param(
        wire_codec.PF_FINISH_HOLD_WINDOW, "locked_predecessor_finish_conflict",
        "这道工序已在 2026-09-08 08:00:00 开工，但同批前道第 5 道（Turning）因不重排时段保持原安排至 2026-09-08 09:00:00，"
        "晚于后道实际开工时间。请到现场记录核对前后道报工，或到排产检查把不重排时段改短或不设。",
        id="hold_window",
    ),
]

#: 后道是合并外协组未报工成员、开始时间按同组报工固定时，三种前道完工依据的码与文案。
_GROUP_SUCCESSOR_COPY = [
    pytest.param(
        wire_codec.PF_FINISH_CONTINUATION, "execution_continuation_downstream_before_eta",
        "这道工序所在合并外协组已按同组报工固定从 2026-09-08 08:00:00 开始，但同批前道第 5 道（Turning）正在加工，"
        "预计 2026-09-08 09:00:00 才完工，晚于后道所在合并外协组的固定开始时间。"
        "请到现场记录核对前道的预计完工时间或后道同组外协报工。",
        id="continuation",
    ),
    pytest.param(
        wire_codec.PF_FINISH_BATCH_PINNED, "locked_predecessor_finish_conflict",
        "这道工序所在合并外协组已按同组报工固定从 2026-09-08 08:00:00 开始，但同批前道第 5 道（Turning）因所在批次已钉死"
        "保持原安排至 2026-09-08 09:00:00，晚于后道所在合并外协组的固定开始时间。"
        "请到现场记录核对后道同组外协报工，或先解除该批次钉死。",
        id="batch_pinned",
    ),
    pytest.param(
        wire_codec.PF_FINISH_HOLD_WINDOW, "locked_predecessor_finish_conflict",
        "这道工序所在合并外协组已按同组报工固定从 2026-09-08 08:00:00 开始，但同批前道第 5 道（Turning）因不重排时段"
        "保持原安排至 2026-09-08 09:00:00，晚于后道所在合并外协组的固定开始时间。"
        "请到现场记录核对后道同组外协报工，或到排产检查把不重排时段改短或不设。",
        id="hold_window",
    ),
]


def _blocker_copy(start_basis, pred_basis):
    from core.services.workbench.run.preflight_precedence import _precedence_blocker_copy

    return _precedence_blocker_copy(
        start_text="2026-09-08 08:00:00", finish_text="2026-09-08 09:00:00",
        start_basis=start_basis, pred_basis=pred_basis, pred_seq=5, pred_label="Turning",
    )


@pytest.mark.parametrize("start_basis", [wire_codec.FIXED_BASIS_ACTUAL, wire_codec.FIXED_BASIS_PAUSED],
                         ids=["actual", "paused"])
@pytest.mark.parametrize(("pred_basis", "code", "message"), _STARTED_SUCCESSOR_COPY)
def test_inverted_precedence_after_the_successor_own_start_says_it_has_started(start_basis, pred_basis, code, message):
    """后道自己有执行记录（实际开工，或开工后暂停）时，固定后道倒置按前道完工依据说清前道为什么至那时才完工，后道一律说
    “这道工序已在……开工”，与后道实际开工时间比较。"""
    assert _blocker_copy(start_basis, pred_basis) == (code, message)


@pytest.mark.parametrize(("pred_basis", "code", "message"), _GROUP_SUCCESSOR_COPY)
def test_inverted_precedence_after_a_merged_group_fixed_start_names_the_group_report(pred_basis, code, message):
    """后道是合并外协组未报工成员、开始时间只按同组报工固定时，倒置阻断沿用同一前道依据的码，说后道所在合并外协组已按同组
    报工固定从那时开始、晚于组的固定开始时间，并让人核对后道同组外协报工；不说后道自己已开工或实际开工。"""
    assert _blocker_copy(wire_codec.FIXED_BASIS_MERGED_EXTERNAL_GROUP, pred_basis) == (code, message)


def test_preflight_projects_operator_qualifications_at_most_once(candidate_case, monkeypatch):
    """一次排产检查至多投影一次人员资格：纯外协范围一次也不投影；含自制工序时预检资料核资格与内核那一帧的资质表共用同一次
    投影。"""
    from core.services.personnel.operator_qualification import OperatorQualificationService
    from core.services.workbench.run.preflight import PreflightService

    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Outsourcing','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
    """)
    case.batch("B2")
    case.operation("B2", seq=1, op_type_id="EXT", op_type_name="Outsourcing", source="external",
                   machine_id=None, operator_id=None, supplier_id="S1", ext_us=2 * DAY_US)
    case.conn.commit()
    loads = []
    original = OperatorQualificationService.project_facts

    def project(profiles, skills):
        loads.append(sorted(row["operator_id"] for row in profiles))
        return original(profiles, skills)

    monkeypatch.setattr(OperatorQualificationService, "project_facts", staticmethod(project))

    def projections(*batch_ids):
        loads.clear()
        data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
            case.settings(*batch_ids, start_date="2026-09-09"), material_day="2026-09-09", evaluated_at=RUN_NOW,
        ))
        assert {row["batch_id"] for row in data["tasks"]} == set(batch_ids)
        return list(loads)

    assert projections("B2") == []
    assert projections("B1", "B2") == [["O1"]]
