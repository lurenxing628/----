"""Transactional save-and-adopt, shared scenario_build primitives and adoption gates."""

from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
from core.services.workbench.history_entries.conditions import extract_entry_condition_digests
from core.services.workbench.history_entries.metric_window import history_window_bounds
from core.services.workbench.history_entries.packets import TrialPacket
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from core.shared.strict_json import canonical_json
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.trial_adoption_support import INTENT, api, preview
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_adoption_support import trial_case as trial_case
from tests.workbench.trial_support import candidate, changed, create, official, read_draft, read_scenario, snapshot
from tests.workbench.trial_support import service as trial_service

DRAFT_BASE = "/api/workbench/v1/trial/drafts/"
SAVE_ADOPT_INPUT = {
    "name": "一键保存并采用方案",
    "reason": "确认人工试调排程",
    "declared_operator": "计划员甲",
}


def test_save_and_adopt_commits_scenario_impacts_plan_receipt_and_history_in_one_tx(trial_case):
    case = trial_case
    draft = create(case, official(case), key="trial-sa-create-0001")
    moved = changed(case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="trial-sa-change-0001")
    client = api(case)
    path = DRAFT_BASE + moved["draft_ref"]

    before = snapshot(case.conn)
    preview_resp = client.post(path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]})
    assert preview_resp.status_code == 200, preview_resp.get_json()
    preview_data = preview_resp.get_json()["data"]
    assert set(preview_data) == {"draft_ref", "baseline", "task_count", "validation", "impact_summary", "write_context"}
    assert preview_data["draft_ref"] == moved["draft_ref"]
    assert preview_data["baseline"] == moved["baseline"]
    assert preview_data["task_count"] == 1
    assert preview_data["validation"] == {"status": "valid", "can_adopt": True, "issues": []}
    assert preview_data["impact_summary"] == moved["impact_summary"]
    assert preview_data["write_context"]["capabilities"] == {"trial.save_and_adopt": True}
    token = preview_data["write_context"]["write_token"]
    assert token
    assert snapshot(case.conn) == before

    key = "trial-sa-commit-0001"
    resp = client.post(
        path + "/save-and-adopt",
        json={"write_token": token, "request_key": key, "input": SAVE_ADOPT_INPUT},
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["ok"] is True and body["result"] == "committed" and body["replayed"] is False
    data = body["data"]
    assert set(data) == {"draft_ref", "scenario_ref", "scenario_name", "official_plan", "row_count"}
    scenario_ref = data["scenario_ref"]
    assert data["draft_ref"] == moved["draft_ref"]
    assert data["scenario_name"] == SAVE_ADOPT_INPUT["name"]
    assert data["row_count"] == 1
    assert data["official_plan"]["version"] == 2
    assert data["official_plan"]["source_scenario_ref"] == scenario_ref
    assert data["official_plan"]["source_draft_ref"] == moved["draft_ref"]

    # 草稿保持 editing 且修订号不变，可继续读取与保存。
    after_draft = read_draft(case.conn, moved["draft_ref"])
    assert after_draft["status"] == "editing"
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (moved["draft_ref"],)).fetchone()[0] == 2

    # 方案、账单、正式版、采用回执与决策历史各落一份且一致。
    scenario_detail = read_scenario(case.conn, scenario_ref)
    assert scenario_detail["name"] == SAVE_ADOPT_INPUT["name"]
    assert scenario_detail["impact_summary"] == moved["impact_summary"]
    assert scenario_detail["tasks"][0]["start"] == "2026-09-09T13:00:00"
    assert scenario_detail["tasks"][0]["machine_ref"] == case.ref("machine", "M2")
    assert scenario_detail["tasks"][0]["operator_ref"] == case.ref("operator", "O2")

    schedule_row = case.conn.execute(
        "SELECT machine_id, operator_id, start_time, end_time FROM Schedule WHERE version=2 AND op_id=?",
        (case.op_id,),
    ).fetchone()
    assert tuple(schedule_row) == ("M2", "O2", "2026-09-09T13:00:00", "2026-09-09T16:00:00")

    impact_count = case.conn.execute(
        "SELECT COUNT(*) FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario' AND target_ref=?",
        (scenario_ref,),
    ).fetchone()[0]
    assert impact_count == len(scenario_detail["impacts"]) and impact_count == 1

    receipt = case.conn.execute(
        "SELECT action, context_ref FROM WorkbenchCommandReceipts WHERE request_key=?",
        (key,),
    ).fetchone()
    assert tuple(receipt) == ("trial.save_and_adopt", moved["draft_ref"])

    entry = case.conn.execute(
        "SELECT entry_ref, timeline, source_kind, scenario_ref, draft_ref, plan_ref, plan_version, receipt_ref, "
        "objective_json, static_condition_digest, default_7d_calendar_digest "
        "FROM WorkbenchHistoryEntries WHERE request_key=?",
        (key,),
    ).fetchone()
    assert entry is not None
    assert entry["entry_ref"] == "adoption:" + body["receipt_ref"]
    assert entry["timeline"] == "official" and entry["source_kind"] == "trial_adoption"
    assert entry["scenario_ref"] == scenario_ref and entry["draft_ref"] == moved["draft_ref"]
    assert entry["plan_ref"] == data["official_plan"]["plan_ref"] and entry["plan_version"] == 2
    assert entry["receipt_ref"] == body["receipt_ref"]

    # 决策历史条目摘要与从库重读方案的摘要逐项相等。
    with candidate_read_snapshot(case.conn):
        reloaded = load_verified_scenario(case.conn, scenario_ref)
    packet = TrialPacket(scenario_ref, entry["entry_ref"], reloaded.saved, reloaded.head, reloaded.rows, reloaded.origin)
    objective, static_digest, calendar_digest = extract_entry_condition_digests(packet, history_window_bounds(packet))
    assert (entry["objective_json"], entry["static_condition_digest"], entry["default_7d_calendar_digest"]) == (
        canonical_json(objective),
        static_digest,
        calendar_digest,
    )

    # 采用历史接口可见本次采用记录。
    history, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        scenario_ref, status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    assert history["total_adoptions"] == 1
    assert history["items"][0]["adoption"]["reason"] == SAVE_ADOPT_INPUT["reason"]
    assert history["items"][0]["adoption"]["declared_operator"] == SAVE_ADOPT_INPUT["declared_operator"]


