"""Lock-free adoption checks, concurrent single-commit adoption and direct ScheduleHistory recording."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.history.queries import read_history_all
from core.shared.refs import new_ref
from data.repositories.schedule_plan_query_repo import official_adoption_entry
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_BASE as BASE
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_KEY as KEY
from tests.workbench.wb_run_support import (
    assert_adoption_write_pre_encoded,
    candidate,
    compute,
    compute_two_objectives,
    observe_adoption_encodings,
)
from tests.workbench.wb_run_support import candidate_adopt_api as api
from tests.workbench.wb_run_support import candidate_adopt_preview as preview
from tests.workbench.wb_run_support import candidate_adopt_service as service
from tests.workbench.wb_run_support import candidate_adopt_snapshot as snapshot
from tests.workbench.wb_run_support import candidate_case as _case  # noqa: F401
from tests.workbench.wb_run_support import candidate_connect as connect


def test_candidate_adoption_write_lock_encodes_no_schedule_instant(candidate_case, monkeypatch):
    """候选采用的排程行时间列与计划归档 JSON 都在写锁外编好，写锁内除操作日志外零 JSON 与零时间编码；落库字段自洽。"""
    case = candidate_case
    case.operation(seq=2)
    case.conn.commit()
    ref = candidate(case)
    preview(case, ref)
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        adopted = service(case.conn).adopt(ref, KEY, INTENT)
    assert adopted["ok"] and "replayed" not in adopted, adopted
    assert_adoption_write_pre_encoded(case.conn, log, adopted, KEY)


def test_two_connections_concurrently_adopt_same_candidate_commits_once(candidate_case):
    case = candidate_case
    ref = candidate(case)
    preview(case, ref)
    barrier = Barrier(2)

    def adopt(idx: int):
        conn = connect(case.path)
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                try:
                    return ("ok", service(conn).adopt(ref, f"{KEY}-{idx}", INTENT))
                except WorkbenchCommandRejected as exc:
                    return ("rejected", exc.code)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(adopt, idx) for idx in range(2)]
        results = [future.result(timeout=15) for future in futures]
    outcomes = sorted(tag for tag, _ in results)
    assert outcomes == ["ok", "rejected"], results
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1
    assert case.conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0] == 1


def test_adoption_writes_schedule_history_and_dual_timeline_decision_history(candidate_case):
    """正式采用直接落盘 ScheduleHistory(plan_ref, receipt_ref, committed_at_utc)，双线决策历史返回 plan:<48hex>。"""
    case = candidate_case
    _run_ref, refs = compute_two_objectives(case)
    ref = refs[0]
    preview(case, ref)
    adopted = service(case.conn).adopt(ref, KEY, INTENT)
    assert adopted["ok"] and "replayed" not in adopted, adopted
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]

    head = case.conn.execute(
        "SELECT version, plan_ref, source_kind, source_ref, receipt_ref, committed_at_utc "
        "FROM ScheduleHistory WHERE request_key=?",
        (KEY,),
    ).fetchone()
    assert head is not None
    assert (head["plan_ref"], head["source_kind"], head["source_ref"], head["receipt_ref"]) == (
        plan_ref,
        "candidate_adoption",
        ref,
        adopted["receipt_ref"],
    )
    assert head["committed_at_utc"].endswith("Z")

    entry = official_adoption_entry(case.conn, source_kind="candidate_adoption", ref_value=ref)
    assert entry is not None and entry["receipt_ref"] == adopted["receipt_ref"]

    history = read_history_all(case.conn, {"timeline": "official"})
    assert len(history["entries"]) == 1
    official_entry = history["entries"][0]
    assert official_entry["entry_ref"] == "plan:" + plan_ref
    assert official_entry["identity"]["plan_ref"] == plan_ref


def test_candidate_preview_route_is_read_only_and_adoption_writes_schedule_history(candidate_case):
    case = candidate_case
    ref = candidate(case)
    before = snapshot(case.conn)

    read_only = [True]

    def switched_connection(path):
        conn = connect(path)
        if read_only[0]:
            conn.execute("PRAGMA query_only=ON")
        return conn

    client = api(case, connection_factory=switched_connection)
    preview_response = client.post(BASE + ref + "/adopt-preview", json={})
    assert preview_response.status_code == 200, preview_response.get_data(as_text=True)
    assert preview_response.headers["Cache-Control"] == "no-store"
    preview_payload = preview_response.get_json()
    assert set(preview_payload["meta"]) == {"as_of"} and "." not in preview_payload["meta"]["as_of"]
    assert "data_context_ref" not in preview_payload["data"]
    assert preview_payload["data"]["capabilities"]["scheduling.candidate.adopt"] is True
    preview_ref = preview_payload["data"]["preview_ref"]
    assert isinstance(preview_ref, str) and len(preview_ref) == 32
    assert snapshot(case.conn) == before

    with pytest.raises(WorkbenchCommandRejected) as missing:
        service(case.conn).preview("f" * 48)
    assert missing.value.code == "entity_not_found" and missing.value.status == 404

    read_only[0] = False
    adopt_response = client.post(
        BASE + ref + "/adopt",
        json={"request_key": KEY, "input": {"preview_ref": preview_ref, **INTENT}},
    )
    assert adopt_response.status_code == 200, adopt_response.get_data(as_text=True)
    adopted = adopt_response.get_json()
    assert adopted["ok"] and "replayed" not in adopted
    head = case.conn.execute(
        "SELECT plan_ref, receipt_ref, committed_at_utc FROM ScheduleHistory WHERE request_key=?", (KEY,)
    ).fetchone()
    assert head["plan_ref"] == adopted["data"]["official_plan"]["plan_ref"]
    assert head["receipt_ref"] == adopted["receipt_ref"]
    assert head["committed_at_utc"].endswith("Z")


@pytest.mark.parametrize("failure", [KeyError("missing internal field"), TypeError("invalid internal call")])
def test_internal_adoption_proof_errors_remain_system_failures(candidate_case, monkeypatch, failure):
    from datetime import datetime

    from core.services.workbench.run import candidate_adoption_validation

    case = candidate_case
    ref = candidate(case)

    def broken_proof(*args, **kwargs):
        raise failure

    monkeypatch.setattr(candidate_adoption_validation, "validate_adoption_constraints", broken_proof)
    with pytest.raises(type(failure)) as raw:
        candidate_adoption_validation.validate_adoption(case.conn, ref, clock=datetime.now)
    assert raw.value is failure
    with pytest.raises(type(failure)) as preview_failure:
        service(case.conn).preview(ref)
    assert preview_failure.value is failure
    response = api(case).post(BASE + ref + "/adopt-preview", json={})
    assert response.status_code == 500 and response.get_json()["error"]["code"] == "storage_failure"
    assert case.conn.execute("SELECT COUNT(*) FROM Schedule").fetchone()[0] == 0


def test_adoption_records_the_operation_type_name_as_the_run_archived_it(candidate_case):
    # 工种名与资源名同一准入：合法名称首尾的空白原样写进正式计划，不裁剪。
    case = candidate_case
    case.conn.execute("UPDATE OpTypes SET name=' Turning ' WHERE op_type_id='T1'")
    case.conn.commit()
    ref = candidate(case)
    preview(case, ref)
    service(case.conn).adopt(ref, KEY, INTENT)
    assert [row[0] for row in case.conn.execute("SELECT DISTINCT op_type_label FROM Schedule")] == [" Turning "]


def test_http_candidate_adopt_invalid_ref_returns_400(candidate_case):
    case = candidate_case
    client = api(case)
    invalid_ref_resp = client.post(
        BASE + "not-a-valid-ref/adopt",
        json={"request_key": KEY, "input": {"preview_ref": "a" * 32, **INTENT}},
    )
    assert invalid_ref_resp.status_code == 400
    invalid_payload = invalid_ref_resp.get_json()
    assert invalid_payload["committed"] is False
    assert "result_target" not in invalid_payload["error"]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("reason", " ", "采用原因不能为空、超过 1000 字或包含无效字符。"),
        ("declared_operator", "x" * 101, "经办人不能为空、超过 100 字或包含无效字符。"),
    ],
)
def test_http_candidate_adopt_rejection_points_at_the_reason_or_operator_field(candidate_case, field, value, message):
    case = candidate_case
    ref = candidate(case)
    client = api(case)
    preview_ref = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["preview_ref"]
    before = snapshot(case.conn)
    response = client.post(
        BASE + ref + "/adopt",
        json={"request_key": KEY, "input": {"preview_ref": preview_ref, **INTENT, field: value}},
    )
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    assert (error["code"], error["message"], error["fields"]) == (
        "invalid_input",
        message,
        [{"path": field, "message": message}],
    )
    assert snapshot(case.conn) == before


def test_http_candidate_adopt_without_reason_records_one_default_note_in_history(candidate_case):
    import json

    case = candidate_case
    ref = candidate(case)
    client = api(case)
    preview_ref = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["preview_ref"]
    response = client.post(
        BASE + ref + "/adopt",
        json={"request_key": KEY, "input": {"preview_ref": preview_ref, "declared_operator": " 计划员 "}},
    )
    assert response.status_code == 200, response.get_json()
    admitted = {"reason": "正式采用排产方案", "declared_operator": "计划员"}
    head = case.conn.execute(
        "SELECT reason, declared_operator, receipt_ref FROM ScheduleHistory WHERE request_key=?", (KEY,)
    ).fetchone()
    assert (head["reason"], head["declared_operator"]) == (admitted["reason"], admitted["declared_operator"])
    assert head["receipt_ref"] == response.get_json()["receipt_ref"]
    logged = json.loads(
        case.conn.execute("SELECT detail FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0]
    )
    assert (logged["reason"], logged["declared_operator"]) == (admitted["reason"], admitted["declared_operator"])


def test_http_candidate_adopt_rejects_the_retired_confirm_key(candidate_case):
    case = candidate_case
    ref = candidate(case)
    client = api(case)
    preview_ref = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["preview_ref"]
    before = snapshot(case.conn)
    response = client.post(
        BASE + ref + "/adopt",
        json={"request_key": KEY, "input": {"preview_ref": preview_ref, **INTENT, "confirm": True}},
    )
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"]["code"] == "invalid_input"
    assert snapshot(case.conn) == before


def test_one_adoption_records_one_reading_of_the_app_clock(candidate_case):
    import json
    from datetime import datetime, timedelta

    from web.runtime_host import install_wall_clock

    case = candidate_case
    ref = candidate(case)
    client = api(case)
    preview_ref = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["preview_ref"]
    readings = []

    def clock():
        # Every reading moves one second on, crossing midnight after the first.
        readings.append(datetime(2026, 10, 7, 23, 59, 59, 900000) + timedelta(seconds=len(readings)))
        return readings[-1]

    install_wall_clock(case.app, clock)
    response = client.post(
        BASE + ref + "/adopt",
        json={"request_key": KEY, "input": {"preview_ref": preview_ref, **INTENT}},
    )
    assert response.status_code == 200, response.get_json()
    assert len(readings) == 1
    head = case.conn.execute("SELECT adopted_at FROM ScheduleHistory ORDER BY version DESC LIMIT 1").fetchone()[0]
    logged = json.loads(
        case.conn.execute("SELECT detail FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0]
    )["adopted_at"]
    assert head == logged == "2026-10-07T23:59:59"


def test_candidate_adoption_disabled_rejects_bad_preview_ref_with_stale_write_before_409(candidate_case):
    """BM-5：候选采用未开通时，坏 preview_ref 先返 409 stale_write，合法预检才返 409 candidate_adoption_not_connected。"""
    case = candidate_case
    ref = candidate(case)
    valid_preview = api(case, enabled=True).post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]
    valid_ref = valid_preview["preview_ref"]
    assert isinstance(valid_ref, str) and len(valid_ref) == 32

    case.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = False
    disabled_client = case.app.test_client()
    bad_resp = disabled_client.post(
        BASE + ref + "/adopt",
        json={"request_key": "bm5-cand-bad-ref-01", "input": {"preview_ref": "z" * 32, **INTENT}},
    )
    assert (bad_resp.status_code, bad_resp.get_json()["error"]["code"]) == (409, "stale_write")
    disabled_resp = disabled_client.post(
        BASE + ref + "/adopt",
        json={"request_key": "bm5-cand-valid-ref-01", "input": {"preview_ref": valid_ref, **INTENT}},
    )
    assert (disabled_resp.status_code, disabled_resp.get_json()["error"]["code"]) == (
        409,
        "candidate_adoption_not_connected",
    )


def test_candidate_adoption_uses_live_wall_clock_and_surfaces_wip_eta_expired(candidate_case):
    """A1：10:00 受理、ETA 11:00 的续占候选在 10:30 预览签预检成功；跨过 ETA 至 12:00 后预览阻断不签预检，
    持 10:30 有效 preview_ref 在 12:00 HTTP 确认返 409 wip_eta_expired 且零写入（不吞成 candidate_constraint_unproven）。"""
    from datetime import datetime

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.wb_run_support import run_job_service as run_service
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
    from web.runtime_host import install_wall_clock

    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.commit()
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")

    v1_ref = candidate(case, settings)
    preview(case, v1_ref)
    v1 = service(case.conn).adopt(v1_ref, "a1-eta-v1-adopt-0001", INTENT)["data"]["official_plan"]
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    v1_task_ref = case.task(v1["version"], case.op_id)
    created = case.command(
        "create",
        v1_task_ref,
        {
            "actual_start": "2026-09-09T09:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "report_ref": new_ref(),
            "expected_summary": {
                "task_ref": v1_task_ref,
                "execution_state": "unreported",
                "active_report_count": 0,
                "known_completed_quantity": 0,
                "unknown_quantity_count": 0,
                "open_pause_ref": None,
            },
        },
    )
    assert created["result"] == "committed", created
    eta_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 30)
    ).set_finish_estimate(
        op_ref,
        {
            "task_ref": case.task(v1["version"], case.op_id),
            "execution_state": "started",
            "previous_estimated_finish_at": None,
            "estimated_finish_at": "2026-09-09T11:00:00",
            "declared_operator": "调度员",
        },
        request_key="a1-eta-set-req-0001",
    )
    assert eta_res["result"] == "committed", eta_res

    t_accept = datetime(2026, 9, 9, 10, 0)
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=t_accept)
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)
    rsvc = run_service(case.conn, clock=lambda: t_accept)
    run_prev = rsvc.preview(admit_preflight_input_token(input_ref), now=t_accept)
    assert run_prev["capabilities"]["scheduling.run"] is True, run_prev
    bundle = rsvc.prepare_bundle(input_ref, run_ref=new_ref(), request_key="a1-eta-run-req-0001")
    computed = WorkbenchRunWorker(str(case.path), clock=lambda: t_accept, solve_host=SHARED_SOLVE_HOST).execute_bundle(
        bundle
    )
    assert computed.state == "complete", computed
    cand_ref = computed.public_head["candidates"][0]["candidate_ref"]

    now_box = [datetime(2026, 9, 9, 10, 30)]
    client = api(case)
    install_wall_clock(case.app, lambda: now_box[0])

    # 10:30 未过 ETA 11:00：预览通过并签 preview_ref。
    ok_resp = client.post(BASE + cand_ref + "/adopt-preview", json={})
    assert ok_resp.status_code == 200, ok_resp.get_json()
    ok_data = ok_resp.get_json()["data"]
    assert ok_data["validation"]["can_adopt"] is True, ok_data
    valid_preview_ref = ok_data["preview_ref"]
    assert valid_preview_ref

    # 墙钟推进到 12:00（跨过 ETA 11:00）：预览阻断且不签 preview_ref，精准透出 wip_eta_expired 与现场处置提示。
    now_box[0] = datetime(2026, 9, 9, 12, 0)
    blocked_prev = client.post(BASE + cand_ref + "/adopt-preview", json={})
    assert blocked_prev.status_code == 200, blocked_prev.get_json()
    blocked_data = blocked_prev.get_json()["data"]
    assert blocked_data["validation"]["status"] == "blocked"
    assert blocked_data["validation"]["can_adopt"] is False
    assert blocked_data["preview_ref"] is None
    assert blocked_data["validation"]["issues"][0]["code"] == "wip_eta_expired"
    assert "预计完工已过" in blocked_data["validation"]["issues"][0]["message"]

    # 持 10:30 有效 preview_ref 在 12:00 直接确认采用：HTTP 409 wip_eta_expired，零写入。
    before = snapshot(case.conn)
    expired_adopt = client.post(
        BASE + cand_ref + "/adopt",
        json={"request_key": "a1-eta-adopt-expired-0001", "input": {"preview_ref": valid_preview_ref, **INTENT}},
    )
    assert expired_adopt.status_code == 409, expired_adopt.get_json()
    err = expired_adopt.get_json()["error"]
    assert err["code"] == "wip_eta_expired"
    assert "预计完工已过" in err["message"]
    assert snapshot(case.conn) == before


def test_storage_query_failure_is_not_a_business_rejection_of_the_plan():
    """R10-A1：仓储把 SQLite 错误包成 ``DB_QUERY_ERROR``；采用复核与排产终态的分类都不把它当业务拒绝，照常按存储失败上抛。"""
    from core.errors import AppError, ErrorCode
    from core.models.workbench_run_adoption import adoption_business_rejection
    from core.services.workbench.facts.run_history_projection import business_failure

    storage = AppError(ErrorCode.DB_QUERY_ERROR, "数据库执行失败，请查看日志。")
    assert (adoption_business_rejection(storage), business_failure(storage)) == (False, None)
    # 对照：排产冲突是业务拒绝。
    message = "要原样保留的前道原安排晚于同批后道的开工时间，本次没有写入新排程。请刷新后核对前后道安排与报工。"
    conflict = AppError(ErrorCode.SCHEDULE_CONFLICT, message, details={"reason": "locked_predecessor_finish_conflict"})
    assert (adoption_business_rejection(conflict), business_failure(conflict)) == (
        True,
        {"code": "locked_predecessor_finish_conflict", "message": message},
    )


@pytest.mark.parametrize(
    "drifts,expected",
    [
        pytest.param(1, "committed", id="one-drift-recomputes-once"),
        pytest.param(2, "snapshot_stale", id="two-drifts-stale"),
    ],
)
def test_adoption_validates_holding_no_sqlite_lock_and_settles_concurrent_writes(
    candidate_case, monkeypatch, drifts, expected
):
    """回滚日志（DELETE）模式下采用停在第二阶段（完整复核，不开事务）时不持任何 SQLite 锁：第二条连接 200ms 忙等的
    BEGIN IMMEDIATE→改备注→COMMIT 立即成功。放行后库已变就重读重核一轮再采用；两轮都变按 409 snapshot_stale 拒绝，
    正式计划、回执与历史零写入。每一轮第二阶段（新鲜度复核、写票快照核对、完整复核与备好正式计划和历史摘要）从读事务
    封存到预取结束都不发一条 SQL：范围外报工与按需的停机已在第一阶段读完。"""
    import threading

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.commands import WorkbenchCommandService
    from core.services.workbench.run import candidate_adoption

    case = candidate_case
    ref = candidate(case)
    preview(case, ref)
    pauses = [(threading.Event(), threading.Event()) for _ in range(2)]
    seen = []
    load = candidate_adoption.load_adoption
    execute_prefetched = WorkbenchCommandService.execute_prefetched

    def phase_two_from_sealed_read(conn, candidate_ref, *, clock):
        loaded = load(conn, candidate_ref, clock=clock)
        if conn is case.conn:
            window = []
            seen.append(
                {
                    "transaction": has_active_transaction_on_current_thread(),
                    "in_transaction": case.conn.in_transaction,
                    "sql": window,
                }
            )
            if len(seen) <= drifts:
                paused, resume = pauses[len(seen) - 1]
                paused.set()
                assert resume.wait(timeout=10), "the concurrent writer did not finish"
            case.conn.set_trace_callback(window.append)
        return loaded

    def phase_two_ends_with_prefetch(self, *, prefetch, **command):
        def traced_prefetch():
            try:
                return prefetch()
            finally:
                if self.conn is case.conn:
                    case.conn.set_trace_callback(None)

        return execute_prefetched(self, prefetch=traced_prefetch, **command)

    monkeypatch.setattr(candidate_adoption, "load_adoption", phase_two_from_sealed_read)
    monkeypatch.setattr(WorkbenchCommandService, "execute_prefetched", phase_two_ends_with_prefetch)
    outcome = {}

    def run_adopt():
        with case.app.app_context():
            try:
                outcome["result"] = service(case.conn).adopt(ref, KEY, INTENT)
            except WorkbenchCommandRejected as exc:
                outcome["error"] = exc

    with closing(connect(case.path)) as other:
        other.execute("PRAGMA busy_timeout=200")
        assert {conn.execute("PRAGMA journal_mode").fetchone()[0] for conn in (case.conn, other)} == {"delete"}
        worker = threading.Thread(target=run_adopt)
        worker.start()
        for round_number, (paused, resume) in enumerate(pauses[:drifts], start=1):
            assert paused.wait(timeout=10), "the adoption did not reach its validation"
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE Batches SET remark=? WHERE batch_id='B1'", (f"第 {round_number} 轮并发改备注",))
            other.execute("COMMIT")
            settled = snapshot(other)
            resume.set()
        worker.join(timeout=20)
    assert not worker.is_alive()
    # 每一轮都真的停在了第二阶段：采用线程没有事务，整段第二阶段这条连接一条 SQL 也没发；一轮漂移时第二轮照常提交，
    # 它的第二阶段同样零 SQL。
    assert seen == [{"transaction": False, "in_transaction": False, "sql": []}] * 2
    if expected == "committed":
        assert outcome["result"]["result"] == "committed" and "replayed" not in outcome["result"]
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1
    else:
        assert (outcome["error"].code, outcome["error"].status) == ("snapshot_stale", 409)
        # 最后一次并发提交之后采用什么都没写。
        assert snapshot(case.conn) == settled
    assert not case.conn.in_transaction


def test_zero_duration_point_adoption_calendar_boundary_and_actual_replay(candidate_case):
    """S8 真实发布与采用边界行为：
    1. 零工时自制工序经真实求解产出点事件（start_us == end_us）并正常采用发布为 V1；
    2. 仅含该未完工零工时工序的候选在班表改至 10:00–18:00 后，其 08:00 点落到班外被采用复核拒收
       （candidate_constraint_unproven，源自 point_calendar_conflict）；
    3. 经真实报工原样记录 08:00 零工时完工实绩后，在 10:00–18:00 新班表下与正常工时批次 B2 一起重算并采用为 V2：
       已完工零工时点事件原样重放不受新班表阻挡（保留 08:00 点时刻），B2 正常工序按新班表排入 10:00 起。"""
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    # 1. 仅含零工时自制点事件的批次 B1 真实求解 + 采用发布为 V1
    _, refs_v1 = compute(case, key="s8-point-v1-run-0001")
    cand_v1 = refs_v1[0]
    preview(case, cand_v1)
    adopted_v1 = service(case.conn).adopt(cand_v1, "s8-point-v1-adopt-01", INTENT)
    assert adopted_v1["ok"] and "replayed" not in adopted_v1, adopted_v1

    start_us, end_us, task_ref = case.conn.execute(
        "SELECT start_us, end_us, task_ref FROM Schedule WHERE version=1 AND op_id=?",
        (case.op_id,),
    ).fetchone()
    assert start_us == end_us

    # 2. 生成一份未完工零工时候选（仅含 B1 的 08:00 点事件），随后把班表改到 10:00–18:00 -> 点事件落到班外被拒收
    _, refs_unreported = compute(case, key="s8-point-offshift-run-01")
    cand_unreported = refs_unreported[0]
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"10:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.commit()
    rejected_preview = service(case.conn).preview(cand_unreported)
    assert rejected_preview["validation"]["can_adopt"] is False
    assert rejected_preview["capabilities"]["scheduling.candidate.adopt"] is False
    assert any(item["code"] == "candidate_constraint_unproven" for item in rejected_preview["validation"]["issues"]), (
        rejected_preview["validation"]
    )

    # 3. 经真实报工在 V1 记下 08:00 零工时完工实绩，再加入正常工时批次 B2，在 10:00–18:00 新班表下重算并采用为 V2
    report_now = datetime(2026, 9, 9, 8, 30)
    writer = WorkbenchProductionReportService(case.conn, clock=lambda: report_now, actor_provider=lambda: "local-user")
    rep = writer.execute(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T08:00:00",
            "completed_quantity": 3,
            "effective_processing_hours": 0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "",
            "report_ref": new_ref(),
            "expected_summary": {
                "task_ref": task_ref,
                "execution_state": "unreported",
                "active_report_count": 0,
                "known_completed_quantity": 0,
                "unknown_quantity_count": 0,
                "open_pause_ref": None,
            },
        },
        request_key="s8-point-actual-report-01",
    )
    assert rep["result"] == "committed", rep

    case.batch("B2", due_date="2026-09-25")
    b2_op_id = case.operation("B2", seq=1)
    case.conn.commit()

    _, refs_v2 = compute(case, case.settings("B1", "B2"), key="s8-point-v2-run-0001")
    cand_v2 = refs_v2[0]
    prev_v2 = service(case.conn).preview(cand_v2)
    assert prev_v2["validation"]["can_adopt"] is True, prev_v2["validation"]
    adopted_v2 = service(case.conn).adopt(cand_v2, "s8-point-v2-adopt-01", INTENT)
    assert adopted_v2["ok"] and "replayed" not in adopted_v2, adopted_v2

    v2_rows = {
        row[0]: (row[1], row[2])
        for row in case.conn.execute("SELECT op_id, start_time, end_time FROM Schedule WHERE version=2").fetchall()
    }
    assert v2_rows[case.op_id] == ("2026-09-09T08:00:00", "2026-09-09T08:00:00")
    assert v2_rows[b2_op_id][0] >= "2026-09-09T10:00:00"
    assert v2_rows[b2_op_id][1] > v2_rows[b2_op_id][0]
