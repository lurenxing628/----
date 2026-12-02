"""Real preflight API read-only, field, scope, execution and token contracts."""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY
from core.services.workbench.run.preflight_facts import PreflightFacts
from tests.workbench.preflight_support import BASE, checked, payload, ref_for
from tests.workbench.preflight_support import pf as pf_fixture  # noqa: F401
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_jobs_support import RUN_NOW
from tests.workbench.run_jobs_support import job_case as job_case_fixture  # noqa: F401
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, evaluate_preflight_input_prepared
from web.runtime_host import install_wall_clock


def test_read_only_zero_hours_and_unavailable_worker(pf, monkeypatch):
    import json
    from collections import Counter

    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
    from web.public_token_registry import resolve_public_token
    from web.routes.workbench.preflight import INPUT_SCOPE

    pf.conn.execute("UPDATE Batches SET due_date='2026-09-09',ready_date='' WHERE batch_id='PF-0000'")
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
        business = next(row for row in capture.business_table("Batches") if row["batch_id"] == "PF-0000")
        raw = next(row for row in capture.table("Batches") if row["batch_id"] == "PF-0000")
        assert business["due_date"] == previous[0] and previous[0].isoformat() == "2026-09-09"
        assert business["ready_date"] is previous[1] is None
        assert raw["due_date"] == "2026-09-09"
        batch_ref = next(
            row["ref"]
            for row in capture.table("WorkbenchEntityRefs")
            if row["kind"] == "batch" and row["entity_key"] == "PF-0000" and row["active"] == 1
        )
        scoped = json.loads(content_text(capture.scoped_archive([batch_ref])))
        assert set(scoped) == {"columns", "tables", "revisions"}
        saved = table_rows(scoped, "Batches")
        assert [row["batch_id"] for row in saved] == ["PF-0000"]
        assert saved[0]["due_date"] == "2026-09-09"
        assert raw["ready_date"] == saved[0]["ready_date"] == ""
        validate_production_archive(scoped)
        assert capture.matches_admitted(scoped)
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
    from core.services.workbench.facts.delivery_projection import parse_stored_due_date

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
                row = next(item for item in capture.business_table("Batches") if item["batch_id"] == "B1")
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
                }
            ]

        job_case.conn.execute(
            "UPDATE Batches SET due_date='2026-10-15', ready_date=20261005 WHERE batch_id='B1'"
        )
        job_case.conn.commit()
        conn.execute("BEGIN")
        try:
            capture = ProductionFactsCapture(conn)
            row = next(item for item in capture.business_table("Batches") if item["batch_id"] == "B1")
            assert row["ready_date"] == 20261005
            with pytest.raises(CandidateRunInputError) as exc_info:
                batch_model(row, parsed_ready_date=batch_ready_date(row))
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
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) "
            "VALUES (1,'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]') "
            "ON CONFLICT(singleton) DO UPDATE SET periods_json=excluded.periods_json",
            True,
        ),
    ],
)
def test_input_ref_uses_the_run_worker_facts_scope(pf, change, stale, monkeypatch):
    # 检查到开始之间：排产不读的表（如偏好设置）改动不算现场变化；排产输入表（如默认日历）改动则判 stale。
    from core.services.workbench.run.preflight import PreflightService
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    data = checked(pf)
    pf.conn.execute(change)
    pf.conn.commit()
    with pf.application.app_context():
        pf.conn.execute("BEGIN")
        try:
            table_reads = []
            if stale:
                monkeypatch.setattr(
                    WorkbenchPreflightFactsRepository,
                    "capture_table",
                    lambda _repo, name: table_reads.append(name),
                )

                def forbid_evaluate(*_args, **_kwargs):
                    raise AssertionError("stale input_ref must be rejected before evaluate_prepared")

                monkeypatch.setattr(PreflightService, "evaluate_prepared", forbid_evaluate)
            admitted_input = admit_preflight_input_token(data["input_ref"])
            with PreflightFacts.open(pf.conn) as facts:
                if stale:
                    with pytest.raises(WorkbenchCommandRejected, match="有变化"):
                        evaluate_preflight_input_prepared(pf.conn, admitted_input, facts=facts, material_day=date.today().isoformat())
                    assert table_reads == []
                else:
                    first = evaluate_preflight_input_prepared(pf.conn, admitted_input, facts=facts, material_day=date.today().isoformat())
                    second = evaluate_preflight_input_prepared(pf.conn, admitted_input, facts=facts, material_day=date.today().isoformat())
                    assert first.data["normalized_input"] == second.data["normalized_input"] == payload(pf, material_strategy="strict")
                    assert first.preflight_facts is second.preflight_facts is facts
                    assert first.capture is second.capture is facts.capture
                    assert all("op_id" in row for row in first.evaluation_rows)
                    assert all("op_id" not in row for row in first.data["tasks"])
        finally:
            pf.conn.rollback()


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
    data = PreflightService(case.conn).evaluate_input(settings, material_day=date.today().isoformat()).data
    assert data["counts"]["ready_tasks"] == 1
    assert data["counts"]["skipped_tasks"] == 2
    assert data["blockers"] == []
    assert "skipped_not_adoptable" in {item["code"] for item in data["warnings"]}
    row = next(row for row in data["tasks"] if row["sequence"] == 2)
    assert row["status"] == "skipped"
    assert {item["code"] for item in row["issues"]} == {"machine_missing"}
    downstream = next(row for row in data["tasks"] if row["sequence"] == 3)
    assert downstream["status"] == "skipped"
    assert {item["code"] for item in downstream["issues"]} == {"predecessor_excluded"}
    _run_ref, candidates = compute(case, settings)
    assert candidates
    client, _statements = api(case)
    summary = read(client, "/candidates/" + candidates[0])["data"]["candidate"]
    assert summary["status"] == "partial" and summary["task_count"] == 1
    denied = service(case.conn).preview(candidates[0])
    assert denied["validation"]["can_adopt"] is False
    assert denied["validation"]["issues"][0]["code"] == "candidate_incomplete"
    assert case.conn.execute("SELECT COUNT(*) FROM Schedule").fetchone()[0] == 0