def test_save_and_adopt_blocks_on_blocker_and_leaves_no_scenario_impacts_or_plan(trial_case, monkeypatch):
    from core.models import workbench_trial_scenario_archive as archive_mod
    from core.services.workbench.trial import adoption as adoption_mod
    from core.services.workbench.trial import scenario_build as scenario_build_mod

    case = trial_case
    second = case.operation(seq=2, setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn, 1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": second, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="sa-block-create-01")
    client = api(case)
    path = DRAFT_BASE + draft["draft_ref"]

    # 先拿到合法预检写票，再停用 O2 制造 blocker；阻断时 0 次编码归档且零落库。
    ok_preview = client.post(path + "/save-and-adopt-preview", json={"expected_revision": draft["revision"]}).get_json()["data"]
    assert ok_preview["validation"]["can_adopt"] is True
    token = ok_preview["write_context"]["write_token"]

    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O2'")
    case.conn.commit()
    before_blocked = snapshot(case.conn)

    def forbid_encode(*_args, **_kwargs):
        raise AssertionError("存在采用阻断项时不应调用归档编码")

    with monkeypatch.context() as mp:
        mp.setattr(adoption_mod, "encode_prepared_scenario", forbid_encode)
        mp.setattr(scenario_build_mod, "encode_prepared_scenario", forbid_encode)
        mp.setattr(scenario_build_mod, "encode_scenario_resources", forbid_encode)
        mp.setattr(scenario_build_mod, "encode_scenario", forbid_encode)
        mp.setattr(archive_mod, "encode_scenario_resources", forbid_encode)
        mp.setattr(archive_mod, "encode_scenario", forbid_encode)
        blocked_preview = client.post(path + "/save-and-adopt-preview", json={"expected_revision": draft["revision"]})
        rejected = client.post(
            path + "/save-and-adopt",
            json={"write_token": token, "request_key": "sa-block-commit-01", "input": SAVE_ADOPT_INPUT},
        )
    assert blocked_preview.status_code == 200
    bdata = blocked_preview.get_json()["data"]
    assert bdata["draft_ref"] == draft["draft_ref"] and bdata["validation"]["status"] == "blocked"
    assert bdata["validation"]["can_adopt"] is False and bdata["write_context"]["write_token"] is None
    assert bdata["write_context"]["capabilities"] == {"trial.save_and_adopt": False}
    draft_task_refs = {task["task_ref"] for task in draft["tasks"]}
    issue_task_refs = {row["task_ref"] for row in bdata["validation"]["issues"] if "task_ref" in row}
    assert issue_task_refs and issue_task_refs <= draft_task_refs

    assert rejected.status_code == 409 and rejected.get_json()["error"]["code"] == "scenario_constraint_unproven"
    assert snapshot(case.conn) == before_blocked
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialScenarios").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario'").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 1


