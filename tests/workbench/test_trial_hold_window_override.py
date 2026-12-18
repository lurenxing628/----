"""不重排时段降级为黄灯（hold_window_override）与采用只交仍原样保留的窗口种子（kept_held）。"""

from contextlib import nullcontext
from datetime import datetime

from core.models.duration import HOUR_US
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import BASE, api, changed, create, service, written_scenario
from tests.workbench.trial_support import trial_case as trial_case


def _op_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
        (str(op_id),),
    ).fetchone()[0]


def _task_index(draft, op_ref):
    return next(idx for idx, task in enumerate(draft["tasks"]) if task["operation_ref"] == op_ref)


def _save(case, draft, name, key):
    svc = service(case.conn)
    saved = svc.save(draft["draft_ref"], {"name": name}, draft["write_context"]["write_token"], key)
    assert saved["result"] == "committed", saved
    return written_scenario(svc, saved)


def test_moving_hold_window_seed_out_warns_saves_only_kept_frozen_and_adopts_without_hold_retention(trial_case):
    """原窗口内两道工序 B1/B2：把 B1 改到窗外，草稿出黄灯、可保存、可采用；
    保存的 frozen_operation_refs 只含未改的 B2；采用预检 status=warning 且带黄灯；
    新正式版里 B1 的 retention_reason 不是 hold_window，未改的 B2 仍是 hold_window。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()
    b1_ref, b2_ref = _op_ref(case, case.op_id), _op_ref(case, b2_op)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="hold-override-create-01")
    assert draft["validation"] == {"constraints_status": "valid", "issues": []}
    assert all(
        task["edit_context"] == {"can_change": True, "blocked_reasons": [], "pause_constraint": None}
        for task in draft["tasks"]
    )

    b1_idx = _task_index(draft, b1_ref)
    moved = changed(case, draft, start="2026-09-15T08:00:00", machine="M1", operator="O1", task=b1_idx, key="hold-override-move-01")
    assert moved["validation"]["constraints_status"] == "warning"
    warnings = moved["validation"]["issues"]
    assert len(warnings) == 1
    assert warnings[0]["code"] == "hold_window_override" and warnings[0]["severity"] == "warning"
    assert warnings[0]["task_ref"] == moved["tasks"][b1_idx]["task_ref"]
    assert "在建稿时的正式计划中已有安排，按本次不重排时段" in warnings[0]["message"] and "试调已改动它的安排" in warnings[0]["message"]

    saved = _save(case, moved, "Move B1 out of hold window", "hold-override-save-01")
    assert saved["frozen_operation_refs"] == [b2_ref]
    assert {"freeze_policy", "unplanned_execution"}.isdisjoint(saved)
    from core.models.workbench_trial_codec import load_object
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    stored_snap = load_object(
        WorkbenchTrialRepository(case.conn).scenario_header_without_resources(saved["scenario_ref"])["snapshot_json"]
    )["snapshot"]
    assert stored_snap["freeze_policy"] == {
        "hold_window": {"start": "2026-09-09T00:00:00", "end": "2026-09-12T00:00:00"},
    }
    assert stored_snap["frozen_operation_refs"] == [b2_ref]
    saved_b1_task_ref = next(task["task_ref"] for task in saved["tasks"] if task["operation_ref"] == b1_ref)

    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["status"] == "warning" and checked["validation"]["can_adopt"] is True
    assert len(checked["validation"]["issues"]) == 1
    assert checked["validation"]["issues"][0]["code"] == "hold_window_override"
    assert checked["validation"]["issues"][0]["severity"] == "warning"
    assert checked["validation"]["issues"][0]["task_ref"] == saved_b1_task_ref

    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "hold-override-adopt-01", INTENT)
    assert adopted["result"] == "committed", adopted
    new_version = adopted["data"]["official_plan"]["version"]
    assert dict(
        case.conn.execute("SELECT op_id, retention_reason FROM Schedule WHERE version=?", (new_version,))
    ) == {case.op_id: "none", b2_op: "hold_window"}


def test_moved_hold_window_seed_whose_old_slot_overlaps_actuals_adopts_without_locked_overlap(trial_case):
    """被改动的窗口工序原时段在改动后被别的工序占用、且原时段与已报工实占重叠：
    采用只交仍原样保留的窗口种子，不再报 locked_execution_resource_overlap。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", due_date="2026-09-25")
    b3_op = case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-15T08:00:00",
                "end_time": "2026-09-15T11:00:00",
            },
            {
                "op_id": b3_op,
                "machine_id": "M3",
                "operator_id": "O3",
                "start_time": "2026-09-16T08:00:00",
                "end_time": "2026-09-16T11:00:00",
            },
        ],
    )
    case.conn.commit()

    # B3 已在 M1/O1 09-09 08:00..10:00 实际完工，与 B1 原窗口时段 08:00..11:00 重叠。
    reported = case.command(
        "create",
        case.task(1, b3_op),
        case.values(
            quantity=3,
            effective_processing_hours=2,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
        ),
    )
    assert reported["result"] == "committed", reported

    b1_ref, b2_ref = _op_ref(case, case.op_id), _op_ref(case, b2_op)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="hold-overlap-create-01")
    b1_idx = _task_index(draft, b1_ref)
    b2_idx = _task_index(draft, b2_ref)

    # 把 B1 移到窗外避让 B3 实占，再把 B2 排进 B1 原窗口时段的剩余空档（10:00..13:00）。
    step1 = changed(case, draft, start="2026-09-14T08:00:00", machine="M1", operator="O1", task=b1_idx, key="hold-overlap-move-b1")
    step2 = changed(case, step1, start="2026-09-09T10:00:00", machine="M1", operator="O1", task=b2_idx, key="hold-overlap-move-b2")
    assert step2["validation"]["constraints_status"] == "warning"
    assert [item["code"] for item in step2["validation"]["issues"]] == ["hold_window_override", "hold_window_override"]

    saved = _save(case, step2, "Cleared old seed overlap", "hold-overlap-save-01")
    assert saved["frozen_operation_refs"] == []

    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["status"] == "warning", checked["validation"]
    assert checked["validation"]["can_adopt"] is True and len(checked["validation"]["issues"]) == 2
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "hold-overlap-adopt-01", INTENT)
    assert adopted["result"] == "committed", adopted