def test_external_cycle_gap_reports_only_an_unset_cycle(pf):
    # 库里外协周期只剩“没填”和合法值两种（表上限定 (0, 36500]），排产检查只报没填。
    from core.services.workbench.facts.production_capture import resolve_active_scope

    with PreflightFacts.open(pf.conn) as facts:
        facts.capture.bind_scope(resolve_active_scope(pf.conn, extra_batch_ids=["PF-0000"]))
        checks = facts.checks()
        batch = next(row for row in facts.tables["Batches"] if row["batch_id"] == "PF-0000")
        op = next(row for row in facts.tables["BatchOperations"] if row["batch_id"] == "PF-0000")
        gaps = {days: [gap for gap in checks.fields(batch, dict(op, source="external", supplier_id="S1", ext_days=days))
                       if gap["code"] == "external_days_missing"] for days in (None, 2)}
    assert [gap["message"] for gap in gaps[None]] == ["外协周期没填，缺设备人员时的规则也补不上。请到基础资料补填周期。"]
    assert gaps[2] == []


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
    from core.services.workbench.run.preflight_facts import PreflightFacts

    monkeypatch.setattr(preflight_service, "MAX_SOLVE_OPERATIONS", 1)
    monkeypatch.setattr(
        preflight_service,
        "resolve_active_scope",
        lambda *_args, **_kwargs: pytest.fail("超过求解上限时不应先展开活跃计划范围"),
    )
    monkeypatch.setattr(
        PreflightFacts,
        "configuration",
        lambda *_args, **_kwargs: pytest.fail("超过求解上限时不应先装载调度配置"),
    )
    message = "选中的批次展开后共 2 道工序，超过单次自动排产上限 1 道，排产没有继续。请减少勾选的批次后重新检查。"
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

    def corrupt(service, value, *, material_day):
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


def test_unexpected_preflight_failure_logs_the_request_ref_shown_to_the_user(pf, monkeypatch, caplog):
    """排产检查的未预期错误：日志记下的编号就是用户看到的「下方编号」，原始异常留在日志里。"""
    import logging

    from core.services.workbench.run.preflight import PreflightService

    def broken(service, value, *, material_day):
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
    unready = [{"batch_ref": ref_for(conn), "batch_id": "PF-0000"}]
    # The remaining 8 arrive on the 8th: the batch is short until midnight and complete from then on.
    for moment, expected in ((datetime(2026, 10, 7, 23, 59, 59, 900000), unready), (datetime(2026, 10, 8), [])):
        install_wall_clock(pf.application, lambda moment=moment: moment)
        response = pf.post(BASE, json=payload(pf))
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body["data"]["unready_batches"] == expected
        assert body["data"]["counts"]["unready_batches"] == len(expected)
        assert body["meta"]["as_of"] == moment.isoformat(timespec="seconds")


