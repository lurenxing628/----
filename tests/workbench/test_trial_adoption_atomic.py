"""Real SQLite lock-free phases, stale rejection and concurrent same-key receipt replay for trial writes and adoption."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from core.infrastructure.transaction import has_active_transaction_on_current_thread
from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.ledger_plan_binds_support import ledger_plan_binds
from tests.workbench.terminal_tx_observer import assert_adoption_write_pre_encoded, observe_adoption_encodings
from tests.workbench.trial_adoption_support import (
    INTENT,
    KEY,
    external_operation,
    op_ref,
    preview,
    save_and_adopt_service,
    saved_scenario,
    service,
)
from tests.workbench.trial_adoption_support import trial_case as trial_case
from tests.workbench.trial_support import changed, connect, create, official, whole_column_reads
from tests.workbench.trial_support import service as trial_service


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
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests
    from core.services.workbench.history_entries.metric_window import history_window_bounds
    from core.services.workbench.history_entries.packets import TrialPacket
    from tests.workbench.trial_support import load_verified_scenario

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
    # 核对在写锁外：方案标量头、快照正文与各行在读事务里各读一次，门禁通过后在同一写入标记上补读资源正文一次；
    # 写历史条目直接用核对读出的方案，不再读存档。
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
    packet = TrialPacket(saved["scenario_ref"], scenario.saved, scenario.head, scenario.rows,
                         scenario.origin)
    objective, static_digest, calendar_digest = extract_entry_condition_digests(
        packet, history_window_bounds(packet)
    )
    # 核对没有改动它读出的方案：条目与重新读出的存档算出同一份目标与条件摘要（日历摘要随各行起止与资源变化）。
    assert calendar_digest is not None
    assert (entry["objective_json"], entry["static_condition_digest"], entry["default_7d_calendar_digest"]) == (
        canonical_json(objective), static_digest, calendar_digest
    )


def test_trial_adoption_write_lock_encodes_no_schedule_instant_and_no_history_objective(trial_case, monkeypatch):
    """排程行时间列（``stored_instants``）与历史条目的目标 JSON 都在写锁外编好：``BEGIN IMMEDIATE`` 里只给预编码的行补
    版本号，历史条目只现编六键时间。落库后排程行时间列自洽，六键时间就是库里生成的正式头时刻与回执提交时刻。"""
    case = trial_case
    saved = saved_scenario(case)
    token = preview(case, saved)
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        adopted = service(case.conn).adopt(saved["scenario_ref"], token, KEY, INTENT)
    assert adopted["ok"] and not adopted["replayed"], adopted
    assert_adoption_write_pre_encoded(case.conn, log, adopted, KEY)


def test_save_and_adopt_write_lock_encodes_no_schedule_instant_and_no_history_objective(trial_case, monkeypatch):
    """一步保存并采用与已存方案采用同一套写锁外编码：锁内只补版本号、历史条目只编六键时间，落库字段自洽。"""
    case = trial_case
    draft = create(case, key="sa-encode-create-01")
    one_step = save_and_adopt_service(case.conn)
    previewed = one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    assert previewed["validation"]["can_adopt"] is True, previewed["validation"]
    key = "sa-encode-commit-01"
    with observe_adoption_encodings(case.conn, monkeypatch) as log:
        committed = one_step.save_and_adopt(
            draft["draft_ref"], previewed["write_context"]["write_token"], key,
            {"name": "一步采用", "declared_operator": "计划员"},
        )
    assert committed["result"] == "committed", committed
    assert_adoption_write_pre_encoded(case.conn, log, committed, key)


def test_all_frozen_scenario_with_live_violation_blocks_as_constraint_unproven(trial_case):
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
    # 随后停用 O1，再提交该合法写票，验证锁外复核按 scenario_constraint_unproven 拦下冻结窗内资源失效。
    case.conn.execute("UPDATE Operators SET status='active' WHERE operator_id='O1'")
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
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
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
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


def test_adoption_preview_omits_scope_complete_and_token_expiring_outside_the_lock_writes_nothing(trial_case, monkeypatch):
    """采用预检不输出恒真死字段 scope_complete；写票受理后在锁外备好正式计划期间过期：写锁内 confirm_live 拒
    stale_write，不写正式计划与回执。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod
    from web.public_token_registry import drop_public_token
    from web.routes.workbench.write_context import _SCOPE as WRITE_SCOPE

    case = trial_case
    saved = saved_scenario(case, official(case))
    svc = service(case.conn)
    preview_data = svc.preview(saved["scenario_ref"])
    assert "scope_complete" not in preview_data
    write_token = preview_data["write_context"]["write_token"]
    history_before = case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0]
    real_prepare = trial_adoption_mod._prepare_trial_adoption
    expired = []

    def expire_while_preparing(*args, **kwargs):
        # 第二阶段：核对已过、还没拿写锁，写票此时过期。
        drop_public_token(WRITE_SCOPE, write_token)
        expired.append(write_token)
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(trial_adoption_mod, "_prepare_trial_adoption", expire_while_preparing)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        svc.adopt(saved["scenario_ref"], write_token, "adopt-expired-in-lock-01", INTENT)
    assert (rejected.value.code, rejected.value.status) == ("stale_write", 409)
    assert expired == [write_token]
    assert svc.commands.repo.get("adopt-expired-in-lock-01") is None
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before