def test_save_and_adopt_rolls_back_scenario_and_impacts_on_adoption_failure(trial_case):
    # 场景一：真实可达的 official_scope_not_covered（候选只覆盖 B1，之后发布包含 B1+B2 的正式计划 v1，再基于旧候选建草稿）。
    case = trial_case
    cand_base = candidate(case)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T15:00:00"},
        ],
    )
    case.conn.commit()
    uncovered_draft = create(case, cand_base, key="sa-uncovered-create-01")
    client = api(case)
    before_uncovered = snapshot(case.conn)
    uncovered_preview = client.post(
        DRAFT_BASE + uncovered_draft["draft_ref"] + "/save-and-adopt-preview",
        json={"expected_revision": uncovered_draft["revision"]},
    ).get_json()["data"]
    assert uncovered_preview["validation"]["status"] == "blocked"
    assert uncovered_preview["validation"]["can_adopt"] is False
    assert [row["code"] for row in uncovered_preview["validation"]["issues"]] == ["official_scope_not_covered"]
    assert snapshot(case.conn) == before_uncovered

    # 场景二：同一写事务内方案与账单已写，随后正式版/回执写入失败 → 整事务回滚，无孤立方案与账单。
    good_draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="sa-rollback-create-01")
    good_preview = client.post(
        DRAFT_BASE + good_draft["draft_ref"] + "/save-and-adopt-preview",
        json={"expected_revision": good_draft["revision"]},
    ).get_json()["data"]
    assert good_preview["validation"]["can_adopt"] is True
    case.conn.execute(
        'CREATE TRIGGER sa_fail_receipt BEFORE INSERT ON "WorkbenchCommandReceipts"'
        " WHEN NEW.action='trial.save_and_adopt'"
        " BEGIN SELECT RAISE(ABORT,'injected save_and_adopt failure'); END"
    )
    case.conn.commit()
    before_tx = snapshot(case.conn)
    failed = client.post(
        DRAFT_BASE + good_draft["draft_ref"] + "/save-and-adopt",
        json={
            "write_token": good_preview["write_context"]["write_token"],
            "request_key": "sa-rollback-commit-01",
            "input": SAVE_ADOPT_INPUT,
        },
    )
    assert failed.status_code == 500
    assert failed.get_json()["error"]["code"] == "storage_failure"
    assert snapshot(case.conn) == before_tx
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialScenarios").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario'").fetchone()[0] == 0


