"""Lock-free adoption checks, concurrent receipt replay and direct adoption history recording."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import BASE, INTENT, KEY, api, candidate, preview, service, snapshot
from tests.workbench.run_candidate_adoption_support import candidate_case as _case  # noqa: F401
from tests.workbench.run_candidate_support import compute_two_objectives, connect
from tests.workbench.terminal_tx_observer import assert_adoption_write_pre_encoded, observe_adoption_encodings


def test_candidate_adoption_write_lock_encodes_no_schedule_instant_and_no_history_objective(candidate_case, monkeypatch):
    """候选采用的排程行时间列与历史条目目标 JSON 都在写锁外编好，写锁内只补版本号、只编六键时间；落库字段自洽。"""
    case = candidate_case
    case.operation(seq=2)
    case.conn.commit()
    ref = candidate(case)
    token = preview(case, ref)
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        adopted = service(case.conn).adopt(ref, token, KEY, INTENT)
    assert adopted["ok"] and not adopted["replayed"], adopted
    assert_adoption_write_pre_encoded(case.conn, log, adopted, KEY)


def test_two_connections_concurrently_replay_one_adoption(candidate_case):
    case = candidate_case
    ref = candidate(case)
    token = preview(case, ref)
    barrier = Barrier(2)

    def adopt():
        conn = connect(case.path)
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                return service(conn).adopt(ref, token, KEY, INTENT)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(adopt) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert sorted(row["replayed"] for row in results) == [False, True]
    assert len({row["receipt_ref"] for row in results}) == 1
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1
    assert case.conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0] == 1


def test_same_key_adoption_replays_when_scheduler_lock_is_taken_after_concurrent_commit(candidate_case, monkeypatch):
    """双请求同 request_key：后到请求错过锁外重放后，前一个请求提交且 worker 立刻占走 RUN_SCHEDULE_LOCK 时，
    仍在锁内二次重放命中已提交回执，而非误报 scheduling_busy；不同 request_key 仍报 scheduling_busy。"""
    from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK

    case = candidate_case
    ref = candidate(case)
    token = preview(case, ref)
    second_svc = service(case.conn)
    real_replay = second_svc.commands.replay_prepared
    committed = []

    def racing_replay(**kwargs):
        if not committed:
            other = connect(case.path)
            try:
                with case.app.app_context():
                    committed.append(service(other).adopt(ref, token, KEY, INTENT))
            finally:
                other.close()
            assert RUN_SCHEDULE_LOCK.acquire(blocking=False)
            return None
        return real_replay(**kwargs)

    monkeypatch.setattr(second_svc.commands, "replay_prepared", racing_replay)
    try:
        replayed = second_svc.adopt(ref, token, KEY, INTENT)
        assert replayed == {**committed[0], "replayed": True}
        with pytest.raises(WorkbenchCommandRejected) as busy:
            service(case.conn).adopt(ref, token, KEY + "-other", INTENT)
        assert busy.value.code == "scheduling_busy"
    finally:
        if RUN_SCHEDULE_LOCK.locked():
            RUN_SCHEDULE_LOCK.release()


def test_adoption_reuses_one_capture_through_input_and_constraints(candidate_case, monkeypatch):
    from collections import Counter
    from datetime import datetime

    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.run.candidate_adoption_validation import validate_adoption
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    case = candidate_case
    ref = candidate(case)
    counts = Counter()
    initialize, read = ProductionFactsCapture.__init__, WorkbenchPreflightFactsRepository.capture_table

    def capture_once(capture, conn):
        counts["capture"] += 1
        initialize(capture, conn)

    def table_once(repo, name):
        counts[name] += 1
        return read(repo, name)

    monkeypatch.setattr(ProductionFactsCapture, "__init__", capture_once)
    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", table_once)
    evidence = validate_adoption(case.conn, ref, clock=datetime.now)
    assert evidence.payload.scheduled_op_ids == {case.op_id}
    assert counts and set(counts.values()) == {1}


def test_adoption_history_entry_digests_the_checked_run_archive(candidate_case):
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests
    from core.services.workbench.history_entries.metric_window import history_window_bounds
    from core.services.workbench.history_entries.packets import RunPacket
    from core.shared.strict_json import canonical_json

    case = candidate_case
    _run_ref, refs = compute_two_objectives(case)
    ref = refs[0]
    token = preview(case, ref)
    adopted = service(case.conn).adopt(ref, token, KEY, INTENT)
    assert adopted["ok"] and not adopted["replayed"], adopted
    entry = case.conn.execute(
        "SELECT entry_ref, run_ref, candidate_ref, objective_json, static_condition_digest, default_7d_calendar_digest"
        " FROM WorkbenchHistoryEntries WHERE request_key=?", (KEY,),
    ).fetchone()
    assert entry["candidate_ref"] == ref
    store = CandidateStore(case.conn)
    with candidate_read_snapshot(case.conn):
        capture = store.capture(entry["run_ref"])
        packet = RunPacket(entry["run_ref"], capture, store.generation_facts(capture),
                           store.receipt(store.run(entry["run_ref"])), store.candidate(ref), store.tasks(ref))
    # 与写入时同口径：摘要用已读出的存档在快照外算（摘要要调内核）。
    objective, static_digest, calendar_digest = extract_entry_condition_digests(packet, history_window_bounds(packet))
    # 核对没有改动它读出的存档：条目与重新读出的存档算出同一份目标与条件摘要。
    assert static_digest is not None and calendar_digest is not None
    assert (entry["objective_json"], entry["static_condition_digest"], entry["default_7d_calendar_digest"]) == (
        canonical_json(objective), static_digest, calendar_digest
    )


def test_candidate_preview_route_is_read_only_and_adoption_writes_final_history_entry(candidate_case):
    import json

    case = candidate_case
    ref = candidate(case)
    before = snapshot(case.conn)

    def read_only_connection(path):
        conn = connect(path)
        conn.execute("PRAGMA query_only=ON")
        return conn

    client = api(case, connection_factory=read_only_connection)
    preview_response = client.post(BASE + ref + "/adopt-preview", json={})
    assert preview_response.status_code == 200, preview_response.get_data(as_text=True)
    assert preview_response.headers["Cache-Control"] == "no-store"
    preview_payload = preview_response.get_json()
    assert preview_payload["meta"]["snapshot_ref"] is None and "." not in preview_payload["meta"]["as_of"]
    assert "data_context_ref" not in preview_payload["data"]
    assert snapshot(case.conn) == before

    with pytest.raises(WorkbenchCommandRejected) as missing:
        service(case.conn).preview("f" * 48)
    assert missing.value.code == "entity_not_found" and missing.value.status == 404

    adopted = service(case.conn).adopt(ref, preview_payload["data"]["write_context"]["write_token"], KEY, INTENT)
    assert adopted["ok"] and not adopted["replayed"]
    assert service(case.conn).adopt(ref, "", KEY, INTENT) == {**adopted, "replayed": True}
    entry = case.conn.execute(
        "SELECT entry_ref, receipt_ref, times_json FROM WorkbenchHistoryEntries WHERE request_key=?", (KEY,)
    ).fetchone()
    assert entry["entry_ref"] == "adoption:" + adopted["receipt_ref"]
    assert entry["receipt_ref"] == adopted["receipt_ref"]
    assert json.loads(entry["times_json"])["committed_at_utc"].endswith("Z")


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
    service(case.conn).adopt(ref, preview(case, ref), KEY, INTENT)
    assert [row[0] for row in case.conn.execute("SELECT DISTINCT op_type_label FROM Schedule")] == [" Turning "]


def test_http_candidate_adopt_invalid_ref_returns_400(candidate_case):
    case = candidate_case
    client = api(case)
    invalid_ref_resp = client.post(
        BASE + "not-a-valid-ref/adopt",
        json={"write_token": "unused", "request_key": KEY, "input": INTENT},
    )
    assert invalid_ref_resp.status_code == 400
    invalid_payload = invalid_ref_resp.get_json()
    assert invalid_payload["committed"] is False
    assert "result_target" not in invalid_payload["error"]


@pytest.mark.parametrize(("field", "value"), [("reason", " "), ("declared_operator", "x" * 101)])
def test_http_candidate_adopt_rejection_points_at_the_reason_or_operator_field(candidate_case, field, value):
    case = candidate_case
    ref = candidate(case)
    client = api(case)
    token = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    before = snapshot(case.conn)
    response = client.post(BASE + ref + "/adopt", json={"write_token": token, "request_key": KEY,
                                                         "input": {**INTENT, field: value}})
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    message = "采用原因或声明操作人为空、过长或含无效字符。"
    assert (error["code"], error["message"], error["fields"]) == ("invalid_input", message, [{"path": field, "message": message}])
    assert snapshot(case.conn) == before


def test_http_candidate_adopt_without_reason_records_one_default_note_in_receipt_and_history(candidate_case):
    import json

    case = candidate_case
    ref = candidate(case)
    client = api(case)
    token = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    response = client.post(BASE + ref + "/adopt", json={"write_token": token, "request_key": KEY,
                                                         "input": {"declared_operator": " 计划员 "}})
    assert response.status_code == 200, response.get_json()
    admitted = {"reason": "正式采用排产方案", "declared_operator": "计划员"}
    stored = case.conn.execute("SELECT input_json FROM WorkbenchCommandReceipts WHERE request_key=?", (KEY,)).fetchone()[0]
    assert json.loads(stored) == admitted
    head = case.conn.execute("SELECT reason, declared_operator FROM ScheduleHistory WHERE request_key=?", (KEY,)).fetchone()
    assert tuple(head) == (admitted["reason"], admitted["declared_operator"])
    logged = json.loads(case.conn.execute(
        "SELECT detail FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0])
    assert (logged["reason"], logged["declared_operator"]) == (admitted["reason"], admitted["declared_operator"])


def test_http_candidate_adopt_rejects_the_retired_confirm_key(candidate_case):
    case = candidate_case
    ref = candidate(case)
    client = api(case)
    token = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    before = snapshot(case.conn)
    response = client.post(BASE + ref + "/adopt", json={"write_token": token, "request_key": KEY,
                                                         "input": {**INTENT, "confirm": True}})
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
    token = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]["write_context"]["write_token"]
    readings = []

    def clock():
        # Every reading moves one second on, crossing midnight after the first.
        readings.append(datetime(2026, 10, 7, 23, 59, 59, 900000) + timedelta(seconds=len(readings)))
        return readings[-1]

    install_wall_clock(case.app, clock)
    response = client.post(BASE + ref + "/adopt", json={"write_token": token, "request_key": KEY, "input": INTENT})
    assert response.status_code == 200, response.get_json()
    assert len(readings) == 1
    head = case.conn.execute("SELECT adopted_at FROM ScheduleHistory ORDER BY version DESC LIMIT 1").fetchone()[0]
    logged = json.loads(case.conn.execute(
        "SELECT detail FROM OperationLogs WHERE action='adopt_run_candidate'").fetchone()[0])["adopted_at"]
    entry = json.loads(case.conn.execute(
        "SELECT times_json FROM WorkbenchHistoryEntries WHERE request_key=?", (KEY,)).fetchone()[0])["adopted_at"]
    assert head == logged == entry == "2026-10-07T23:59:59"

def test_unreadable_archive_json_blocks_adoption_while_other_storage_failures_surface(candidate_case, monkeypatch):
    from datetime import datetime

    from core.models.content import StoredJsonCorrupt
    from core.models.workbench_run_adoption import CandidateAdoptionBlocked
    from core.services.workbench.run import candidate_adoption_validation
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository

    case = candidate_case
    ref = candidate(case)
    read_receipt = WorkbenchRunCandidateRepository.receipt_state_and_result

    def corrupt_receipt(repo, run_ref):
        state, _result_json, _result_bytes = read_receipt(repo, run_ref)
        return state, "{", 1

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchRunCandidateRepository, "receipt_state_and_result", corrupt_receipt)
        before = snapshot(case.conn)
        with pytest.raises(CandidateAdoptionBlocked) as blocked:
            candidate_adoption_validation.validate_adoption(case.conn, ref, clock=datetime.now)
        assert blocked.value.code == "candidate_artifact_invalid"
        assert isinstance(blocked.value.__cause__, StoredJsonCorrupt)
        checked = service(case.conn).preview(ref)
        assert checked["validation"]["can_adopt"] is False
        assert [row["code"] for row in checked["validation"]["issues"]] == ["candidate_artifact_invalid"]
        assert snapshot(case.conn) == before

    failure = WorkbenchCommandRejected("storage_failure", "注入的其他存储失败", 500)

    def other_failure(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(candidate_adoption_validation, "read_adoption_candidate", other_failure)
    with pytest.raises(WorkbenchCommandRejected) as raised:
        candidate_adoption_validation.validate_adoption(case.conn, ref, clock=datetime.now)
    assert raised.value is failure


def test_candidate_adoption_disabled_rejects_bad_token_with_stale_write_before_409(candidate_case):
    """BM-5：候选采用未开通时，坏票先返 409 stale_write，合法票才返 409 candidate_adoption_not_connected。"""
    case = candidate_case
    ref = candidate(case)
    valid_token = preview(case, ref)
    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad:
        disabled_svc.adopt(ref, "bad-token", "bm5-cand-bad-token-01", INTENT)
    assert (bad.value.code, bad.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as disabled:
        disabled_svc.adopt(ref, valid_token, "bm5-cand-valid-token-01", INTENT)
    assert (disabled.value.code, disabled.value.status) == ("candidate_adoption_not_connected", 409)


def test_candidate_adoption_uses_live_wall_clock_and_surfaces_wip_eta_expired(candidate_case):
    """A1：10:00 受理、ETA 11:00 的续占候选在 10:30 预览签票成功；跨过 ETA 至 12:00 后预览阻断不签票，
    持 10:30 有效票在 12:00 HTTP 确认返 409 wip_eta_expired 且零写入（不吞成 candidate_constraint_unproven）。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_jobs_support import service as run_service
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
    v1 = service(case.conn).adopt(v1_ref, preview(case, v1_ref), "a1-eta-v1-adopt-0001", INTENT)["data"]["official_plan"]
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    created = case.command("create", case.task(v1["version"], case.op_id), {
        "actual_start": "2026-09-09T09:00:00",
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O1"),
    })
    assert created["result"] == "committed", created
    eta_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 30)
    ).set_finish_estimate(
        op_ref,
        {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "调度员"},
        request_key="a1-eta-set-req-0001",
    )
    assert eta_res["result"] == "committed", eta_res

    t_accept = datetime(2026, 9, 9, 10, 0)
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=t_accept)
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    rsvc = run_service(case.conn, clock=lambda: t_accept)
    run_prev = rsvc.preview(admit_preflight_input_token(input_ref), now=t_accept)
    assert run_prev["write_context"]["capabilities"]["scheduling.run"] is True, run_prev
    accepted = rsvc.accept(input_ref, run_prev["write_context"]["write_token"], "a1-eta-run-req-0001")
    computed = WorkbenchRunWorker(case.conn, clock=lambda: t_accept, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert computed["state"] == "complete", computed
    cand_ref = computed["candidates"][0]["candidate_ref"]

    now_box = [datetime(2026, 9, 9, 10, 30)]
    client = api(case)
    install_wall_clock(case.app, lambda: now_box[0])

    # 10:30 未过 ETA 11:00：预览通过并签票。
    ok_resp = client.post(BASE + cand_ref + "/adopt-preview", json={})
    assert ok_resp.status_code == 200, ok_resp.get_json()
    ok_data = ok_resp.get_json()["data"]
    assert ok_data["validation"]["can_adopt"] is True, ok_data
    valid_token = ok_data["write_context"]["write_token"]
    assert valid_token

    # 墙钟推进到 12:00（跨过 ETA 11:00）：预览阻断且不签票，精准透出 wip_eta_expired 与现场处置提示。
    now_box[0] = datetime(2026, 9, 9, 12, 0)
    blocked_prev = client.post(BASE + cand_ref + "/adopt-preview", json={})
    assert blocked_prev.status_code == 200, blocked_prev.get_json()
    blocked_data = blocked_prev.get_json()["data"]
    assert blocked_data["validation"]["status"] == "blocked"
    assert blocked_data["validation"]["can_adopt"] is False
    assert blocked_data["write_context"]["write_token"] is None
    assert blocked_data["validation"]["issues"][0]["code"] == "wip_eta_expired"
    assert "预计完工已过" in blocked_data["validation"]["issues"][0]["message"]

    # 持 10:30 有效票在 12:00 直接确认采用：HTTP 409 wip_eta_expired，零写入。
    before = snapshot(case.conn)
    expired_adopt = client.post(
        BASE + cand_ref + "/adopt",
        json={"write_token": valid_token, "request_key": "a1-eta-adopt-expired-0001", "input": INTENT},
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
        True, {"code": "locked_predecessor_finish_conflict", "message": message})


@pytest.mark.parametrize("drifts,expected", [
    pytest.param(1, "committed", id="one-drift-recomputes-once"),
    pytest.param(2, "snapshot_stale", id="two-drifts-stale"),
])
def test_adoption_validates_holding_no_sqlite_lock_and_settles_concurrent_writes(candidate_case, monkeypatch, drifts, expected):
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
    token = preview(case, ref)
    pauses = [(threading.Event(), threading.Event()) for _ in range(2)]
    seen = []
    load = candidate_adoption.load_adoption
    execute_prefetched = WorkbenchCommandService.execute_prepared_prefetched

    def phase_two_from_sealed_read(conn, candidate_ref, *, clock):
        loaded = load(conn, candidate_ref, clock=clock)
        if conn is case.conn:
            window = []
            seen.append({"transaction": has_active_transaction_on_current_thread(),
                         "in_transaction": case.conn.in_transaction, "sql": window})
            if len(seen) <= drifts:
                paused, resume = pauses[len(seen) - 1]
                paused.set()
                assert resume.wait(timeout=10), "the concurrent writer did not finish"
            case.conn.set_trace_callback(window.append)
        return loaded

    def phase_two_ends_with_prefetch(self, *, prefetch, **command):
        def traced_prefetch(ticket):
            try:
                return prefetch(ticket)
            finally:
                if self.conn is case.conn:
                    case.conn.set_trace_callback(None)

        return execute_prefetched(self, prefetch=traced_prefetch, **command)

    monkeypatch.setattr(candidate_adoption, "load_adoption", phase_two_from_sealed_read)
    monkeypatch.setattr(WorkbenchCommandService, "execute_prepared_prefetched", phase_two_ends_with_prefetch)
    outcome = {}

    def run_adopt():
        with case.app.app_context():
            try:
                outcome["result"] = service(case.conn).adopt(ref, token, KEY, INTENT)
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
        assert outcome["result"]["result"] == "committed" and outcome["result"]["replayed"] is False
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1
    else:
        assert (outcome["error"].code, outcome["error"].status) == ("snapshot_stale", 409)
        # 最后一次并发提交之后采用什么都没写。
        assert snapshot(case.conn) == settled
    assert not case.conn.in_transaction