def test_trial_adoption_bm5_token_order_and_aod3_single_in_lock_token_resolve(trial_case, monkeypatch):
    """BM-5 + AOD-3：未开通时坏票先返 stale_write、合法票返 409；令牌只在受理与锁内 confirm_live 各解析一次，锁外的
    confirm_snapshot 不解析。"""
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


class _HeldPhase2:
    """命令第二阶段的一个纯计算函数，挡在 ``threading.Event`` 上：每轮进入时记下当前线程有没有事务、命令连接有没有
    事务，以及从挡住到算完命令连接上执行的 SQL；主线程放行后照常计算。"""

    def __init__(self, conn, real):
        self.conn, self.real = conn, real
        self.entered, self.release = Event(), Event()
        self.rounds = []

    def __call__(self, *args, **kwargs):
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            state = (has_active_transaction_on_current_thread(), self.conn.in_transaction)
            self.entered.set()
            assert self.release.wait(timeout=10)
            self.release.clear()
            result = self.real(*args, **kwargs)
        finally:
            self.conn.set_trace_callback(None)
        self.rounds.append((*state, tuple(statements)))
        return result


def _concurrent_writer(case):
    """另一条独立连接：短锁等待，命令那边若还握着锁，它等不到 200 毫秒就报 database is locked。"""
    conn = open_test_connection(case.path, timeout=0.2)
    conn.execute("PRAGMA busy_timeout=200")
    return conn


def _unrelated_commit(conn):
    """立刻拿写锁提交一行与试调无关的操作日志：只推进命令连接看到的 data_version。"""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO OperationLogs(log_level, module, action) VALUES ('INFO', 'test', 'unrelated-drift')")
    conn.commit()


def _drive(held, command, drifts, writer):
    """在工作线程里跑 ``command``；它第二阶段的每一轮挡住时，按 ``drifts`` 决定主线程是否先由 ``writer`` 提交一笔
    无关写入，再放行。"""
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(command)
        for drift in drifts:
            assert held.entered.wait(timeout=10)
            held.entered.clear()
            if drift:
                _unrelated_commit(writer)
            held.release.set()
        return future.result(timeout=30)


def _drift_count(conn):
    return conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='unrelated-drift'").fetchone()[0]