def test_save_and_adopt_idempotency_conflict_stale_write_and_snapshot_stale(trial_case):
    case = trial_case
    draft = create(case, official(case), key="sa-idem-create-01")
    client = api(case)
    path = DRAFT_BASE + draft["draft_ref"]

    # 校验输入边界：退役的 confirm 报 400；空名称报 422 带 fields=['name']；省略 reason 补缺省说明。
    tok0 = client.post(
        path + "/save-and-adopt-preview", json={"expected_revision": draft["revision"]}
    ).get_json()["data"]["write_context"]["write_token"]
    bad_confirm = client.post(
        path + "/save-and-adopt",
        json={"write_token": tok0, "request_key": "sa-bad-confirm-01", "input": {**SAVE_ADOPT_INPUT, "confirm": True}},
    )
    assert bad_confirm.status_code == 400 and bad_confirm.get_json()["error"]["code"] == "invalid_input"

    bad_name = client.post(
        path + "/save-and-adopt",
        json={"write_token": tok0, "request_key": "trial-sa-bad-name-0001", "input": {"name": "   ", "declared_operator": "计划员"}},
    )
    assert bad_name.status_code == 422
    assert [row["path"] for row in bad_name.get_json()["error"]["fields"]] == ["name"]

    # 1. 预检后草稿被改 → stale_write。
    moved = changed(case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="sa-idem-change-01")
    stale_after_edit = client.post(
        path + "/save-and-adopt",
        json={"write_token": tok0, "request_key": "sa-stale-edit-01", "input": SAVE_ADOPT_INPUT},
    )
    assert stale_after_edit.status_code == 409
    assert stale_after_edit.get_json()["error"]["code"] == "stale_write"

    # 2. 重新预检并执行（省略 reason），验证同键重放与同键改名冲突。
    tok1 = client.post(
        path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}
    ).get_json()["data"]["write_context"]["write_token"]
    key1 = "sa-idem-commit-01"
    minimal_input = {"name": "首版一键方案", "declared_operator": "计划员"}
    committed = client.post(
        path + "/save-and-adopt",
        json={"write_token": tok1, "request_key": key1, "input": minimal_input},
    )
    assert committed.status_code == 200, committed.get_json()
    first_body = committed.get_json()
    assert first_body["data"]["official_plan"]["version"] == 2
    head_reason = case.conn.execute(
        "SELECT reason FROM ScheduleHistory WHERE request_key=?", (key1,)
    ).fetchone()[0]
    assert head_reason == "正式采用试调方案"

    replayed = client.post(
        path + "/save-and-adopt",
        json={"write_token": "expired-token", "request_key": key1, "input": minimal_input},
    )
    assert replayed.status_code == 200
    assert replayed.get_json() == {**first_body, "replayed": True}

    conflict = client.post(
        path + "/save-and-adopt",
        json={
            "write_token": tok1,
            "request_key": key1,
            "input": {"name": "改名冲突", "declared_operator": "计划员"},
        },
    )
    assert conflict.status_code == 409
    assert conflict.get_json()["error"]["code"] == "request_key_conflict"

    # 3. 预检后另一方案先被采用 → 预检交出 trial_baseline_changed，持旧票提交仍返 409 snapshot_stale。
    draft2 = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="sa-race-create-01")
    path2 = DRAFT_BASE + draft2["draft_ref"]
    tok2 = client.post(
        path2 + "/save-and-adopt-preview", json={"expected_revision": draft2["revision"]}
    ).get_json()["data"]["write_context"]["write_token"]
    sibling_saved = trial_service(case.conn).save(
        draft2["draft_ref"],
        {"name": "兄弟方案先采用"},
        draft2["write_context"]["write_token"],
        "sa-race-sibling-save-01",
    )["data"]
    sibling_tok = preview(case, sibling_saved)
    sibling_adopted = adoption_service(case.conn).adopt(
        sibling_saved["scenario_ref"], sibling_tok, "sa-race-sibling-adopt-01", INTENT
    )
    assert sibling_adopted["data"]["official_plan"]["version"] == 3

    stale_preview = client.post(
        path2 + "/save-and-adopt-preview", json={"expected_revision": draft2["revision"]}
    )
    assert stale_preview.status_code == 200
    stale_preview_data = stale_preview.get_json()["data"]
    assert stale_preview_data["validation"]["status"] == "blocked"
    assert stale_preview_data["validation"]["can_adopt"] is False
    assert [row["code"] for row in stale_preview_data["validation"]["issues"]] == ["trial_baseline_changed"]
    assert [row["code"] for row in stale_preview_data["write_context"]["blocked_reasons"]] == ["trial_baseline_changed"]
    assert stale_preview_data["write_context"]["write_token"] is None

    stale_baseline = client.post(
        path2 + "/save-and-adopt",
        json={"write_token": tok2, "request_key": "sa-race-commit-02", "input": SAVE_ADOPT_INPUT},
    )
    assert stale_baseline.status_code == 409
    assert stale_baseline.get_json()["error"]["code"] == "snapshot_stale"

    # 4. 放弃后的草稿匹配当前修订预检阻断 draft_closed，持旧票执行报 stale_write。
    draft3 = create(case, {"base": {"plan_ref": case.plan_ref(3)}}, key="sa-discard-create-01")
    path3 = DRAFT_BASE + draft3["draft_ref"]
    tok3 = client.post(
        path3 + "/save-and-adopt-preview", json={"expected_revision": draft3["revision"]}
    ).get_json()["data"]["write_context"]["write_token"]
    trial_service(case.conn).discard(
        draft3["draft_ref"], {"confirm": True}, draft3["write_context"]["write_token"], "trial-sa-discard-0001"
    )
    discarded_rev = read_draft(case.conn, draft3["draft_ref"])["revision"]
    discarded_preview = client.post(
        path3 + "/save-and-adopt-preview", json={"expected_revision": discarded_rev}
    ).get_json()["data"]
    assert discarded_preview["validation"]["status"] == "blocked"
    assert [row["code"] for row in discarded_preview["validation"]["issues"]] == ["draft_closed"]
    discarded_commit = client.post(
        path3 + "/save-and-adopt",
        json={"write_token": tok3, "request_key": "sa-discard-commit-01", "input": SAVE_ADOPT_INPUT},
    )
    assert discarded_commit.status_code == 409
    assert discarded_commit.get_json()["error"]["code"] == "stale_write"