def test_non_seed_moved_into_window_warns_unchanged_in_window_silent_and_point_bounds(trial_case):
    """窗外非种子调进窗口出黄灯；窗内原本就有且未改的非种子不报；零时长点落在窗口起点算进窗、落在止点不算。"""
    case = trial_case
    # B2 带 ready_date=2026-09-10，使候选把它排在 09-10 08:00（窗内 [09-10 08:00, 09-11 10:00]）且不是原窗口种子；
    # B3 零时长点由候选排在 09-09 08:00（窗外），之后可精确挪到窗口起点 09-10T08:00:00 与止点 09-11T10:00:00。
    case.batch("B2", due_date="2026-09-25", ready_date="2026-09-10")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", due_date="2026-09-25")
    point_op = case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=0)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T11:00:00",
            },
            {
                "op_id": point_op,
                "machine_id": "M3",
                "operator_id": "O3",
                "start_time": "2026-09-14T08:00:00",
                "end_time": "2026-09-14T08:00:00",
            },
        ],
    )
    case.conn.commit()

    accepted = case.accept(
        key="hold-bounds-run-01",
        settings=case.settings(
            "B1",
            "B2",
            "B3",
            start_date="2026-09-09",
            hold_window={"start": "2026-09-10T08:00:00", "end": "2026-09-11T10:00:00"},
        ),
    )
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    candidate_ref = run["candidates"][0]["candidate_ref"]

    b2_ref, point_ref = _op_ref(case, b2_op), _op_ref(case, point_op)
    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="hold-bounds-create-01")
    b2_idx = _task_index(draft, b2_ref)
    point_idx = _task_index(draft, point_ref)

    # B2 原本就在窗口内（09-10 08:00..11:00），且不是原窗口种子、未改过 -> 不报黄灯；
    # B3 零时长点原本在窗外（>= 09-11 10:00）。
    assert "2026-09-10T08:00:00" <= draft["tasks"][b2_idx]["start"] < "2026-09-11T10:00:00"
    assert draft["tasks"][point_idx]["start"] >= "2026-09-11T10:00:00"
    assert draft["validation"] == {"constraints_status": "valid", "issues": []}

    # 把 B2 移到窗外（非种子移出窗口不报），再调回窗内（改动且在窗内 -> 出“被调进窗口”黄灯）。
    moved_b2_out = changed(
        case,
        draft,
        start="2026-09-15T08:00:00",
        machine="M2",
        operator="O2",
        task=b2_idx,
        key="hold-bounds-b2-out",
    )
    assert moved_b2_out["validation"] == {"constraints_status": "valid", "issues": []}

    moved_b2_in = changed(
        case,
        moved_b2_out,
        start="2026-09-10T11:00:00",
        machine="M2",
        operator="O2",
        task=b2_idx,
        key="hold-bounds-b2-in",
    )
    b2_warnings = [item for item in moved_b2_in["validation"]["issues"] if item["code"] == "hold_window_override"]
    assert len(b2_warnings) == 1
    assert b2_warnings[0]["severity"] == "warning"
    assert "被调进了本次试调的不重排时段" in b2_warnings[0]["message"]

    # 移回窗外清掉 B2 黄灯，再测零时长点在窗口精确起止边界（09-10 08:00 / 09-11 10:00）的判定。
    reset_b2 = changed(
        case,
        moved_b2_in,
        start="2026-09-15T08:00:00",
        machine="M2",
        operator="O2",
        task=b2_idx,
        key="hold-bounds-b2-out-2",
    )
    assert reset_b2["validation"] == {"constraints_status": "valid", "issues": []}

    at_start = changed(
        case,
        reset_b2,
        start="2026-09-10T08:00:00",
        machine="M3",
        operator="O3",
        task=point_idx,
        key="hold-bounds-point-start",
    )
    assert at_start["validation"]["constraints_status"] == "warning"
    assert [item["code"] for item in at_start["validation"]["issues"]] == ["hold_window_override"]
    assert "被调进了本次试调的不重排时段" in at_start["validation"]["issues"][0]["message"]

    at_end = changed(
        case,
        at_start,
        start="2026-09-11T10:00:00",
        machine="M3",
        operator="O3",
        task=point_idx,
        key="hold-bounds-point-end",
    )
    assert at_end["validation"] == {"constraints_status": "valid", "issues": []}