def test_trial_adoption_phase2_holds_no_lock_and_unrelated_drift_is_retried_once_then_stale(trial_case, monkeypatch):
    """试调采用的第二阶段（核对之后备好正式计划）零事务、零 SQL：DELETE 模式下另一连接此时立刻拿写锁提交成功；挡住
    期间连推两轮写入标记就 409 snapshot_stale 且零脏写，只推一轮则锁外重读一次后照常提交。"""
    from core.services.workbench.trial import adoption as trial_adoption_mod

    case = trial_case
    assert case.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    saved = saved_scenario(case)
    token = preview(case, saved)
    history_before = case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0]
    conn, writer = connect(case.path), _concurrent_writer(case)
    held = _HeldPhase2(conn, trial_adoption_mod._prepare_trial_adoption)
    monkeypatch.setattr(trial_adoption_mod, "_prepare_trial_adoption", held)

    def adopt(key):
        def command():
            with case.app.app_context():
                return service(conn).adopt(saved["scenario_ref"], token, key, INTENT)
        return command

    try:
        with pytest.raises(WorkbenchCommandRejected) as stale:
            _drive(held, adopt(KEY + "-stale"), (True, True), writer)
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
        assert held.rounds == [(False, False, ())] * 2
        assert service(conn).commands.repo.get(KEY + "-stale") is None
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before

        held.rounds.clear()
        adopted = _drive(held, adopt(KEY), (True, False), writer)
        assert adopted["ok"] and not adopted["replayed"], adopted
        assert held.rounds == [(False, False, ())] * 2
        assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history_before + 1
        assert _drift_count(case.conn) == 3
    finally:
        conn.close()
        writer.close()