def _setup_backdated_unproven_m1_o1(case):
    """建立范围外正定额零时长报工使 M1/O1 在回拨 2026-09-09 起日时进入 unproven 的真实生产基线。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service

    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    case.config(auto_assign_enabled="yes")

    def adopt_run(key, *batches, start_date):
        accepted = case.accept(key=key, settings=case.settings(*batches, start_date=start_date))
        result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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
    v3_res = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(v3_acc["run_ref"], admit_claim=nullcontext(True))
    assert v3_res["state"] == "complete", v3_res
    v3_cand = v3_res["candidates"][0]["candidate_ref"]
    adoption_service(case.conn).adopt(v3_cand, adopt_preview(case, v3_cand), "r6-b5-v3-adopt-0001", INTENT)
    assert v2 == 2
    b5_settings = case.settings(
        "B2", "B5", start_date="2026-09-09", end_date="2026-09-15",
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-11T00:00:00"},
    )
    b5_pf = PreflightService(case.conn).evaluate_input(b5_settings, material_day=date.today().isoformat()).data
    by_op = {row["sequence"]: row for row in b5_pf["tasks"] if row["batch_id"] == "B5"}
    assert by_op[1]["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in by_op[1]["issues"]}
    assert by_op[2]["status"] == "skipped"
    assert by_op[2]["held"] is None
    assert "predecessor_excluded" in {item["code"] for item in by_op[2]["issues"]}
    blocker_codes = {item["code"] for item in b5_pf["blockers"]}
    assert "execution_resource_interval_unknown" in blocker_codes
    assert "operation_blocked" not in blocker_codes
    assert b5_1 != b5_2

    # 2. O1 停用/离岗后预设 M2/O1 的 B3：失效预设 O1 被归约为 None，自动替补到 M2/O2，预检/受理放行且同快照只扫 1 次 outside。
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
    b3_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(b3_acc["run_ref"], admit_claim=nullcontext(True))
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
    b4_pf = PreflightService(case.conn).evaluate_input(b4_settings, material_day=date.today().isoformat()).data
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


def test_backdated_unproven_blocks_point_work_across_preflight_admission_solver_adoption_and_trial(candidate_case):
    """Q1 统一口径：范围外 unproven 资源对真零工时点事件在预检、受理、求解、候选采用、试调五处一致阻断。"""
    from dataclasses import replace

    from core.models.workbench_run_adoption import CandidateAdoptionBlocked
    from core.models.workbench_run_compute import CandidateRunInputError
    from core.services.scheduler.run.schedule_payload_contract import arrangement_row
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.candidate_adoption_constraints import validate_adoption_constraints
    from core.services.workbench.run.input import prepare_solver_input
    from core.services.workbench.run.input_runtime import prepare_solver_resources
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_compute_support import prepare_run_input
    from tests.workbench.trial_support import change as trial_change
    from tests.workbench.trial_support import create as trial_create

    case = candidate_case
    _setup_backdated_unproven_m1_o1(case)
    case.batch("B_PT_BAD")
    case.operation("B_PT_BAD", setup_hours=0, unit_hours=0, machine_id="M1", operator_id="O1")
    case.batch("B_PT_OK")
    pt_ok = case.operation("B_PT_OK", setup_hours=0, unit_hours=0, machine_id="M2", operator_id="O2")
    case.conn.commit()

    # 1. 预检 + 2. 受理预览：指派给 unproven M1/O1 的真零工时点事件一致阻断。
    bad_settings = case.settings("B2", "B_PT_BAD", start_date="2026-09-09")
    bad_pf = PreflightService(case.conn).evaluate_input(bad_settings, material_day=date.today().isoformat()).data
    bad_task = next(row for row in bad_pf["tasks"] if row["batch_id"] == "B_PT_BAD")
    assert bad_task["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in bad_task["issues"]}
    assert "operation_blocked" not in {item["code"] for item in bad_pf["blockers"]}
    bad_preview = run_service(case.conn).preview(admit_preflight_input_token(case.preflight(bad_settings)), now=RUN_NOW)
    assert "execution_resource_interval_unknown" in {
        item["code"] for item in bad_preview["write_context"]["blocked_reasons"]
    }

    # 3. 求解资源准备：直接走 prepare_solver_resources 同样阻断。
    bad_business = prepare_run_input(case.conn, bad_settings, case.projections("B2", "B_PT_BAD", start_date="2026-09-09"))
    with pytest.raises(CandidateRunInputError) as solver_err:
        prepare_solver_resources(bad_business, prepare_solver_input(bad_business))
    assert solver_err.value.code == "execution_resource_interval_unknown"

    # 4. 候选采用 + 5. 试调：先在 M2/O2 生成合法点事件候选，改指派到 M1/O1 在采用复核与试调中一致阻断。
    ok_settings = case.settings("B2", "B_PT_OK", start_date="2026-09-09")
    ok_acc = case.accept(key="r6-pt-ok-accept-0001", settings=ok_settings)
    ok_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(ok_acc["run_ref"], admit_claim=nullcontext(True))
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
    moved = trial_change(
        case, draft, start=draft["tasks"][pt_index]["start"], machine="M1", operator="O1",
        task=pt_index, key="r6-pt-trial-move-001",
    )["data"]
    assert "execution_resource_interval_unknown" in {item["code"] for item in moved["validation"]["issues"]}


def test_deferred_piece_batch_keeps_ordinary_batch_dispatch_mode_and_predecessors(candidate_case):
    """Q2：整批待料的分件批次未进入 algo_ops 时，不把同选普通批次的 batch_order/off 强制切为 sgs。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.run.input import prepare_solver_input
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
    solver_input = prepare_solver_input(business)
    assert business.piece_scope is not None
    assert [op.id for op in business.algo_ops] == [b2]
    assert business.config.dispatch_mode == "batch_order"
    assert business.config.graph_analysis_mode == "off"
    assert solver_input.predecessors == {}

    accepted = case.accept(key="r6-q2-deferred-piece", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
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
    with PreflightFacts.open(case.conn) as facts:
        prepared = PreflightService(case.conn).evaluate_prepared(
            run_input, facts=facts, material_day=date.today().isoformat()
        )
        assert prepared.data["blockers"] == [], prepared.data["blockers"]
        expected = select_scope(facts, run_input.settings["batch_refs"])
        with monkeypatch.context() as patch:
            selected = PreflightFacts.selected

            def counted(self, refs):
                reads.append("selected")
                return selected(self, refs)

            def rebuilt(*_args):
                raise AssertionError("admission must reuse the preflight's piece scope")

            patch.setattr(PreflightFacts, "selected", counted)
            patch.setattr(business_input, "build_piece_adoption_scope", rebuilt)
            admission = prepare_candidate_admission(case.conn, prepared=prepared)
    assert admission.issues == (), admission.issues
    assert reads == []
    assert expected.piece_scope is not None
    assert prepared.selection.piece_scope == expected.piece_scope
    business = admission.business_input
    assert business.piece_scope is prepared.selection.piece_scope
    assert business.predecessors[b2] == ()


def test_scoped_auto_pairs_and_reachable_operation_field_gaps(candidate_case, monkeypatch):
    """R9 OD-1 & M4-1：公开入口可达的工序字段缺口按规范阻断分类；
    ProvenAutoPairChecker 仅查询相关工种活跃设备链接涉及的操作员资格。"""
    from core.services.workbench.run.input_execution import ProvenAutoPairChecker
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
        ext_days=2,
    )
    case.conn.commit()

    data = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2", start_date="2026-09-09"),
        material_day="2026-09-09",
    ).data
    b2_op = next(item for item in data["tasks"] if item["batch_id"] == "B2")
    assert b2_op["status"] == "blocked"
    assert "supplier_missing" in {item["code"] for item in b2_op["issues"]}
    blocker_codes = {item["code"] for item in data["blockers"]}
    assert "operation_blocked" in blocker_codes

    # ProvenAutoPairChecker 指定 required_op_type_ids={'T1'} 时，绝不查询仅连 T2 设备 M3 的操作员 O3。
    from core.services.workbench.facts.production_capture import ProductionFactsCapture

    resource_facts = ProductionFactsCapture(case.conn).resource_facts()
    seen_operator_ids = []
    original_qualifications = resource_facts.qualifications_for

    def spy_qualifications(operator_ids):
        seen_operator_ids.append(frozenset(operator_ids))
        return original_qualifications(operator_ids)

    monkeypatch.setattr(resource_facts, "qualifications_for", spy_qualifications)
    checker = ProvenAutoPairChecker(resource_facts, required_op_type_ids=frozenset({"T1"}))
    assert seen_operator_ids and all("O3" not in batch for batch in seen_operator_ids)
    assert checker.has_pair("T1", machine_id=None, operator_id=None) is True
    assert checker.has_pair("T2", machine_id=None, operator_id=None) is False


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
    v1_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
    pf_selected = PreflightService(case.conn).evaluate_input(hold_settings, material_day="2026-09-09").data
    overlap_blockers = [
        item for item in pf_selected["blockers"] if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(overlap_blockers) == 1, pf_selected["blockers"]
    assert overlap_blockers[0]["batch_id"] == "B2"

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
    pf_outside = PreflightService(case.conn).evaluate_input(hold_outside, material_day="2026-09-09").data
    outside_overlaps = [
        item for item in pf_outside["blockers"] if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(outside_overlaps) == 1, pf_outside["blockers"]
    assert outside_overlaps[0]["batch_id"] == "B2"

    # 3. 取消不重排时段后，B2 可重排避开实占，预检不再报 locked_execution_resource_overlap。
    no_hold = case.settings("B1", "B2", "B3", start_date="2026-09-09", end_date="2026-09-15", hold_window=None)
    pf_clear = PreflightService(case.conn).evaluate_input(no_hold, material_day="2026-09-09").data
    assert pf_clear["blockers"] == [], pf_clear["blockers"]
    assert b3 > 0


def test_preflight_operation_blocked_carries_operation_code_and_ref(job_case):
    """工序级阻断原因（operation_blocked）同时携带唯一业务键 operation_code 与命令身份 operation_ref。"""
    from tests.workbench.preflight_support import create_app

    case = job_case
    case.batch("B3", quantity=2, due_date="2026-09-20")
    case.operation("B3", seq=1, op_code="B3-10", machine_id="M1", operator_id="O1", unit_hours=None, setup_hours=None)
    case.conn.commit()
    client = create_app(case.conn).test_client()
    gap_res = client.post(BASE, json=case.settings("B3"))
    assert gap_res.status_code == 200, gap_res.get_data(as_text=True)
    pf_gap = gap_res.get_json()["data"]
    op_blockers = [item for item in pf_gap["blockers"] if item["code"] == "operation_blocked"]
    assert len(op_blockers) == 1
    assert op_blockers[0]["operation_code"] == "B3-10"
    assert op_blockers[0]["operation_ref"] == pf_gap["tasks"][0]["operation_ref"]


def test_invalid_material_stage_binding_blocks_preflight_and_input_preserving_protected_ops(candidate_case):
    """MAJOR-1：开启齐套检查时，跨批用料绑定阻断整次预检与 prepare_business_input（混入正常批同样阻断），且保留已报工保护标记。"""
    from core.models.workbench_preflight import admit_preflight_input
    from core.models.workbench_run_compute import CandidateRunInputError
    from core.services.workbench.facts.production_capture import resolve_active_scope
    from core.services.workbench.run.input import prepare_business_input, select_scope
    from core.services.workbench.run.jobs_facts import closure_projections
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
    op_b1_2 = case.operation("B1", seq=2, op_code="B1-20", machine_id="M1", operator_id="O1", unit_hours=1)
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2 = case.operation("B2", seq=1, op_code="B2-10", machine_id="M2", operator_id="O2", unit_hours=1)
    case.conn.commit()
    # 先对 B1 第一道工序报工开工，验证已报工工序保持 protected，未开工工序置 blocked。
    accepted = case.accept(key="r7-major1-v1-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
    pf_data = PreflightService(case.conn).evaluate_input(checked_settings, material_day="2026-09-09").data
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
    with PreflightFacts.open(case.conn) as facts:
        facts.capture.bind_scope(resolve_active_scope(case.conn, batch_refs=checked_settings["batch_refs"]))
        selection = select_scope(facts, checked_settings["batch_refs"])
        closure = closure_projections(facts, {"B1": [case.op_id, op_b1_2], "B2": [op_b2]})
        with pytest.raises(CandidateRunInputError) as rejected:
            prepare_business_input(
                case.conn, admit_preflight_input(checked_settings), closure, facts=facts, selection=selection
            )
    assert rejected.value.reason == "material_stage_invalid"
    assert rejected.value.issues[0]["batch_id"] == "B1"

    # 3. ready_check=False 时不阻断（不报 material_stage_invalid）。
    unchecked_settings = case.settings("B1", "B2", ready_check=False, material_strategy="strict")
    pf_unchecked = PreflightService(case.conn).evaluate_input(unchecked_settings, material_day="2026-09-09").data
    assert not any(item["code"] == "material_stage_invalid" for item in pf_unchecked["blockers"])
    assert any(item["batch_id"] == "B1" for item in pf_unchecked["unready_batches"])


def test_same_request_admission_reuses_parsed_ready_date_and_rejects_invalid_protected_batch(candidate_case, monkeypatch):
    """OD-08：同次预检→受理复用 PreparedPreflight.ready_dates_by_batch，且真实已报工受保护批次的非法齐套日仍被受理拒绝。"""
    from core.models.workbench_preflight import admit_preflight_input
    from core.services.workbench.facts import run_input_rows
    from core.services.workbench.run import input as input_mod
    from core.services.workbench.run import preflight as preflight_mod
    from core.services.workbench.run.input_admission import prepare_candidate_admission
    from core.services.workbench.run.preflight_facts import PreflightFacts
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
    case.operation("B2", seq=1, op_code="B2-10", machine_id="M2", operator_id="O2", unit_hours=1)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.commit()

    # 先对 B1 排产采用并登记真实完工报工，使其真正成为已报工受保护批次（完工时间晚于排产起日 00:00，未结案退出）。
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-15")
    accepted = case.accept(key="od08-protected-v1-0001", settings=settings)
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
    with PreflightFacts.open(case.conn) as facts:
        prepared = preflight_mod.PreflightService(case.conn).evaluate_prepared(
            admit_preflight_input(settings), facts=facts, material_day="2026-09-09"
        )
        assert prepared.data["blockers"] == []
        statuses = {row["batch_id"]: row["status"] for row in prepared.data["tasks"]}
        assert statuses == {"B1": "protected", "B2": "eligible"}
        assert prepared.ready_dates_by_batch == {"B1": ("2026-09-09", False), "B2": ("2026-09-10", False)}
        admission = prepare_candidate_admission(case.conn, prepared=prepared)
        assert admission.issues == () and admission.business_input is not None
        assert admission.business_input.batches["B1"].ready_date == "2026-09-09"
        assert admission.business_input.batches["B2"].ready_date == "2026-09-10"
    assert len(calls) == 2 and set(calls) == {"B1", "B2"}

    # 2. 非法齐套日挂在真实已报工受保护批次 B1 上：预检因 B1 受保护跳过行级阻断，同次受理复用 (None, True) 真实拒收。
    calls.clear()
    case.conn.execute("UPDATE Batches SET ready_date='not-a-date' WHERE batch_id='B1'")
    case.conn.commit()
    with PreflightFacts.open(case.conn) as facts:
        prepared_bad = preflight_mod.PreflightService(case.conn).evaluate_prepared(
            admit_preflight_input(settings), facts=facts, material_day="2026-09-09"
        )
        assert prepared_bad.data["blockers"] == []
        statuses_bad = {row["batch_id"]: row["status"] for row in prepared_bad.data["tasks"]}
        assert statuses_bad == {"B1": "protected", "B2": "eligible"}
        assert prepared_bad.ready_dates_by_batch == {"B1": (None, True), "B2": ("2026-09-10", False)}
        admission_bad = prepare_candidate_admission(case.conn, prepared=prepared_bad)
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
                    "confirmed": True,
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
            "confirm_zero_unit_hours": False,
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

    detail_before_sync = client.get(f"{batch_base}/{batch_ref}")
    assert detail_before_sync.status_code == 200, detail_before_sync.get_json()
    snap_ref = detail_before_sync.get_json()["meta"]["snapshot_ref"]
    sync_prev = client.post(f"{batch_base}/{batch_ref}/sync-preview", json={"input": {}, "snapshot_ref": snap_ref})
    assert sync_prev.status_code == 200, sync_prev.get_json()
    sync_data = sync_prev.get_json()["data"]
    sync_conf = client.post(
        f"{batch_base}/{batch_ref}/sync-confirm",
        json={
            "request_key": "major1-batch-sync",
            "write_token": sync_data["write_context"]["write_token"],
            "input": {"preview_ref": sync_data["preview_ref"]},
        },
    )
    assert sync_conf.status_code == 200 and sync_conf.get_json()["result"] == "committed", sync_conf.get_json()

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
    stored_payload = dict(norm_in, time_budget_seconds=10)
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