def test_blocker_allows_ordinary_save_but_adoption_preview_blocks_only_blocker(trial_case):
    """同时存在黄灯和 blocker 时：普通保存允许通过，采用预检只按 blocker 拦下（不把黄灯错报成 blocker）。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-15T08:00:00",
                "end_time": "2026-09-15T11:00:00",
            },
        ],
    )
    case.conn.commit()
    b1_ref = _op_ref(case, case.op_id)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="hold-blocker-create-01")
    b1_idx = _task_index(draft, b1_ref)

    # 把 B1 改到窗外且与 B2 在 M2/O2 上重叠：同时触发 hold_window_override（warning）和资源冲突（blocker）。
    conflicted = changed(
        case,
        draft,
        start="2026-09-15T08:00:00",
        machine="M2",
        operator="O2",
        task=b1_idx,
        key="hold-blocker-move-01",
    )
    assert conflicted["validation"]["constraints_status"] == "blocked"
    assert {item["code"] for item in conflicted["validation"]["issues"]} >= {
        "hold_window_override",
        "machine_overlap",
    }

    saved = _save(case, conflicted, "With warning and blocker", "hold-blocker-save-01")
    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["status"] == "blocked"
    assert checked["validation"]["can_adopt"] is False
    issue_codes = {item["code"] for item in checked["validation"]["issues"]}
    assert "machine_overlap" in issue_codes
    assert "hold_window_override" not in issue_codes
    assert all(item["severity"] == "blocker" for item in checked["validation"]["issues"])


def test_hold_window_prefix_seed_outside_window_still_warns_when_moved(trial_case):
    """同批后道落入不重排时段、前道自身在窗外而被连带保留（prefix seed）：改动前道仍出“已改动保留安排”黄灯。"""
    case = trial_case
    op2 = case.operation(seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op2,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T11:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M3",
                "operator_id": "O3",
                "start_time": "2026-09-15T08:00:00",
                "end_time": "2026-09-15T11:00:00",
            },
        ],
    )
    case.conn.commit()
    accepted = case.accept(
        key="hold-prefix-run-01",
        settings=case.settings(
            "B1",
            "B2",
            start_date="2026-09-09",
            hold_window={"start": "2026-09-10T00:00:00", "end": "2026-09-12T00:00:00"},
        ),
    )
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    candidate_ref = run["candidates"][0]["candidate_ref"]

    op1_ref, op2_ref = _op_ref(case, case.op_id), _op_ref(case, op2)
    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="hold-prefix-create-01")
    op1_idx = _task_index(draft, op1_ref)

    # op1 自身在 09-09（窗外），因 op2 在 09-10..09-12 窗内而被连带保留；把 op1 改机或微调即出“建稿时正式计划已有安排应予保留”黄灯。
    moved = changed(case, draft, start="2026-09-09T09:00:00", machine="M1", operator="O1", task=op1_idx, key="hold-prefix-move-01")
    assert moved["validation"]["constraints_status"] == "warning"
    assert len(moved["validation"]["issues"]) == 1
    assert moved["validation"]["issues"][0]["code"] == "hold_window_override"
    assert "在建稿时的正式计划中已有安排，按本次不重排时段" in moved["validation"]["issues"][0]["message"]

    saved = _save(case, moved, "Moved prefix seed", "hold-prefix-save-01")
    assert saved["frozen_operation_refs"] == [op2_ref]


def test_all_paused_operations_keep_hold_window_and_warn_on_move_into_window(trial_case):
    """A04：v1 启用 hold_window 且全部工序已开工并暂停（eligible_for_retention == []，仅暂停余段可移动）；
    将暂停余段移入来源 hold_window 内，草稿 GET 与 adopt-preview 均保留 hold_window 保护范围并报 warning。"""
    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    publish_official_plan(
        case.conn,
        1,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-15T08:00:00", "end_time": "2026-09-15T11:00:00"}],
    )
    case.conn.commit()
    op_ref = _op_ref(case, case.op_id)
    rep = case.command(
        "create",
        case.task(1, case.op_id),
        case.values(quantity=1, effective_processing_hours=1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00"),
    )
    assert rep["result"] == "committed", rep
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 10, 0)).register_pause(
        op_ref, {"reason": "让机暂停", "declared_operator": "班长"}, request_key="hold-a04-pause-01"
    )
    assert paused["result"] == "committed", paused

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="hold-a04-create-01")
    # publish_official_plan 以 min(start_time)=2026-09-15 为起算日，hold_window 为 [09-15, 09-18)；
    # 先移到窗外 09-21 清零校验告警，再移入来源 hold_window 内 09-16 锁定全暂停场景仍保留 hold_window 保护范围。
    outside = changed(case, draft, start="2026-09-21T08:00:00", machine="M1", operator="O1", task=0, key="hold-a04-out-0001")
    assert outside["validation"] == {"constraints_status": "valid", "issues": []}
    moved = changed(case, outside, start="2026-09-16T08:00:00", machine="M1", operator="O1", task=0, key="hold-a04-in-0001")
    assert (moved["tasks"][0]["start"], moved["tasks"][0]["end"]) == ("2026-09-16T08:00:00", "2026-09-16T10:00:00")

    client = api(case)
    got = client.get(f"{BASE}/drafts/{moved['draft_ref']}")
    assert got.status_code == 200, got.get_json()
    draft_val = got.get_json()["data"]["validation"]
    assert draft_val["constraints_status"] == "warning"
    assert [(i["code"], i["severity"]) for i in draft_val["issues"]] == [("hold_window_override", "warning")]

    saved = _save(case, moved, "Paused in hold window", "hold-a04-save-0001")
    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["status"] == "warning" and checked["validation"]["can_adopt"] is True
    assert [(i["code"], i["severity"]) for i in checked["validation"]["issues"]] == [("hold_window_override", "warning")]