def test_trial_draft_change_phase2_holds_no_lock_and_unrelated_drift_is_retried_once_then_stale(trial_case, monkeypatch):
    """改稿的第二阶段（按读出的现场排出改动与顺延）零事务、零 SQL：DELETE 模式下另一连接此时立刻拿写锁提交成功；
    连推两轮写入标记 409 snapshot_stale 且草稿修订号与改动记录都不变，只推一轮则锁外重读一次后照常提交。"""
    from core.services.workbench.trial import service as trial_service_mod

    case = trial_case
    assert case.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    draft = create(case, key="phase2-change-create")
    value = {"task_ref": draft["tasks"][0]["task_ref"], "machine_ref": case.ref("machine", "M2"),
             "operator_ref": case.ref("operator", "O2"), "start": "2026-09-09T13:00:00", "cascade_downstream": False}
    token = draft["write_context"]["write_token"]
    conn, writer = connect(case.path), _concurrent_writer(case)
    held = _HeldPhase2(conn, trial_service_mod.plan_edit)
    monkeypatch.setattr(trial_service_mod, "plan_edit", held)

    def written():
        revision = case.conn.execute(
            "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        changes = case.conn.execute(
            "SELECT COUNT(*) FROM WorkbenchTrialChanges WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        return revision, changes

    def change(key):
        def command():
            with case.app.app_context():
                return trial_service(conn).change(draft["draft_ref"], value, token, key)
        return command

    try:
        before = written()
        with pytest.raises(WorkbenchCommandRejected) as stale:
            _drive(held, change("phase2-change-stale"), (True, True), writer)
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
        assert held.rounds == [(False, False, ())] * 2
        assert written() == before

        held.rounds.clear()
        receipt = _drive(held, change("phase2-change-commit"), (True, False), writer)
        assert receipt["result"] == "committed" and receipt["data"]["revision"] == before[0] + 1, receipt
        assert held.rounds == [(False, False, ())] * 2
        assert written() == (before[0] + 1, before[1] + 1)
        assert _drift_count(case.conn) == 3
    finally:
        conn.close()
        writer.close()


def test_save_and_adopt_revision_mismatch_is_stale_write_before_reading_the_draft_archives(trial_case):
    """一步保存并采用：草稿修订号已变时，预检（``expected_revision``）与提交（写票快照）都在读草稿整份准入归档与各行、
    读执行台账之前就 409 stale_write：读草稿表的语句没有一条把整份 admission_json 选回 Python。"""
    case = trial_case
    draft = create(case, key="sa-revision-create")
    one_step = save_and_adopt_service(case.conn)
    admitted = []
    case.conn.set_trace_callback(admitted.append)
    try:
        previewed = one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    finally:
        case.conn.set_trace_callback(None)
    assert previewed["validation"]["can_adopt"] is True, previewed["validation"]
    # 正对照：修订号未变时同一预检把整份准入读回 Python，检查器抓得到。
    assert whole_column_reads(admitted, "admission_json"), admitted
    token = previewed["write_context"]["write_token"]
    changed(case, draft, key="sa-revision-change")

    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        with pytest.raises(WorkbenchCommandRejected) as stale_preview:
            one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
        with pytest.raises(WorkbenchCommandRejected) as stale_commit:
            one_step.save_and_adopt(
                draft["draft_ref"], token, "sa-revision-commit", {"name": "旧修订", "declared_operator": "计划员"}
            )
    finally:
        case.conn.set_trace_callback(None)
    assert (stale_preview.value.code, stale_preview.value.status) == ("stale_write", 409)
    assert (stale_commit.value.code, stale_commit.value.status) == ("stale_write", 409)
    heavy = ("WorkbenchTrialRows", "WorkbenchProductionReport", "OperationExecution")
    assert statements and [sql for sql in statements if any(marker in sql for marker in heavy)] == []
    assert any("WorkbenchTrialDrafts" in sql for sql in statements), statements
    assert whole_column_reads(statements, "admission_json") == []
    assert one_step.commands.repo.get("sa-revision-commit") is None


def test_each_trial_request_decodes_its_draft_admission_archive_once(trial_case, monkeypatch):
    """正式版 v1 排了 B1 的本厂工序与外协给 S1 的热处理。从 v1 建稿并保存方案后，读稿、读方案、采用预检与采用四个请求
    各自把草稿准入里的生产事实归档只解码成一个 ``ArchivedFactsCapture``（``admit_draft_header``）：来源
    （``TrialOrigin.saved``）与仍与现场吻合的在线捕获（``use_admitted_tables``，只有在线请求有；借读的整表行与按键索引
    就是这个实例自己的那一份）都读这一个实例，每张表只解码一次。S1 自 v1 起没换，外协行按永久编号比对后沿用 v1 冻结的
    名称（``arrangements.row_supplier_refs``），不为取名读准入的供应商表：只读存档的读方案一次也不解码它，三个在线请求
    只因其他现场核验各解码一次；采用写进 v2 的外协行仍是 S1 的永久编号与名称。"""
    from collections import Counter

    from core.services.workbench.facts import archived_calendar, archived_capture, production_capture
    from core.services.workbench.facts.trial_origin import TrialOrigin
    from tests.workbench.trial_support import read_draft, read_scenario

    case = trial_case
    ext_op = external_operation(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": ext_op, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-11T11:00:00"},
    ])
    case.conn.commit()
    s1, ext_ref = case.ref("supplier", "S1"), op_ref(case.conn, ext_op)
    supplier_row = "SELECT supplier_id, supplier_ref, supplier_label FROM Schedule WHERE version=? AND operation_ref=?"
    assert tuple(case.conn.execute(supplier_row, (1, ext_ref)).fetchone()) == ("S1", s1, "Supplier")
    saved = saved_scenario(case, {"base": {"plan_ref": case.plan_ref(1)}}, changed=False)
    assert any(task["operation_ref"] == ext_ref for task in saved["tasks"])
    draft_ref = case.conn.execute(
        "SELECT draft_ref FROM WorkbenchTrialScenarios WHERE scenario_ref=?", (saved["scenario_ref"],)
    ).fetchone()[0]

    built, decoded, origins, admitted = [], Counter(), [], []
    original_init, original_rows = archived_capture.ArchivedFactsCapture.__init__, production_capture.table_rows
    original_saved = TrialOrigin.saved.__func__
    original_use = production_capture.ProductionFactsCapture.use_admitted_tables

    def counted_init(capture, archive):
        built.append(capture)
        original_init(capture, archive)

    def counted_rows(archive, name):
        decoded[(id(archive), name)] += 1
        return original_rows(archive, name)

    def saved_origin(cls, admission, rows, source):
        origin = original_saved(cls, admission, rows, source)
        origins.append(origin.capture)
        return origin

    def use_admitted(capture, archived):
        original_use(capture, archived)
        admitted.append((capture, archived))

    monkeypatch.setattr(archived_capture.ArchivedFactsCapture, "__init__", counted_init)
    for module in (archived_capture, archived_calendar, production_capture):
        monkeypatch.setattr(module, "table_rows", counted_rows)
    monkeypatch.setattr(TrialOrigin, "saved", classmethod(saved_origin))
    monkeypatch.setattr(production_capture.ProductionFactsCapture, "use_admitted_tables", use_admitted)

    token, adopted = [], []
    # 请求 → (是否在线读现场)：读方案只读存档。
    requests = {
        "draft": (lambda: read_draft(case.conn, draft_ref), True),
        "scenario": (lambda: read_scenario(case.conn, saved["scenario_ref"]), False),
        "adopt_preview": (lambda: token.append(preview(case, saved)), True),
        "adopt": (lambda: adopted.append(service(case.conn).adopt(saved["scenario_ref"], token[0], KEY, INTENT)), True),
    }
    for name, (call, online) in requests.items():
        for spied in (built, decoded, origins, admitted):
            spied.clear()
        call()
        assert len(built) == 1, (name, built)
        archived = built[0]
        assert decoded[(id(archived.archive), "Suppliers")] == int(online), (name, decoded)
        assert len(origins) == 1 and origins[0] is archived, name
        if online:
            [(live, borrowed)] = admitted
            assert borrowed is archived, name
            # 在线捕获这次读到的整表就是归档实例自己的行，按键索引也共用归档那一份，不另建第二份。
            for table, key in (("Machines", "machine_id"), ("Suppliers", "supplier_id"), ("OpTypes", "op_type_id")):
                assert live.tables[table] is archived.table(table), (name, table)
                assert live.index(table, key) is archived.index(table, key), (name, table)
        else:
            assert admitted == [], name
        # 被解码的表非空、都出自这一个实例的归档，每张只解码一次。
        tables = {table for _archive, table in decoded}
        assert {"Schedule", "Batches", "BatchOperations", "WorkbenchEntityRefs"} <= tables, (name, tables)
        assert {archive for archive, _table in decoded} == {id(archived.archive)}, name
        assert set(decoded.values()) == {1}, (name, decoded)

    version = adopted[0]["data"]["official_plan"]["version"]
    assert version == 2
    assert tuple(case.conn.execute(supplier_row, (version, ext_ref)).fetchone()) == ("S1", s1, "Supplier")