def test_save_and_adopt_allows_hold_window_warning_and_adopts_cleanly(trial_case):
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"},
        ],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="sa-warn-create-01")
    b1_idx = next(idx for idx, row in enumerate(draft["tasks"]) if row["batch_id"] == "B1")
    moved = changed(
        case,
        draft,
        task=b1_idx,
        start="2026-09-15T13:00:00",
        machine="M1",
        operator="O1",
        key="sa-warn-change-01",
    )
    assert moved["validation"]["constraints_status"] == "warning"

    client = api(case)
    path = DRAFT_BASE + moved["draft_ref"]
    prev = client.post(path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]}).get_json()["data"]
    assert prev["validation"]["status"] == "warning"
    assert prev["validation"]["can_adopt"] is True
    assert [row["code"] for row in prev["validation"]["issues"]] == ["hold_window_override"]
    assert prev["validation"]["issues"][0]["task_ref"] == moved["tasks"][b1_idx]["task_ref"]

    resp = client.post(
        path + "/save-and-adopt",
        json={
            "write_token": prev["write_context"]["write_token"],
            "request_key": "sa-warn-commit-01",
            "input": SAVE_ADOPT_INPUT,
        },
    )
    assert resp.status_code == 200, resp.get_json()
    adopted = resp.get_json()["data"]
    assert adopted["official_plan"]["version"] == 2
    retentions = dict(case.conn.execute("SELECT op_id, retention_reason FROM Schedule WHERE version=2"))
    assert retentions == {case.op_id: "none", b2_op: "none"}
    saved_detail = read_scenario(case.conn, adopted["scenario_ref"])
    assert saved_detail["frozen_operation_refs"] == []


