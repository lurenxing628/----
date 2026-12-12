"""Real SQLite rollback and concurrent same-key receipt replay for trial adoption."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.trial_adoption_support import (
    INTENT,
    KEY,
    full_plan,
    preview,
    saved_scenario,
    service,
)
from tests.workbench.trial_adoption_support import trial_case as trial_case
from tests.workbench.trial_support import connect, official, snapshot


def test_receipt_insert_failure_rolls_back_trial_adoption(trial_case, monkeypatch):
    from core.services.scheduler.execution import execution_ledger_adapter
    from core.services.workbench.run import preflight_facts

    case = trial_case
    value, _ = full_plan(case)
    case.conn.execute(
        'CREATE TRIGGER cq_failure BEFORE INSERT ON "WorkbenchCommandReceipts"'
        " WHEN NEW.action='trial.scenario.adopt'"
        " BEGIN SELECT RAISE(ABORT,'injected CQ failure'); END"
    )
    case.conn.commit()
    saved = saved_scenario(case, value, changed=False)
    token = preview(case, saved)
    before = snapshot(case.conn)
    reads = []
    for module, name in ((execution_ledger_adapter, "current_execution_plan"), (preflight_facts, "build_schedule_config_snapshot")):
        original = getattr(module, name)
        def read_once(*args, _original=original, _name=name, **kwargs):
            reads.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(module, name, read_once)
    with pytest.raises(WorkbenchCommandRejected) as not_saved:
        service(case.conn).adopt(saved["scenario_ref"], token, KEY, INTENT)
    assert not_saved.value.code == "storage_failure"
    assert sorted(reads) == ["build_schedule_config_snapshot", "current_execution_plan"]
    assert not case.conn.in_transaction and snapshot(case.conn) == before
    svc = service(case.conn)
    assert svc.commands.repo.get(KEY) is None


def test_two_connections_concurrently_replay_one_trial_adoption(trial_case):
    case = trial_case
    saved = saved_scenario(case)
    token = preview(case, saved)
    barrier = Barrier(2)

    def adopt():
        conn = connect(case.path)
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                return service(conn).adopt(saved["scenario_ref"], token, KEY, INTENT)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(adopt) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert sorted(item["replayed"] for item in results) == [False, True]
    assert len({item["receipt_ref"] for item in results}) == 1
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 2
    assert case.conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='adopt_trial_scenario'").fetchone()[0] == 1


def test_same_key_trial_adoption_replays_when_scheduler_lock_is_taken_after_concurrent_commit(trial_case, monkeypatch):
    """试调采用同 request_key 在错过首次重放且 RUN_SCHEDULE_LOCK 被 worker 抢占后，仍返回已提交重放回执。"""
    from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK

    case = trial_case
    saved = saved_scenario(case)
    token = preview(case, saved)
    second_svc = service(case.conn)
    real_replay = second_svc.commands.replay_prepared
    committed = []

    def racing_replay(**kwargs):
        if not committed:
            other = connect(case.path)
            try:
                with case.app.app_context():
                    committed.append(service(other).adopt(saved["scenario_ref"], token, KEY, INTENT))
            finally:
                other.close()
            assert RUN_SCHEDULE_LOCK.acquire(blocking=False)
            return None
        return real_replay(**kwargs)

    monkeypatch.setattr(second_svc.commands, "replay_prepared", racing_replay)
    try:
        replayed = second_svc.adopt(saved["scenario_ref"], token, KEY, INTENT)
        assert replayed == {**committed[0], "replayed": True}
        with pytest.raises(WorkbenchCommandRejected) as busy:
            service(case.conn).adopt(saved["scenario_ref"], token, KEY + "-other", INTENT)
        assert busy.value.code == "scheduling_busy"
    finally:
        if RUN_SCHEDULE_LOCK.locked():
            RUN_SCHEDULE_LOCK.release()


def test_adoption_history_entry_digests_the_checked_scenario_with_one_archive_read(trial_case, monkeypatch):
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests
    from core.services.workbench.history_entries.metric_window import history_window_bounds
    from core.services.workbench.history_entries.packets import TrialPacket

    case = trial_case
    saved = saved_scenario(case)
    token = preview(case, saved)
    reads = []
    with monkeypatch.context() as patch:
        for name in (
            "scenario_scalar_header",
            "scenario_snapshot_archive",
            "scenario_resources_json",
            "scenario_archives",
            "scenario_header_without_resources",
            "iter_scenario_rows",
        ):
            def counted(repo, ref, _read=getattr(WorkbenchTrialRepository, name), _name=name):
                reads.append(_name)
                return _read(repo, ref)
            patch.setattr(WorkbenchTrialRepository, name, counted)
        adopted = service(case.conn).adopt(saved["scenario_ref"], token, KEY, INTENT)
    assert adopted["ok"] and not adopted["replayed"], adopted
    # 核对与写历史条目在同一个写事务里：方案标量头、快照正文、各行与门禁通过后的资源正文各只读一次，条目直接用核对读出的方案。
    assert reads == [
        "scenario_scalar_header",
        "scenario_snapshot_archive",
        "iter_scenario_rows",
        "scenario_resources_json",
    ]
    entry = case.conn.execute(
        "SELECT entry_ref, objective_json, static_condition_digest, default_7d_calendar_digest"
        " FROM WorkbenchHistoryEntries WHERE request_key=?", (KEY,),
    ).fetchone()
    case.conn.execute("BEGIN")
    with candidate_read_snapshot(case.conn):
        scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    case.conn.rollback()
    packet = TrialPacket(saved["scenario_ref"], entry["entry_ref"], scenario.saved, scenario.head, scenario.rows,
                         scenario.origin)
    objective, static_digest, calendar_digest = extract_entry_condition_digests(
        packet, history_window_bounds(packet)
    )
    # 核对没有改动它读出的方案：条目与重新读出的存档算出同一份目标与条件摘要（日历摘要随各行起止与资源变化）。
    assert calendar_digest is not None
    assert (entry["objective_json"], entry["static_condition_digest"], entry["default_7d_calendar_digest"]) == (
        canonical_json(objective), static_digest, calendar_digest
    )


def test_all_frozen_scenario_with_live_violation_blocks_as_constraint_unproven(trial_case):
    from tests.workbench.trial_support import changed, create
    from tests.workbench.trial_support import service as trial_service

    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    saved = saved_scenario(case, changed=False, suffix="frozen-01")
    clean_preview = service(case.conn).preview(saved["scenario_ref"])
    assert clean_preview["validation"]["can_adopt"] is False
    assert [row["code"] for row in clean_preview["write_context"]["blocked_reasons"]] == [
        "scenario_nothing_to_adopt"
    ]

    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.commit()
    frozen_invalid = saved_scenario(
        case, {"base": {"plan_ref": case.plan_ref(1)}}, changed=False, suffix="frozen-02"
    )
    violated_preview = service(case.conn).preview(frozen_invalid["scenario_ref"])
    assert violated_preview["validation"]["status"] == "blocked"
    assert violated_preview["validation"]["can_adopt"] is False
    blocked_codes = {row["code"] for row in violated_preview["write_context"]["blocked_reasons"]}
    assert blocked_codes == {"operator_missing"}
    issues = violated_preview["validation"]["issues"]
    assert len(issues) > 0 and all(row["severity"] == "blocker" for row in issues)

    with pytest.raises(WorkbenchCommandRejected) as bad_token:
        service(case.conn).adopt(
            frozen_invalid["scenario_ref"], "unused-token", "trial-adopt-frozen-bad-token-01", INTENT
        )
    assert bad_token.value.code == "stale_write"

    # 真实签发写票场景：在 O1 停用前对含冻结窗内 B1 与冻结窗外 B2 的正式计划微调 B2 并通过 preview() 拿合法写票，
    # 随后停用 O1，再提交该合法写票，验证事务内按 scenario_constraint_unproven 拦下冻结窗内资源失效。
    case.conn.execute("UPDATE Operators SET status='active' WHERE operator_id='O1'")
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"},
    ])
    case.conn.commit()
    mixed_draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="cq-trial-create-mixed-01")
    b2_index = next(idx for idx, row in enumerate(mixed_draft["tasks"]) if row["batch_id"] == "B2")
    mixed_changed = changed(
        case, mixed_draft, start="2026-09-15T13:00:00", machine="M3", operator="O3",
        task=b2_index, key="cq-trial-change-mixed-01",
    )
    mixed_saved = trial_service(case.conn).save(
        mixed_changed["draft_ref"], {"name": "Mixed frozen and live"},
        mixed_changed["write_context"]["write_token"], "cq-trial-save-mixed-01",
    )["data"]
    live_token = preview(case, mixed_saved)
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).adopt(
            mixed_saved["scenario_ref"], live_token, "trial-adopt-frozen-violation-01", INTENT
        )
    assert rejected.value.code == "scenario_constraint_unproven"


def test_adopted_trial_records_hold_window_retention_by_the_candidate_rule(trial_case):
    """采用复核按来源排产不重排时段原样保留的安排写进正式计划时，与候选采用同一条规则记为时段保留；挪过的安排没有保留原因。"""
    from tests.workbench.trial_support import changed, create
    from tests.workbench.trial_support import service as trial_service

    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"},
    ])
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="cq-trial-create-held-01")
    b2_index = next(idx for idx, row in enumerate(draft["tasks"]) if row["batch_id"] == "B2")
    moved = changed(case, draft, start="2026-09-15T13:00:00", machine="M3", operator="O3", task=b2_index,
                    key="cq-trial-change-held-01")
    saved = trial_service(case.conn).save(moved["draft_ref"], {"name": "Held B1, moved B2"},
                                          moved["write_context"]["write_token"], "cq-trial-save-held-01")["data"]
    adopted = service(case.conn).adopt(saved["scenario_ref"], preview(case, saved), KEY, INTENT)
    version = adopted["data"]["official_plan"]["version"]
    assert dict(case.conn.execute("SELECT op_id,retention_reason FROM Schedule WHERE version=?", (version,))) == {
        case.op_id: "hold_window", b2_op: "none"}


def test_adoption_records_a_new_slot_type_name_as_the_scenario_saved_it(trial_case):
    # 工种名与资源名同一准入：合法名称首尾的空白原样写进正式计划，不裁剪。
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET name=' Turning ' WHERE op_type_id='T1'")
    case.conn.commit()
    saved = saved_scenario(case, official(case))
    service(case.conn).adopt(saved["scenario_ref"], preview(case, saved), KEY, INTENT)
    assert [row[0] for row in case.conn.execute(
        "SELECT op_type_label FROM Schedule WHERE version=(SELECT MAX(version) FROM Schedule)")] == [" Turning "]


def test_adoption_preview_omits_scope_complete_and_in_lock_expiry_skips_heavy_validate(trial_case, monkeypatch):
    """采用预检不再输出恒真死字段 scope_complete；等待锁期间写票过期时先 confirm_live 拒 stale_write，不跑重型 validate。"""
    from core.services.workbench.commands import WorkbenchCommandService
    from core.services.workbench.trial import adoption as trial_adoption_mod
    from web.public_token_registry import drop_public_token
    from web.routes.workbench.write_context import _SCOPE as WRITE_SCOPE

    case = trial_case
    saved = saved_scenario(case, official(case))
    svc = service(case.conn)
    preview_data = svc.preview(saved["scenario_ref"])
    assert "scope_complete" not in preview_data
    write_token = preview_data["write_context"]["write_token"]

    orig_execute_prepared = WorkbenchCommandService.execute_prepared

    def expire_before_lock(cmd_svc, *args, **kwargs):
        # 模拟第 0 步验票通过、拿锁前写票过期。
        drop_public_token(WRITE_SCOPE, write_token)
        return orig_execute_prepared(cmd_svc, *args, **kwargs)

    monkeypatch.setattr(WorkbenchCommandService, "execute_prepared", expire_before_lock)
    monkeypatch.setattr(
        trial_adoption_mod,
        "validate_trial_adoption",
        lambda *_args, **_kwargs: pytest.fail("锁内写票已过期时绝不应跑重型 validate_trial_adoption"),
    )
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        svc.adopt(saved["scenario_ref"], write_token, "adopt-expired-in-lock-01", INTENT)
    assert rejected.value.code == "stale_write"


def test_trial_adoption_bm5_token_order_and_aod3_single_in_lock_token_resolve(trial_case, monkeypatch):
    """BM-5 + AOD-3：未开通时坏票先返 stale_write、合法票返 409；锁内 confirm_live + confirm_snapshot 仅解析一次令牌。"""
    from web.routes.workbench import write_context

    case = trial_case
    saved = saved_scenario(case, official(case))
    valid_token = preview(case, saved)

    disabled_svc = service(case.conn, enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad:
        disabled_svc.adopt(saved["scenario_ref"], "bad-token", "bm5-trial-bad-token-01", INTENT)
    assert (bad.value.code, bad.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as disabled:
        disabled_svc.adopt(saved["scenario_ref"], valid_token, "bm5-trial-valid-token-01", INTENT)
    assert (disabled.value.code, disabled.value.status) == ("scenario_adoption_not_connected", 409)

    resolve_calls = []
    real_resolve = write_context.resolve_public_token

    def counted_resolve(*args, **kwargs):
        resolve_calls.append(args[0])
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(write_context, "resolve_public_token", counted_resolve)
    adopted = service(case.conn).adopt(saved["scenario_ref"], valid_token, "aod3-trial-once-01", INTENT)
    assert adopted["ok"] and not adopted["replayed"]
    # Step-0 admit_write_context 解析 1 次 + 锁内 confirm_live 解析 1 次；confirm_snapshot 不再二次解析。
    assert len(resolve_calls) == 2