def test_trial_adoption_entries_bind_the_ledger_once_to_the_newest_official_head(trial_case, monkeypatch):
    """采用预检、采用、保存并采用预检与保存并采用：各自的在线读快照的台账只在最终闭包上注入一次当前正式计划，就是那时的
    正式版（v1 上的方案采用后，v2 上的草稿一步采用注入 v2）。"""
    case = trial_case
    saved = saved_scenario(case, official(case))

    def measured(call):
        with ledger_plan_binds(monkeypatch) as recorded:
            result = call()
        [facts] = recorded.live_facts
        # 正常读完的在线读记下写入标记并封存（与早门拒绝的对照）。
        assert facts.stamp is not None and facts.capture.read_seal.sealed and facts.ledger.sealed
        assert len(recorded.binds) == 1
        [plans] = recorded.live_snapshots()
        return result, plans

    token, plans = measured(lambda: preview(case, saved))
    assert plans == [(case.plan_ref(1), 1)]
    adopted, plans = measured(lambda: service(case.conn).adopt(saved["scenario_ref"], token, KEY, INTENT))
    assert adopted["result"] == "committed" and adopted["data"]["official_plan"]["version"] == 2, adopted
    assert plans == [(case.plan_ref(1), 1)]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="head-once-sa-create-01")
    one_step = save_and_adopt_service(case.conn)
    previewed, plans = measured(
        lambda: one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    )
    assert previewed["validation"]["can_adopt"] is True, previewed["validation"]
    assert plans == [(case.plan_ref(2), 2)]
    committed, plans = measured(lambda: one_step.save_and_adopt(
        draft["draft_ref"], previewed["write_context"]["write_token"], "head-once-sa-commit-01",
        {"name": "一步采用", "declared_operator": "计划员"},
    ))
    assert committed["result"] == "committed" and committed["data"]["official_plan"]["version"] == 3, committed
    assert plans == [(case.plan_ref(2), 2)]