def test_ordinary_save_takes_the_compact_archive_path_and_its_encoding_round_trips(trial_case, monkeypatch):
    """普通保存与保存并采用共用同一组紧凑归档原语：保存期间不算资源占用、任务投影与换型明细，回执只带
    {draft_ref, scenario_ref, name}；按回执的方案编号读回落库的方案头与方案行（原安排按草稿行联查），解码后与保存时的
    草稿逐行对得上。"""
    from core.models.workbench_trial_codec import load_object
    from core.models.workbench_trial_scenario_archive import scenario_snapshot, validate_scenario_resources
    from core.services.workbench.trial import capacity as trial_capacity_mod
    from core.services.workbench.trial import preparation as trial_preparation_mod
    from core.services.workbench.trial import projection as trial_projection_mod
    from core.services.workbench.trial import service as trial_service_mod
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    case = trial_case
    draft = changed(case, create(case, key="cq-trial-create-iso-01"), key="cq-trial-change-iso-01")
    repo = WorkbenchTrialRepository(case.conn)

    def forbid(*_args, **_kwargs):
        raise AssertionError("紧凑保存不应调用 trial_capacity/tasks_projection/trial_changeovers")

    with monkeypatch.context() as heavy:
        for mod in (trial_capacity_mod, trial_projection_mod, trial_service_mod):
            heavy.setattr(mod, "trial_capacity", forbid)
        heavy.setattr(trial_projection_mod, "tasks_projection", forbid)
        for mod in (trial_preparation_mod, trial_projection_mod, trial_service_mod):
            heavy.setattr(mod, "trial_changeovers", forbid)
        receipt = trial_service(case.conn).save(
            draft["draft_ref"], {"name": "Isomorphic Check"}, draft["write_context"]["write_token"], "cq-trial-save-iso-01"
        )
    assert receipt["result"] == "committed", receipt
    assert set(receipt["data"]) == {"draft_ref", "scenario_ref", "name"}, receipt
    assert receipt["data"]["draft_ref"] == draft["draft_ref"] and receipt["data"]["name"] == "Isomorphic Check"
    scenario_ref = receipt["data"]["scenario_ref"]
    archives = repo.scenario_archives(scenario_ref)
    stored_header = load_object(archives["snapshot_json"])
    assert {"comparison", "time_scope"}.isdisjoint(stored_header["snapshot"])
    assert {"frozen_operation_refs", "freeze_policy", "unplanned_execution"} <= set(stored_header["snapshot"])
    decoded = [
        (stored, load_object(stored["original_json"]), load_object(stored["current_json"]),
         load_object(stored["payload_json"]))
        for stored in repo.iter_scenario_rows(scenario_ref)
    ]
    reloaded_saved, reloaded_rows = scenario_snapshot(stored_header, decoded)
    assert (reloaded_saved["scenario_ref"], reloaded_saved["draft_ref"], reloaded_saved["name"], reloaded_saved["status"]) == (
        scenario_ref, draft["draft_ref"], "Isomorphic Check", "saved")
    draft_rows = repo.draft_rows(draft["draft_ref"])
    assert reloaded_saved["task_count"] == len(reloaded_rows) == len(draft_rows)
    assert [
        (row["draft_row_ref"], row["draft_task_ref"], row["operation_ref"], row["ordinal"], row["original"], row["current"],
         row["source_row_ref"], row["source_task_ref"])
        for row in reloaded_rows
    ] == [
        (row["row_ref"], row["task_ref"], row["operation_ref"], row["ordinal"], load_object(row["original_json"]),
         load_object(row["current_json"]), row["source_row_ref"], row["source_task_ref"])
        for row in draft_rows
    ]
    assert {row["task_ref"] for row in reloaded_rows}.isdisjoint(row["task_ref"] for row in draft_rows)
    validate_scenario_resources(load_object(archives["resources_json"]))
    # 对比汇总与时间范围不进归档，读回方案时按落盘的影响账单与方案行重建。
    reopened = read_scenario(case.conn, scenario_ref)
    assert "comparison" in reopened and "time_scope" in reopened


def test_trial_hold_window_anchors_to_creation_baseline_across_version_bump_while_live_pin_and_adopt_use_current(trial_case):
    """P2：换版（v1 -> v2）后原 v1 草稿同修订重读保留不重排时段黄灯（锚定建稿底盘），实时钉死与采用门禁仍读当前正式版 v2。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"},
        ],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="p2-anchor-create-01")
    b1_idx = next(idx for idx, row in enumerate(draft["tasks"]) if row["batch_id"] == "B1")
    moved = changed(
        case,
        draft,
        task=b1_idx,
        start="2026-09-15T13:00:00",
        machine="M1",
        operator="O1",
        key="p2-anchor-move-01",
    )
    assert moved["validation"]["constraints_status"] == "warning"
    assert [row["code"] for row in moved["validation"]["issues"]] == ["hold_window_override"]
    assert "在建稿时的正式计划中已有安排，按本次不重排时段" in moved["validation"]["issues"][0]["message"]
    assert "试调已改动它的安排" in moved["validation"]["issues"][0]["message"]
    rev_before = moved["revision"]

    # 发布新正式版 v2，把 B1 排到不重排时段之外，并钉死 B2 在新槽位：
    # 同修订重读原 v1 草稿仍保留 B1 的不重排时段黄灯，同时 B2 受实时 v2 钉死硬约束拦截，采用预检仍由实时基准拦下。
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-18T08:00:00", "end_time": "2026-09-18T11:00:00"},
            {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-16T08:00:00", "end_time": "2026-09-16T11:00:00"},
        ],
    )
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B2'")
    case.conn.commit()

    reread = read_draft(case.conn, moved["draft_ref"])
    assert reread["revision"] == rev_before
    assert reread["baseline_freshness"]["current"] is False
    issues_by_code = {item["code"]: item for item in reread["validation"]["issues"]}
    assert "hold_window_override" in issues_by_code
    assert issues_by_code["hold_window_override"]["severity"] == "warning"
    assert "pinned_arrangement_changed" in issues_by_code
    assert issues_by_code["pinned_arrangement_changed"]["severity"] == "blocker"

    client = api(case)
    prev = client.post(
        DRAFT_BASE + moved["draft_ref"] + "/save-and-adopt-preview",
        json={"expected_revision": rev_before},
    ).get_json()["data"]
    assert prev["validation"]["status"] == "blocked"
    assert prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in prev["validation"]["issues"]] == ["trial_baseline_changed"]


def test_trial_fresh_historical_draft_warns_accurately_and_keeps_missing_prefix_skip(trial_case):
    """P2：基于历史正式版建稿且未手工改动时，黄灯文案准确说明与保留安排不同而非误导“试调已改动”；
    建稿准入版缺前道槽位时，前道仍保留在候选工序中使整批前缀缺失照常跳过不误冻后道。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op1 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    b2_op2 = case.operation("B2", seq=2, machine_id="M3", operator_id="O3", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op1, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op2, "machine_id": "M3", "operator_id": "O3",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T15:00:00"},
        ],
    )
    # v2 中 B1 仍在窗内但换了槽位；B2 只有后道 b2_op2 在窗内而前道 b2_op1 无槽（缺前道，应整批不冻）。
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T13:00:00", "end_time": "2026-09-09T16:00:00"},
            {"op_id": b2_op2, "machine_id": "M3", "operator_id": "O3",
             "start_time": "2026-09-09T15:00:00", "end_time": "2026-09-09T18:00:00"},
        ],
    )
    case.conn.commit()

    # 基于历史版 v1 建稿（零手工改动）：B1 出准确黄灯（不说“试调已改动”），B2 因 v2 缺前道 b2_op1 槽位不误报黄灯。
    fresh = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="p2-hist-create-01")
    assert fresh["validation"]["constraints_status"] == "warning"
    assert len(fresh["validation"]["issues"]) == 1
    warning = fresh["validation"]["issues"][0]
    b1_task_ref = next(task["task_ref"] for task in fresh["tasks"] if task["batch_id"] == "B1")
    assert warning["code"] == "hold_window_override" and warning["severity"] == "warning"
    assert warning["task_ref"] == b1_task_ref
    assert "在建稿时的正式计划中已有安排，按本次不重排时段" in warning["message"]
    assert "当前试调安排与该保留安排不同" in warning["message"]
    assert "试调已改动它的安排" not in warning["message"]


def test_trial_draft_without_creation_baseline_keeps_hold_not_held_even_after_official_pin_appears(trial_case):
    """P2：建稿时无正式版（origin.window_basis 为 None）窗口保持 NOT_HELD；之后发布正式版并钉死批次，
    重读草稿仍执行实时钉死硬约束且不凭空冒出不重排时段黄灯。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    cand_base = candidate(case)
    draft = create(case, cand_base, key="p2-nobase-create-01")
    moved = changed(
        case,
        draft,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="p2-nobase-move-01",
    )
    assert moved["validation"] == {"constraints_status": "valid", "issues": []}

    publish_official_plan(
        case.conn,
        1,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}],
    )
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()

    reread = read_draft(case.conn, moved["draft_ref"])
    assert reread["baseline_freshness"]["current"] is False
    codes = [item["code"] for item in reread["validation"]["issues"]]
    assert "pinned_arrangement_changed" in codes
    assert "hold_window_override" not in codes


def test_trial_disabled_hold_window_with_pinned_batch_skips_window_basis_scan(trial_case, monkeypatch):
    """P2/B2：关闭不重排时段（仅启用批次钉死）时，试调核对不提前扫描 origin.window_basis，同时仍执行钉死硬约束。"""
    from core.services.workbench.facts.trial_origin import TrialOrigin

    case = trial_case
    case.config(freeze_window_enabled="no", freeze_window_days=3)
    publish_official_plan(
        case.conn,
        1,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="p2-skip-basis-create-01")
    moved = changed(
        case, draft, start="2026-09-15T08:00:00", machine="M1", operator="O1", key="p2-skip-basis-move-01"
    )
    assert moved["validation"] == {"constraints_status": "valid", "issues": []}

    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()

    def _forbid_window_basis(_self):
        raise AssertionError("关闭不重排时段时不应读取 origin.window_basis")

    monkeypatch.setattr(TrialOrigin, "window_basis", property(_forbid_window_basis))
    reread = read_draft(case.conn, moved["draft_ref"])
    assert [item["code"] for item in reread["validation"]["issues"]] == ["pinned_arrangement_changed"]