_WITHDRAWN = "试调方案里的批次已在当前正式计划撤出，请基于当前正式计划重新试调。"
_BASELINE_CHANGED = "正式计划已更新，请基于当前正式计划重新试调。"


@pytest.mark.parametrize("reason", ["baseline_changed", "batch_withdrawn"])
def test_trial_adoption_early_gate_rejection_seals_its_live_read_without_a_write_stamp(trial_case, monkeypatch, reason):
    """方案与草稿都在 v1 上预检通过拿到写票后，正式计划换成 v2（``snapshot_stale``），或参与批次 B1 在 v1 登记撤出：
    采用预检、持票采用、保存并采用预检与持票保存并采用都由早门拒绝，各自打开的在线读（``LivePreflightFacts.open``）都
    没有写入标记，捕获与台账读作用域都已封存。"""
    case = trial_case
    saved = saved_scenario(case, official(case))
    token = preview(case, saved)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="early-gate-sa-create-01")
    one_step = save_and_adopt_service(case.conn)
    previewed = one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
    assert previewed["validation"]["can_adopt"] is True, previewed["validation"]
    if reason == "baseline_changed":
        case.plan(2, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")
        preview_code, message = "trial_baseline_changed", _BASELINE_CHANGED
    else:
        withdraw_batch(case.conn, "B1")
        preview_code, message = "snapshot_stale", _WITHDRAWN
    history = case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0]

    def rejected_preview(check):
        issues = check()["validation"]["issues"]
        return [(item["code"], item["message"]) for item in issues]

    def rejected_commit(commit):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            commit()
        assert rejected.value.status == 409
        return [(rejected.value.code, str(rejected.value))]

    entries = {
        "adopt_preview": lambda: rejected_preview(lambda: service(case.conn).preview(saved["scenario_ref"])),
        "adopt": lambda: rejected_commit(lambda: service(case.conn).adopt(saved["scenario_ref"], token, KEY, INTENT)),
        "save_and_adopt_preview": lambda: rejected_preview(
            lambda: one_step.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])),
        "save_and_adopt": lambda: rejected_commit(lambda: one_step.save_and_adopt(
            draft["draft_ref"], previewed["write_context"]["write_token"], "early-gate-sa-commit-01",
            {"name": "早门拒绝", "declared_operator": "计划员"})),
    }
    for name, entry in entries.items():
        with ledger_plan_binds(monkeypatch) as recorded:
            outcome = entry()
        # 持票提交一律 409 snapshot_stale；预检交出早门的拒绝码。两种原因的提示各不相同。
        code = preview_code if name.endswith("preview") else "snapshot_stale"
        assert outcome == [(code, message)], (name, outcome)
        [facts] = recorded.live_facts
        assert facts.stamp is None and facts.capture.read_seal.sealed and facts.ledger.sealed, name
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == history
