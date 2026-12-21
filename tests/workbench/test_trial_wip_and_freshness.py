"""试调在制处置（续占/暂停余段/换型/T1-9 顶班）与试调假过期收口（T5-5）端到端回归测试。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

import pytest

from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService
from core.services.workbench.trial.adoption_validation import validate_trial_adoption
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
from tests.workbench.trial_adoption_support import INTENT as TRIAL_INTENT
from tests.workbench.trial_adoption_support import save_and_adopt_service
from tests.workbench.trial_support import (
    BASE,
    NOW,
    api,
    batch_command,
    change,
    changed,
    create,
    official,
    read_draft,
    read_scenario,
    report_internal,
    save_scenario,
    service,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def _trial_adopter(conn, evaluated_at: datetime = NOW):
    return WorkbenchTrialAdoptionService(
        conn,
        integration_enabled=True,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: evaluated_at,
    )


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
        (str(op_id),),
    ).fetchone()[0]


def _run_and_adopt(case, key: str, *batch_ids: str, start_date: str, evaluated_at: datetime = NOW):
    settings = case.settings(*batch_ids, start_date=start_date, end_date="2026-09-20")
    accepted = case.accept(key=f"wip-trial-run-{key}-0001", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    adopter = WorkbenchRunCandidateAdoptionService(
        case.conn,
        integration_enabled=True,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: evaluated_at,
    )
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"], preview["validation"]
    adopted = adopter.adopt(
        cand_ref,
        preview["write_context"]["write_token"],
        f"wip-trial-adopt-{key}-0001",
        CANDIDATE_INTENT,
    )
    assert adopted["result"] == "committed", adopted
    return cand_ref, adopted["data"]["official_plan"]


def _task_of(data, batch_id: str):
    return next(task for task in data["tasks"] if task["batch_id"] == batch_id)


def _task_index(data, batch_id: str) -> int:
    return next(idx for idx, task in enumerate(data["tasks"]) if task["batch_id"] == batch_id)


def _issue_codes(data):
    return {item["code"] for item in data["validation"]["issues"]}


@pytest.mark.parametrize("source_kind", ["official", "candidate"])
def test_trial_wip_continuation_and_paused_remainder_lifecycle(trial_case, source_kind):
    """T1-7 / T1-9 / T1 测试第 10 条：
    - B1（100 件，准备 2h + 单件 0.5h）报工 60 件后于 10:00 登记暂停让机 → 剩余 40 件 = 22h，释放时刻 10:00；
    - B2（3 件，单件 1h）报工 1 件后设预计完工 15:00（晚于 NOW 12:00），且 O2 对 M2 取消正式授权（临时顶班，T1-9）；
    - 真实求解并采用得到 v2，从 v2 或该候选建试调草稿：原样建稿不报错、续占行不可拖、暂停余段按 22h 估时、
      拖到释放时刻前被拒、拖到释放时刻后通过并可保存、重开与再采用。"""
    case = trial_case
    batch_command(case, "B1", quantity=100)
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=3)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    # v1：2026-09-10 排产并采用
    _, v1 = _run_and_adopt(case, f"v1-{source_kind}", "B1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    # B1 08:00-10:00 报工 60 件后，10:00 登记暂停让机
    b1_rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            60,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert b1_rep["result"] == "committed", b1_rep
    progress_at_10 = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0))
    paused = progress_at_10.register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "紧急插单让机", "declared_operator": "班长"},
        request_key=f"wip-trial-pause-b1-{source_kind}",
    )
    assert paused["result"] == "committed", paused

    # B2 08:00-09:00 报工 1 件，填预计完工 2026-09-10T15:00:00；随后取消 O2 对 M2 的正式授权（模拟临时顶班）
    b2_rep = case.command(
        "create",
        case.task(v1["version"], b2_op),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert b2_rep["result"] == "committed", b2_rep
    progress_at_12 = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW)
    est = progress_at_12.set_finish_estimate(
        _op_ref(case.conn, b2_op),
        {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"},
        request_key=f"wip-trial-eta-b2-{source_kind}",
    )
    assert est["result"] == "committed", est

    # v2：带续占（B2）与暂停余段（B1, 22h）真实求解并采用
    cand_v2, v2 = _run_and_adopt(case, f"v2-{source_kind}", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)

    # 取消 O2 对 M2 的今日授权，验证 T1-9：续占尾段只核身份，不因临时顶班缺正式授权卡住试调
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id='O2' AND machine_id='M2'")
    case.conn.commit()

    base = {"plan_ref": v2["plan_ref"]} if source_kind == "official" else {"candidate_ref": cand_v2}
    draft = create(case, {"base": base}, key=f"wip-trial-create-{source_kind}")

    # 1. 原样建稿不报错
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    b1_task = _task_of(draft, "B1")
    b2_task = _task_of(draft, "B2")
    # 暂停余段按剩余 40 件算 22h（非 100 件 52h），且可拖，同时活草稿交出定型 pause_constraint
    assert b1_task["hours"]["total_hours"] == pytest.approx(22.0)
    assert b1_task["edit_context"]["can_change"] is True
    assert b1_task["edit_context"]["pause_constraint"] == {
        "paused_at": "2026-09-10T10:00:00",
        "reason": "紧急插单让机",
        "pause_release_at": "2026-09-10T10:00:00",
        "slot_quantity": 40,
    }
    # 续占行按预计完工固定、不可拖，且无 pause_constraint
    assert b2_task["execution_anchor"]["basis"] == "wip_continuation"
    assert (b2_task["start"], b2_task["end"]) == ("2026-09-10T09:00:00", "2026-09-10T15:00:00")
    assert b2_task["edit_context"]["can_change"] is False
    assert b2_task["edit_context"]["pause_constraint"] is None

    # 2. 拖续占行被拒
    with pytest.raises(WorkbenchCommandRejected) as cont_err:
        change(
            case,
            draft,
            task=_task_index(draft, "B2"),
            machine="M2",
            operator="O2",
            start="2026-09-10T11:00:00",
            key=f"wip-trial-drag-cont-{source_kind}",
        )
    assert cont_err.value.code == "execution_protected"

    # 3. 拖暂停余段到释放时刻（10:00）之前被拒
    with pytest.raises(WorkbenchCommandRejected) as release_err:
        change(
            case,
            draft,
            task=_task_index(draft, "B1"),
            machine="M1",
            operator="O1",
            start="2026-09-10T09:00:00",
            key=f"wip-trial-drag-before-{source_kind}",
        )
    assert release_err.value.code == "before_execution_release"

    # 4. 拖暂停余段到释放时刻之后（13:00）通过，并按 22h 算出正确完工（8h/工作日，跳 12-13 周末：10日3h + 11日8h + 14日8h + 15日3h = 15日11:00）
    moved_data = changed(
        case,
        draft,
        task=_task_index(draft, "B1"),
        machine="M1",
        operator="O1",
        start="2026-09-10T13:00:00",
        key=f"wip-trial-drag-after-{source_kind}",
    )
    assert moved_data["validation"]["constraints_status"] == "valid", moved_data["validation"]
    moved_b1 = _task_of(moved_data, "B1")
    assert (moved_b1["start"], moved_b1["end"]) == ("2026-09-10T13:00:00", "2026-09-15T11:00:00")
    assert moved_b1["hours"]["total_hours"] == pytest.approx(22.0)

    # 5. 保存、重开并正式采用
    saved = service(case.conn).save(
        moved_data["draft_ref"],
        {"name": f"WIP scenario {source_kind}"},
        moved_data["write_context"]["write_token"],
        f"wip-trial-save-scen-{source_kind}",
    )
    assert saved["result"] == "committed", saved
    saved_data = saved["data"]
    reopened = read_scenario(case.conn, saved_data["scenario_ref"])
    assert "pause_constraint" not in _task_of(reopened, "B1")["edit_context"]
    assert _task_of(reopened, "B1")["hours"]["total_hours"] == pytest.approx(22.0)

    adopter = _trial_adopter(case.conn, evaluated_at=NOW)
    preview = adopter.preview(saved_data["scenario_ref"])
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopted = adopter.adopt(
        saved_data["scenario_ref"],
        preview["write_context"]["write_token"],
        f"wip-trial-adopt-scen-{source_kind}",
        TRIAL_INTENT,
    )
    assert adopted["result"] == "committed", adopted


def test_trial_wip_changeovers_include_history_and_tail_segments(trial_case):
    """T1-7 换型：续占工序上午历史段（T1 08-10）+ 下午尾段（T1 11-15）之间插 T2（10-11），试调两侧换型均计 2 次。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.batch("B2", quantity=1)
    case.operation("B2", machine_id="M1", operator_id="O1", op_type_id="T2", op_type_name="Milling", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = _run_and_adopt(case, "chg-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))
    # B1 上午 08:00-10:00 报工 1 件；11:00 开工开放段（未结束）；预计完工 15:00
    r1 = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T10:00:00", effective_processing_hours=2.0),
    )
    assert r1["result"] == "committed", r1
    r2 = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        {
            "actual_start": "2026-09-10T11:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "declared_operator": "班长",
        },
    )
    assert r2["result"] == "committed", r2
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW)
    est = progress.set_finish_estimate(
        _op_ref(case.conn, case.op_id),
        {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"},
        request_key="wip-trial-chg-eta-b1-0001",
    )
    assert est["result"] == "committed", est

    # 真实重排：B2（T2，1h）正好排进 10:00-11:00 空隙
    cand_v2, _v2 = _run_and_adopt(case, "chg-v2", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    draft = create(case, {"base": {"candidate_ref": cand_v2}}, key="wip-trial-chg-create-0001")
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    b2_task = _task_of(draft, "B2")
    assert (b2_task["start"], b2_task["end"]) == ("2026-09-10T10:00:00", "2026-09-10T11:00:00")
    common = draft["comparison"]["changeover_common"]
    assert common["before"]["count"] == 2, common["before"]
    assert common["after"]["count"] == 2, common["after"]


def test_trial_save_then_edit_batch_remark_and_report_remark_still_adopts(trial_case):
    """T5 测试第 1 条（试调部分）：保存方案后改批次备注、改报工备注、改设备展示名，草稿无 trial_facts_changed，方案照常可采用，且改排的新槽按段归属取保存时锁定的名称。"""
    case = trial_case
    case.batch("B2", quantity=2)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "rem-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    rep = case.command(
        "create",
        case.task(v1["version"], b2_op),
        case.values(
            2,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["data"]["rows"][0]

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="wip-trial-rem-create-0001")
    moved = changed(case, draft, task=_task_index(draft, "B1"), machine="M1", operator="O1", start="2026-09-09T12:00:00", key="wip-trial-rem-change-0001")
    saved = service(case.conn).save(
        moved["draft_ref"],
        {"name": "Remark tolerant scenario"},
        moved["write_context"]["write_token"],
        "wip-trial-rem-save-0001",
    )["data"]

    # 修改批次备注、修改报工备注、修改设备展示名
    batch_command(case, "B1", remark="仅改批次备注")
    corrected = case.command(
        "correct",
        rep["report_ref"],
        {"original_revision_ref": rep["revision_ref"], "remark": "仅改报工备注", "reason": "补备注", "declared_operator": "班长"},
    )
    assert corrected["result"] == "committed", corrected
    case.conn.execute("UPDATE Machines SET name='Lathe 1 Renamed' WHERE machine_id='M1'")
    case.conn.commit()

    # 1. 新建的草稿重读不报 trial_facts_changed
    reread = read_draft(case.conn, moved["draft_ref"])
    assert "trial_facts_changed" not in _issue_codes(reread), reread["validation"]

    # 2. 方案采用预检与采用照常通过，且改排到 M1 的新槽按段归属保留方案保存时的设备名 'Lathe 1'
    evidence, _stamp = validate_trial_adoption(case.conn, saved["scenario_ref"], clock=lambda: NOW)
    assert evidence.task_snapshots[case.op_id]["machine_label"] == "Lathe 1"
    adopter = _trial_adopter(case.conn, evaluated_at=NOW)
    preview = adopter.preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopted = adopter.adopt(
        saved["scenario_ref"],
        preview["write_context"]["write_token"],
        "wip-trial-rem-adopt-0001",
        TRIAL_INTENT,
    )
    assert adopted["result"] == "committed", adopted


def test_trial_accepting_new_run_does_not_cause_stale_write_or_stale_read(trial_case):
    """T5 测试第 4 条：只受理一次新排产（推进 run_jobs 修订），打开的试调草稿续读不报 snapshot_stale，改稿/保存不报 stale_write。"""
    case = trial_case
    draft = create(case, official(case))
    client = api(case)
    resp = client.get(f"{BASE}/drafts/{draft['draft_ref']}")
    assert resp.status_code == 200, resp.get_json()
    snap = resp.get_json()["meta"]["snapshot_ref"]
    token = resp.get_json()["data"]["write_context"]["write_token"]
    task_ref = resp.get_json()["data"]["tasks"][0]["task_ref"]

    # 仅受理一次新排产（推进 run_jobs 修订，不采用）
    accepted = case.accept(key="unrelated-run-accept-01")
    assert accepted["run_ref"]

    # 1. 试调读票不含 run_jobs：续读照常 200
    reread = client.get(f"{BASE}/drafts/{draft['draft_ref']}?snapshot_ref={snap}")
    assert reread.status_code == 200, reread.get_json()

    # 2. 试调改稿写票不含全域 revisions：使用旧 write_token 改稿不报 stale_write
    change_resp = client.post(
        f"{BASE}/drafts/{draft['draft_ref']}/change",
        json={
            "write_token": token,
            "request_key": "trial-change-after-run-accept",
            "input": {
                "task_ref": task_ref,
                "machine_ref": case.ref("machine", "M2"),
                "operator_ref": case.ref("operator", "O2"),
                "start": "2026-09-09T13:00:00",
                "cascade_downstream": False,
            },
        },
    )
    assert change_resp.status_code == 200, change_resp.get_json()
    after_change = client.get(f"{BASE}/drafts/{draft['draft_ref']}")
    assert after_change.status_code == 200, after_change.get_json()
    save_token = after_change.get_json()["data"]["write_context"]["write_token"]

    # 再受理一次新排产，仍可用刚拿到的写票保存方案
    case.accept(key="unrelated-run-accept-02")
    saved = client.post(
        f"{BASE}/drafts/{draft['draft_ref']}/save",
        json={
            "write_token": save_token,
            "request_key": "trial-save-after-run-accept",
            "input": {"name": "Saved after run accept"},
        },
    )
    assert saved.status_code == 200, saved.get_json()


def test_trial_adoption_outside_batch_overlap_blocks_while_outside_remark_passes(trial_case):
    """T5-5 范围外批次执行变化：外批只改报工备注不拦试调采用；外批报工更正撞到试调所用机台同时段时被重叠复核拦下。"""
    case = trial_case
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    # 先在无正式计划时生成只含 B1（09-10 起日）的候选，再发布含 B1、B2 的正式计划 v1；
    # B2 在 09-09 报完工（落在 09-10 窗口前），基于只含 B1 的候选建试调稿时 B2 为真正的范围外批次且仍在 v1 任务中允许更正。
    cand_b1 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="wip-trial-out-cand-b1-0001", settings=case.settings("B1", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )["candidates"][0]["candidate_ref"]
    _, v1 = _run_and_adopt(case, "out-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    b2_rep = case.command(
        "create",
        case.task(v1["version"], b2_op),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["data"]["rows"][0]
    draft = create(case, {"base": {"candidate_ref": cand_b1}}, key="wip-trial-out-create-0001")
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "B1 only scenario"},
        draft["write_context"]["write_token"],
        "wip-trial-out-save-0001",
    )["data"]

    # 1. 外批 B2 仅改报工备注 → B1 试调方案仍可采用
    rem = case.command(
        "correct",
        b2_rep["report_ref"],
        {"original_revision_ref": b2_rep["revision_ref"], "remark": "外批补备注", "reason": "补备注", "declared_operator": "班长"},
    )
    assert rem["result"] == "committed", rem
    b2_rev = rem["data"]["rows"][0]["revision_ref"]
    adopter = _trial_adopter(case.conn, evaluated_at=NOW)
    prev_ok = adopter.preview(saved["scenario_ref"])
    assert prev_ok["validation"]["can_adopt"] is True, prev_ok["validation"]

    # 2. 外批 B2 更正报工改机到 M1 且时段与 B1（09-10 08-11）重叠 → 被现场重叠复核拦下
    overlap = case.command(
        "correct",
        b2_rep["report_ref"],
        {
            "original_revision_ref": b2_rev,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "actual_start": "2026-09-10T09:00:00",
            "actual_end": "2026-09-10T10:00:00",
            "reason": "更正机台",
            "declared_operator": "班长",
        },
    )
    assert overlap["result"] == "committed", overlap
    blocked = adopter.preview(saved["scenario_ref"])
    assert blocked["validation"]["can_adopt"] is False
    assert any(item["code"] == "execution_resource_overlap" for item in blocked["validation"]["issues"]), blocked["validation"]


def test_trial_pinned_batch_is_readonly_and_changed_scenario_blocks_adoption(trial_case):
    """Cluster 2 试调侧：
    ① 正式钉死后试调行只读（task_pinned）、调整被拒、且不混入 frozen_operation_refs；未改钉死批时改其他批可正常采用；
    ② 建稿改排后在外部钉死该批 → 草稿与采用预览报 pinned_arrangement_changed 并提示先解除该批次钉死，采用提交拒绝写出新正式版。"""
    case = trial_case
    case.batch("B2", quantity=1)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.config(freeze_window_enabled="no", freeze_window_days=0)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "pin-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    pinner = WorkbenchBatchPinService(case.conn)
    b1_ref = case.ref("batch", "B1")
    pinned_res = pinner.set_pin(b1_ref, {"pinned": True}, request_key="trial-pin-b1-on-0001")
    assert pinned_res["result"] == "committed", pinned_res

    # 1. 已钉死且行安排一致 → B1 只读不可改，不阻断改 B2 与采用，且不混入 frozen_operation_refs
    draft1 = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="trial-pin-create-01")
    assert draft1["validation"]["constraints_status"] == "valid", draft1["validation"]
    b1_task = _task_of(draft1, "B1")
    assert b1_task["locked"] is True
    assert b1_task["edit_context"]["can_change"] is False
    assert [item["code"] for item in b1_task["edit_context"]["blocked_reasons"]] == ["task_pinned"]
    assert "先解除该批次钉死" in b1_task["edit_context"]["blocked_reasons"][0]["message"]
    with pytest.raises(WorkbenchCommandRejected) as drag_err:
        change(
            case,
            draft1,
            task=_task_index(draft1, "B1"),
            machine="M2",
            operator="O2",
            start="2026-09-10T13:00:00",
            key="trial-pin-drag-b1-01",
        )
    assert drag_err.value.code == "task_pinned"

    moved_b2 = changed(
        case,
        draft1,
        task=_task_index(draft1, "B2"),
        machine="M2",
        operator="O2",
        start="2026-09-10T13:00:00",
        key="trial-pin-drag-b2-01",
    )
    saved1 = written_scenario(service(case.conn), service(case.conn).save(
        moved_b2["draft_ref"],
        {"name": "Keep pinned B1 move B2"},
        moved_b2["write_context"]["write_token"],
        "trial-pin-save-01",
    ))
    assert saved1["frozen_operation_refs"] == []
    adopter = _trial_adopter(case.conn, evaluated_at=NOW)
    prev1 = adopter.preview(saved1["scenario_ref"])
    assert prev1["validation"]["can_adopt"] is True, prev1["validation"]
    adopted2 = adopter.adopt(
        saved1["scenario_ref"],
        prev1["write_context"]["write_token"],
        "trial-pin-adopt-01",
        TRIAL_INTENT,
    )
    assert adopted2["result"] == "committed", adopted2
    v2 = adopted2["data"]["official_plan"]

    # 2. 先解钉 → 建试调把 B1 改到 M2/O2 13:00-16:00 并保存 → 外部重新钉死 B1 → 校验/采用预览/采用提交全拦
    assert pinner.set_pin(b1_ref, {"pinned": False}, request_key="trial-pin-b1-off-0001")["result"] == "committed"
    draft2 = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="trial-pin-create-02")
    moved_b1 = changed(
        case,
        draft2,
        task=_task_index(draft2, "B1"),
        machine="M2",
        operator="O2",
        start="2026-09-10T14:00:00",
        key="trial-pin-drag-b1-02",
    )
    assert moved_b1["validation"]["constraints_status"] == "valid", moved_b1["validation"]
    saved2 = service(case.conn).save(
        moved_b1["draft_ref"],
        {"name": "Changed B1 before external pin"},
        moved_b1["write_context"]["write_token"],
        "trial-pin-save-02",
    )["data"]
    # 拿一张钉死前的采用写票，验证钉死后即使重放旧写票也坚决拒绝写出新正式版
    pre_pin_preview = adopter.preview(saved2["scenario_ref"])
    assert pre_pin_preview["validation"]["can_adopt"] is True
    stale_adopt_token = pre_pin_preview["write_context"]["write_token"]

    assert pinner.set_pin(b1_ref, {"pinned": True}, request_key="trial-pin-b1-on-0002")["result"] == "committed"

    reread2 = read_draft(case.conn, moved_b1["draft_ref"])
    pinned_issues = [item for item in reread2["validation"]["issues"] if item["code"] == "pinned_arrangement_changed"]
    assert len(pinned_issues) == 1, reread2["validation"]
    assert "处理现场或先解除该批次钉死" in pinned_issues[0]["message"]

    blocked_preview = adopter.preview(saved2["scenario_ref"])
    assert blocked_preview["validation"]["can_adopt"] is False
    assert any(item["code"] == "pinned_arrangement_changed" for item in blocked_preview["validation"]["issues"])
    assert blocked_preview["write_context"]["write_token"] is None

    with pytest.raises(WorkbenchCommandRejected) as adopt_err:
        adopter.adopt(saved2["scenario_ref"], stale_adopt_token, "trial-pin-adopt-blocked-01", TRIAL_INTENT)
    assert adopt_err.value.code == "pinned_arrangement_changed"
    latest_ver = case.conn.execute("SELECT MAX(version) FROM Schedule").fetchone()[0]
    assert latest_ver == v2["version"]


def test_trial_outside_wip_continuation_tail_and_paused_release_in_change_and_save(trial_case):
    """Cluster 3 试调侧：
    ① 范围外 B2 报工至 09:00 并续占至 16:00，试调把 B1 拖入同人机 13:00-16:00，在改稿与保存阶段即报重叠冲突；
    ② 范围外 B2 转为 09:00 暂停让机后，13:00-16:00 释放无冲突、08:00-09:00 历史段仍报冲突；
    ③ 范围外 B2 的暂停余段正式排入 v2（13:00-15:00）后，该余段仍为有效计划预约，撞机继续报重叠。"""
    case = trial_case
    case.batch("B2", quantity=3)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    # 先在无正式计划时生成只含 B1 的候选，再发布含 B1、B2 的正式计划 v1，让 B2 成为真正的范围外在用底盘批次
    cand_b1 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="outside-wip-cand-b1-01", settings=case.settings("B1", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )["candidates"][0]["candidate_ref"]
    _, v1 = _run_and_adopt(case, "outside-wip-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    # 范围外 B2 报工 08:00-09:00（1/3 件），并设预计完工 16:00（远晚于原计划 11:00）
    rep = case.command(
        "create",
        case.task(v1["version"], b2_op),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW)
    est = progress.set_finish_estimate(
        _op_ref(case.conn, b2_op),
        {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"},
        request_key="outside-wip-eta-b2-01",
    )
    assert est["result"] == "committed", est

    # 1. 试调改稿把 B1 拖入 M2/O2 13:00-16:00（撞范围外 B2 续占尾段 09:00-16:00）→ 改稿和保存阶段即报重叠
    draft = create(case, {"base": {"candidate_ref": cand_b1}}, key="outside-wip-create-01")
    moved = changed(
        case,
        draft,
        task=_task_index(draft, "B1"),
        machine="M2",
        operator="O2",
        start="2026-09-10T13:00:00",
        key="outside-wip-drag-tail-01",
    )
    assert {"machine_overlap", "operator_overlap"} <= _issue_codes(moved), moved["validation"]
    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved["draft_ref"],
        {"name": "Overlap outside continuation tail"},
        moved["write_context"]["write_token"],
        "outside-wip-save-01",
    ))
    assert {"machine_overlap", "operator_overlap"} <= _issue_codes(saved), saved["validation"]

    # 2. 范围外 B2 于 09:00 登记暂停让机 → 新建草稿把 B1 拖到 M2/O2 13:00-16:00 无重叠、无释放未知；拖到 08:00 撞历史段报重叠
    progress_at_09 = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 0))
    paused = progress_at_09.register_pause(
        _op_ref(case.conn, b2_op),
        {"reason": "让机给急单", "declared_operator": "班长"},
        request_key="outside-wip-pause-b2-01",
    )
    assert paused["result"] == "committed", paused
    draft_after_pause = create(case, {"base": {"candidate_ref": cand_b1}}, key="outside-wip-create-02")
    moved_free = changed(
        case,
        draft_after_pause,
        task=_task_index(draft_after_pause, "B1"),
        machine="M2",
        operator="O2",
        start="2026-09-10T13:00:00",
        key="outside-wip-drag-free-01",
    )
    assert not ({"machine_overlap", "operator_overlap", "execution_resource_release_unknown"} & _issue_codes(moved_free)), (
        moved_free["validation"]
    )
    moved_hit_hist = changed(
        case,
        moved_free,
        task=_task_index(moved_free, "B1"),
        machine="M2",
        operator="O2",
        start="2026-09-10T08:00:00",
        key="outside-wip-drag-hist-01",
    )
    assert {"machine_overlap", "operator_overlap", "execution_resource_overlap"} <= _issue_codes(moved_hit_hist), (
        moved_hit_hist["validation"]
    )

    # 3. 重排把 B2 暂停余段正式排入 v2（09:00-11:00）→ 新草稿把 B1 拖入 M2/O2 09:00-11:00 命中已正式排入余段、准确报重叠
    _, v2 = _run_and_adopt(case, "outside-wip-v2", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    assert v2["version"] == v1["version"] + 1
    draft_v2 = create(case, {"base": {"candidate_ref": cand_b1}}, key="outside-wip-create-03")
    moved_hit_rem = changed(
        case,
        draft_v2,
        task=_task_index(draft_v2, "B1"),
        machine="M2",
        operator="O2",
        start="2026-09-10T09:00:00",
        key="outside-wip-drag-rem-01",
    )
    assert {"machine_overlap", "operator_overlap"} <= _issue_codes(moved_hit_rem), moved_hit_rem["validation"]


def test_trial_paused_remainder_from_old_official_plan_reopens_with_2h_matching_ledger(trial_case):
    """Cluster 6 试调三时点：原计划 v1 为 3 件×1h=3h，报 1 件后暂停剩 2 件，从旧 v1 建试调并拖到 13:00-15:00，
    保存重开后任务工时与工时账一致显示 2 小时（不再回原行重算全单 3 小时）。"""
    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "reopen-2h-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress_at_09 = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 0))
    paused = progress_at_09.register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "换模让机", "declared_operator": "班长"},
        request_key="reopen-2h-pause-01",
    )
    assert paused["result"] == "committed", paused

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="reopen-2h-create-01")
    moved = changed(
        case,
        draft,
        task=_task_index(draft, "B1"),
        machine="M1",
        operator="O1",
        start="2026-09-10T13:00:00",
        key="reopen-2h-drag-01",
    )
    assert moved["validation"]["constraints_status"] == "valid", moved["validation"]
    moved_task = _task_of(moved, "B1")
    assert (moved_task["start"], moved_task["end"]) == ("2026-09-10T13:00:00", "2026-09-10T15:00:00")
    assert moved_task["hours"]["total_hours"] == pytest.approx(2.0)

    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved["draft_ref"],
        {"name": "Paused 2h from old v1"},
        moved["write_context"]["write_token"],
        "reopen-2h-save-01",
    ))
    assert saved["operation_effort"]["items"][0]["slot_quantity"] == 2
    assert saved["operation_effort"]["items"][0]["required_standard_hours"] == pytest.approx(2.0)

    reopened = read_scenario(case.conn, saved["scenario_ref"])
    reopened_task = _task_of(reopened, "B1")
    assert reopened_task["hours"]["total_hours"] == pytest.approx(2.0)
    assert reopened_task["operation_effort"]["after"]["required_standard_hours"] == pytest.approx(2.0)


def test_trial_wip_continuation_transitioned_to_paused_allows_dragging_remainder(trial_case):
    """Cluster 6 保护顺序：工序先按 wip_continuation 排入 v2，随后现场登记暂停让机，再从 v2 建试调时允许拖动余段
    （受 pause_release_at 下界约束），不再被旧来源 wip_continuation 误报 scenario_execution_anchor_outdated 锁死。"""
    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "w2p-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress_at_12 = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW)
    assert progress_at_12.set_finish_estimate(
        _op_ref(case.conn, case.op_id),
        {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"},
        request_key="w2p-transition-eta-0001",
    )["result"] == "committed"

    # v2 以 wip_continuation 排入 B1（09:00-16:00）
    _, v2 = _run_and_adopt(case, "w2p-v2", "B1", start_date="2026-09-10", evaluated_at=NOW)
    ret_reason = case.conn.execute(
        "SELECT retention_reason FROM Schedule WHERE version=? AND op_id=?", (v2["version"], case.op_id)
    ).fetchone()[0]
    assert ret_reason == "wip_continuation"

    # 现场在 10:00 登记暂停让机，再基于 v2 建试调
    progress_at_10 = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0))
    assert progress_at_10.register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "临时停机让机", "declared_operator": "班长"},
        request_key="w2p-transition-pause-0001",
    )["result"] == "committed"

    draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="w2p-transition-create-0001")
    b1_task = _task_of(draft, "B1")
    assert "scenario_execution_anchor_outdated" not in _issue_codes(draft), draft["validation"]
    assert b1_task["edit_context"]["can_change"] is True, b1_task["edit_context"]

    # 拖到 pause_release_at（10:00）之前被拒
    with pytest.raises(WorkbenchCommandRejected) as early_err:
        change(
            case,
            draft,
            task=_task_index(draft, "B1"),
            machine="M1",
            operator="O1",
            start="2026-09-10T09:30:00",
            key="w2p-transition-drag-early-0001",
        )
    assert early_err.value.code == "before_execution_release"

    # 拖到 13:00 合法（2h -> 13:00-15:00），保存、重开与采用均通过
    moved = changed(
        case,
        draft,
        task=_task_index(draft, "B1"),
        machine="M1",
        operator="O1",
        start="2026-09-10T13:00:00",
        key="w2p-transition-drag-ok-0001",
    )
    assert moved["validation"]["constraints_status"] == "valid", moved["validation"]
    assert (_task_of(moved, "B1")["start"], _task_of(moved, "B1")["end"]) == ("2026-09-10T13:00:00", "2026-09-10T15:00:00")
    assert _task_of(moved, "B1")["hours"]["total_hours"] == pytest.approx(2.0)

    saved = service(case.conn).save(
        moved["draft_ref"],
        {"name": "Continuation to pause remainder"},
        moved["write_context"]["write_token"],
        "w2p-transition-save-0001",
    )["data"]
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    assert _task_of(reopened, "B1")["hours"]["total_hours"] == pytest.approx(2.0)
    adopter = _trial_adopter(case.conn, evaluated_at=NOW)
    preview = adopter.preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopted = adopter.adopt(
        saved["scenario_ref"], preview["write_context"]["write_token"], "w2p-transition-adopt-0001", TRIAL_INTENT
    )
    assert adopted["result"] == "committed", adopted


def test_check_trial_adoptable_work_allows_changed_continuation_and_blocks_zero_change():
    """A4 + #2：无自由待排工序时，按真实发布业务投影比对正式在用底盘。普通计划行：钉死原样保留零变化拦截，待料变化放行。
    在制续占：当前底盘与拟发布同为续占（同尾段、同机人、无暂停、同首开、同一份续占需求账）时完全相同拦截，只改尾段、
    只改冻结历史段、只改首开或只改需求账各自放行。"""
    from types import SimpleNamespace

    from core.models.enums import OperationEffortBasis
    from core.models.schedule_arrangement import ValidatedSchedulePayload, ValidatedScheduleRow
    from core.models.workbench_trial_adoption import TrialAdoptionBlocked
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
    from core.services.workbench.facts.history_documents import (
        FrozenSegment,
        HistoryDocuments,
        frozen_node_execution_from_row,
    )
    from core.services.workbench.facts.retention import RetentionSource
    from core.services.workbench.facts.version_archive import ActiveChassis
    from core.services.workbench.run.input_effort import continuation_operation_effort
    from core.services.workbench.trial.adoptable_work import check_trial_adoptable_work
    from core.shared.local_datetime import datetime_to_us
    from core.shared.strict_json import canonical_json
    from tests._support.algo_operations import make_batch_operation

    op_ref, other_ref, machine_ref, operator_ref, report_ref = (f"{n:048x}" for n in range(1, 6))
    t0630 = datetime(2026, 9, 10, 6, 30)
    t07 = datetime(2026, 9, 10, 7, 0)
    t0730 = datetime(2026, 9, 10, 7, 30)
    t08 = datetime(2026, 9, 10, 8, 0)
    t11 = datetime(2026, 9, 10, 11, 0)
    t16 = datetime(2026, 9, 10, 16, 0)

    def _prepared(retention_source, exec_facts):
        return SimpleNamespace(
            seeds=SimpleNamespace(to_schedule=[], retention_source_by_op_id={1: retention_source}),
            basis_kind_by_op_id={1: "planned"},
            execution_guard=SimpleNamespace(execution_facts=exec_facts),
            facts=SimpleNamespace(
                operation_refs={1: op_ref, 2: other_ref},
                refs={("machine", "M1"): machine_ref, ("operator", "O1"): operator_ref},
            ),
        )

    def _live(
        retention_reason,
        history_row,
        *,
        first_actual_start=None,
        frozen_segments=None,
    ):
        """第 1 版正式底盘：工序 1 排在 M1/O1 的 08:00-11:00；版本文档只按当前正式版本号取。"""
        chassis = ActiveChassis(
            version=1,
            batch_ids=frozenset({"B1"}),
            plan_rows={
                1: {
                    "op_id": 1,
                    "operation_ref": op_ref,
                    "start_us": datetime_to_us(t08),
                    "end_us": datetime_to_us(t11),
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "source": "internal",
                    "basis_kind": "planned",
                    "retention_reason": retention_reason,
                    "entry_report_ref": None,
                    "exit_report_ref": None,
                    "pause_ref": None,
                    "first_actual_start_us": None if first_actual_start is None else datetime_to_us(first_actual_start),
                }
            },
        )
        capture = SimpleNamespace(
            version_archive_scope=lambda _v: SimpleNamespace(
                deferred={},
                frozen_segments={} if frozen_segments is None else frozen_segments,
            ),
            operation_ids_by_ref={op_ref: 1, other_ref: 2},
        )
        documents = {1: HistoryDocuments(history_row.__getitem__)}
        return {
            "baseline": {"version": 1},
            "chassis": chassis,
            "capture": capture,
            "preflight_facts": SimpleNamespace(history_documents=documents.__getitem__),
        }

    def _payload(start, end):
        row = ValidatedScheduleRow(
            op_id=1, machine_id="M1", operator_id="O1", start_time=start, end_time=end, source="internal"
        )
        return ValidatedSchedulePayload(schedule_rows=[row], scheduled_op_ids={1})

    def _continuation(history_start, tail_start, eta, *, first_start):
        """开工后在 M1/O1 报过一段工、仍在加工的续占：历史段止于尾段起点，尾段续占到预计完工；首开是最早一笔报工的开工
        时刻（含不占历史段的零时长点报工）。"""
        return ExecutionFact(
            op_id=1,
            execution_frozen_segments=((history_start, tail_start, "M1", "O1", report_ref),),
            disposition_kind="continuation",
            continuation_tail_start=tail_start,
            continuation_eta=eta,
            first_actual_start=first_start,
        )

    def _ledger(target_quantity, remaining_quantity):
        effort = continuation_operation_effort(
            make_batch_operation(id=1, batch_id="B1"),
            target_quantity=target_quantity,
            quantity_basis="batch",
            remaining_quantity=remaining_quantity,
        )
        return {
            "effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value,
            "items": [dict(effort.to_dict(), operation_ref=op_ref)],
        }

    # 普通计划行：第 1 版没有冻结历史段、暂停，来源版本也没有需求账。
    plain_live = _live("none", {"operation_effort_json": None})
    pinned = _prepared(RetentionSource.BATCH_PINNED, {})

    # 1. 钉死原样保留：钉死标签只说明保护来源，安排、执行依据与待料都没变 → 拦截为 scenario_nothing_to_adopt
    with pytest.raises(TrialAdoptionBlocked) as blocked:
        check_trial_adoptable_work(pinned, _payload(t08, t11), {}, plain_live, adopted_effort=None)
    assert blocked.value.code == "scenario_nothing_to_adopt"

    # 2. 排入行一致但待料集合变化 → 放行
    check_trial_adoptable_work(pinned, _payload(t08, t11), {2: "material_not_ready"}, plain_live, adopted_effort=None)

    # 在制续占基准组：当前底盘冻结了 07:00-08:00 的历史报工段、07:00 首开与续占需求账，拟发布同为续占、同尾段 08:00-11:00。
    wip_live = _live(
        "wip_continuation",
        {"operation_effort_json": canonical_json(_ledger(3, 2))},
        first_actual_start=t07,
        frozen_segments={
            op_ref: (
                FrozenSegment(
                    start=t07,
                    end=t08,
                    machine_ref=machine_ref,
                    machine_label="Lathe 1",
                    operator_ref=operator_ref,
                    operator_label="Worker 1",
                    report_ref=report_ref,
                ),
            )
        },
    )
    current = wip_live["preflight_facts"].history_documents(1)
    wip_archive = wip_live["capture"].version_archive_scope(1)
    assert [(seg.start, seg.end, seg.report_ref) for seg in wip_archive.frozen_segments[op_ref]] == [
        (t07, t08, report_ref)
    ]
    current_exec = frozen_node_execution_from_row(
        wip_live["chassis"].plan_rows[1], wip_archive.frozen_segments[op_ref]
    )
    assert current_exec.pause_ref is None
    assert current_exec.first_actual_start == t07.isoformat()
    assert current.operation_effort.keys() == {op_ref}
    assert current.operation_effort[op_ref]["requirement_role"] == "retained"
    wip = _prepared(RetentionSource.WIP_CONTINUATION, {1: _continuation(t07, t08, t11, first_start=t07)})

    # ① 冻结历史段与需求账都和当前底盘一致 → 拦截为 scenario_nothing_to_adopt
    with pytest.raises(TrialAdoptionBlocked) as blocked:
        check_trial_adoptable_work(wip, _payload(t08, t11), {}, wip_live, adopted_effort=_ledger(3, 2))
    assert blocked.value.code == "scenario_nothing_to_adopt"

    # ② 只改冻结历史段起点 07:00 → 07:30（首开、尾段、需求账不变）→ 放行
    check_trial_adoptable_work(
        _prepared(RetentionSource.WIP_CONTINUATION, {1: _continuation(t0730, t08, t11, first_start=t07)}),
        _payload(t08, t11),
        {},
        wip_live,
        adopted_effort=_ledger(3, 2),
    )

    # ③ 只改需求账：续占剩余件数 2 → 1（目标 3、尾段、历史段不变）→ 放行
    check_trial_adoptable_work(wip, _payload(t08, t11), {}, wip_live, adopted_effort=_ledger(3, 1))

    # ④ 只改尾段：预计完工从 11:00 推到 16:00，冻结历史段与需求账不变 → 放行
    check_trial_adoptable_work(
        _prepared(RetentionSource.WIP_CONTINUATION, {1: _continuation(t07, t08, t16, first_start=t07)}),
        _payload(t08, t16),
        {},
        wip_live,
        adopted_effort=_ledger(3, 2),
    )

    # ⑤ 只改首开 07:00 → 06:30（零时长点报工不占历史段；历史段、尾段、需求账不变）→ 放行
    check_trial_adoptable_work(
        _prepared(RetentionSource.WIP_CONTINUATION, {1: _continuation(t07, t08, t11, first_start=t0630)}),
        _payload(t08, t11),
        {},
        wip_live,
        adopted_effort=_ledger(3, 2),
    )


def test_trial_stale_write_token_short_circuits_before_heavy_archive_and_ledger(trial_case, monkeypatch):
    """R2-A13 / 母题 E：改稿/保存/放弃持旧写票提交时，在标量 confirm_snapshot 阶段即返 409 stale_write，
    0 次读 draft_archives、draft_rows 与现场台账。"""
    from core.services.workbench.run.preflight_facts import LivePreflightFacts
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

    case = trial_case
    draft = create(case, official(case), key="light-token-create-01")
    stale_token = draft["write_context"]["write_token"]
    # 先合法改一次稿，推进 draft.revision，令旧 write_token 失效。
    change(case, draft, start="2026-09-09T12:00:00", machine="M1", operator="O1", key="light-token-advance-01")

    def forbid(*args, **kwargs):
        raise AssertionError("stale write_token must fail before loading draft_archives, draft_rows or the live read")

    monkeypatch.setattr(WorkbenchTrialRepository, "draft_archives", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "draft_rows", forbid)
    # 现场事实与台账只经受管现场读作用域打开：旧写票在打开它之前就被拒。
    monkeypatch.setattr(LivePreflightFacts, "open", forbid)

    svc = service(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as ch_err:
        svc.change(
            draft["draft_ref"],
            {
                "task_ref": draft["tasks"][0]["task_ref"],
                "machine_ref": case.ref("machine", "M2"),
                "operator_ref": case.ref("operator", "O2"),
                "start": "2026-09-09T13:00:00",
                "cascade_downstream": False,
            },
            stale_token,
            "light-token-stale-change-01",
        )
    assert (ch_err.value.code, ch_err.value.status) == ("stale_write", 409)

    with pytest.raises(WorkbenchCommandRejected) as sv_err:
        svc.save(draft["draft_ref"], {"name": "Should fail fast"}, stale_token, "light-token-stale-save-01")
    assert (sv_err.value.code, sv_err.value.status) == ("stale_write", 409)

    with pytest.raises(WorkbenchCommandRejected) as ds_err:
        svc.discard(draft["draft_ref"], {"confirm": True}, stale_token, "light-token-stale-discard-01")
    assert (ds_err.value.code, ds_err.value.status) == ("stale_write", 409)


def test_revoked_only_report_leaves_open_pause_without_pause_constraint(trial_case):
    """撤销唯一报工后工序回到 unreported（即使仍有未结 open_pause），活草稿不输出有效 pause_constraint。"""
    case = trial_case
    batch_command(case, "B1", quantity=5)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "void-pause-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    rep = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0))
    assert progress.register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "临时让机", "declared_operator": "班长"},
        request_key="void-pause-reg-01",
    )["result"] == "committed"

    # 撤销唯一报工后，工序退回 unreported + open_pause
    report = rep["data"]["rows"][0]
    voided = case.command(
        "report_void",
        report["report_ref"],
        {"original_revision_ref": report["revision_ref"], "reason": "误报撤销", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="void-pause-draft-01")
    task = _task_of(draft, "B1")
    assert task["execution"]["execution_state"] == "unreported"
    assert task["edit_context"]["pause_constraint"] is None


def test_unadmitted_pause_releases_old_reservation_in_and_out_of_trial_scope(trial_case):
    """未准入暂停（开工未填完成量即登记暂停 -> paused_remaining_quantity_unknown，disposition_kind=None）：
    试调范围内外统一按 WIP_UNPROVEN 仅占已证实历史段（M2/O2）、释放旧计划预约（M1/O1），且普通保存回包与重开精确等值。"""
    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    # 预先在尚无正式计划时生成仅含 B2 的候选，确保 B1 完全处于该候选试调范围之外。
    settings_b2 = case.settings("B2", start_date="2026-09-10", end_date="2026-09-20")
    accepted_b2 = case.accept(key="unadmitted-pause-b2-run-0001", settings=settings_b2)
    run_b2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted_b2["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_b2["state"] == "complete", run_b2
    cand_b2 = run_b2["candidates"][0]["candidate_ref"]

    _, v1 = _run_and_adopt(
        case, "unadmitted-pause-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0)
    )
    v1_rows = {
        row["batch_id"]: (row["machine_id"], row["operator_id"], row["start_time"], row["end_time"])
        for row in case.conn.execute(
            "SELECT batch_id, machine_id, operator_id, start_time, end_time FROM Schedule WHERE version=?",
            (v1["version"],),
        ).fetchall()
    }
    assert v1_rows["B1"][:2] == ("M1", "O1"), v1_rows
    assert v1_rows["B2"][:2] == ("M2", "O2"), v1_rows

    # B1 现场改到 M2/O2 开工（开放报工无完成量），并于 10:00 登记暂停 -> 截断历史段为 M2/O2 08:00-10:00，
    # 因剩余数量未知未准入为 paused（仅报 paused_remaining_quantity_unknown）。
    b1_open = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        {
            "actual_start": "2026-09-10T08:00:00",
            "actual_machine_ref": case.ref("machine", "M2"),
            "actual_operator_ref": case.ref("operator", "O2"),
            "declared_operator": "班长",
        },
    )
    assert b1_open["result"] == "committed", b1_open
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0))
    assert progress.register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "现场未报数暂停", "declared_operator": "班长"},
        request_key="unadmitted-pause-reg-01",
    )["result"] == "committed"

    m2_ref = case.ref("machine", "M2")
    o2_ref = case.ref("operator", "O2")

    # 1) 正式根全批试调（B1、B2 均在范围内）：把 B2 移到 M1/O1 08:00-10:00，仅报 paused_remaining_quantity_unknown，
    #    不报任何 machine_overlap / operator_overlap；保存与重开后的 B1 occupancy 均只有 M2/O2 历史段（无 M1 旧预约段）。
    full_draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="unadmitted-pause-full-create-01")
    moved_full = changed(
        case,
        full_draft,
        task=_task_index(full_draft, "B2"),
        machine="M1",
        operator="O1",
        start="2026-09-10T08:00:00",
        key="unadmitted-pause-full-move-b2-01",
    )
    assert _issue_codes(moved_full) == {"paused_remaining_quantity_unknown"}, moved_full["validation"]
    expected_b1_occupancy = [
        {
            "start": "2026-09-10T08:00:00",
            "end": "2026-09-10T10:00:00",
            "machine_ref": m2_ref,
            "operator_ref": o2_ref,
        }
    ]
    assert _task_of(moved_full, "B1")["occupancy"] == expected_b1_occupancy

    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved_full["draft_ref"],
        {"name": "Unadmitted pause occupancy"},
        moved_full["write_context"]["write_token"],
        "unadmitted-pause-full-save-01",
    ))
    assert _issue_codes(saved) == {"paused_remaining_quantity_unknown"}, saved["validation"]
    assert _task_of(saved, "B1")["occupancy"] == expected_b1_occupancy

    # 2) 仅含 B2 的候选试调（B1 在试调范围外）：同样把 B2 移到 M1/O1 08:00-10:00，与范围内口径一致，为 valid（0 重叠）。
    cand_draft = create(case, {"base": {"candidate_ref": cand_b2}}, key="unadmitted-pause-cand-create-01")
    assert [task["batch_id"] for task in cand_draft["tasks"]] == ["B2"]
    moved_cand = changed(
        case,
        cand_draft,
        task=_task_index(cand_draft, "B2"),
        machine="M1",
        operator="O1",
        start="2026-09-10T08:00:00",
        key="unadmitted-pause-cand-move-b2-01",
    )
    assert moved_cand["validation"]["constraints_status"] == "valid", moved_cand["validation"]
    assert _issue_codes(moved_cand) == set()


def _public_gantt_node(conn, plan_ref: str, operation_ref: str):
    """通过生产公开计划甘特投影读取 ``plan_ref`` 中 ``operation_ref`` 的唯一节点。"""
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService

    reader = WorkbenchPlanQueryService(conn)
    with reader.read_snapshot() as context:
        loaded = reader.gantt_graph(context, PlanReadScope(plan_ref))
    nodes = [node for node in loaded.project()["gantt_graph"]["nodes"] if node["operation_ref"] == operation_ref]
    assert len(nodes) == 1, nodes
    return nodes[0]


def _schedule_row(conn, version: int, op_id: int):
    return tuple(conn.execute(
        "SELECT machine_id,start_time,end_time,retention_reason FROM Schedule WHERE version=? AND op_id=?", (version, op_id),
    ).fetchone())


def _only_task_change(draft):
    """草稿唯一一道工序的变更判定 ``(changed, change_kind)`` 与对比汇总 ``(changed_operations, moved_operations)``。"""
    task, = draft["tasks"]
    comparison = draft["comparison"]
    return (task["changed"], task["change_kind"]), (comparison["changed_operations"], comparison["moved_operations"])


def _both_adoption_previews(case, draft, *, name: str, key: str):
    """同一份草稿在两个采用入口各自的采用预检：一步保存并采用直接预检草稿，已保存方案采用先把草稿保存成方案再预检。"""
    one_step = save_and_adopt_service(case.conn, clock=lambda: NOW).preview_save_and_adopt(
        draft["draft_ref"], expected_revision=draft["revision"]
    )
    saved = save_scenario(case.conn, draft, name, key)
    return saved, (one_step, _trial_adopter(case.conn).preview(saved["scenario_ref"]))


def test_backfilled_earlier_point_report_moves_continuation_first_start_and_unblocks_both_adoptions(trial_case):
    """在制续占只改首开：B2 只有一道真零工时工序（排在 M2），v1 采用后现场 09:00 开工未完工、预计完工 14:00，12:00 重排
    采用成 v2：续占尾段 09:00–14:00、节点冻结首开 09:00，没有冻结历史段。批次再无自由待排工序，两个采用入口都按真实
    发布投影比对正式在用底盘：
    ① 补录前从 v2 建稿判未变、计 0，一步保存并采用与已保存方案采用都拦为 scenario_nothing_to_adopt；
    ② 现场补录一笔更早的 08:00 零时长、完成 0 件点报工：它开了工却不占历史段，只把首开 09:00 提前到 08:00。从 v2 重新
       建稿判实绩变化、计 1 道、换设备 0，两个入口都放行，采用写出的新正式版冻结首开 08:00、续占尾段与冻结历史段不变；
    ③ 按新正式版再建稿判未变、计 0，两个入口恢复拦截。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    point_ref = _op_ref(case.conn, point)

    _, v1 = _run_and_adopt(case, "first-start-v1", "B2", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))
    assert _schedule_row(case.conn, v1["version"], point) == ("M2", "2026-09-10T08:00:00", "2026-09-10T08:00:00", "none")
    opened = case.command(
        "create",
        case.task(v1["version"], point),
        {
            "actual_start": "2026-09-10T09:00:00",
            "actual_machine_ref": case.ref("machine", "M2"),
            "actual_operator_ref": case.ref("operator", "O2"),
            "declared_operator": "班长",
        },
    )
    assert opened["result"] == "committed", opened
    est = WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW).set_finish_estimate(
        point_ref,
        {"estimated_finish_at": "2026-09-10T14:00:00", "declared_operator": "班长"},
        request_key="first-start-eta-b2-0001",
    )
    assert est["result"] == "committed", est

    # v2：12:00 重排采用，续占尾段 09:00–14:00，节点冻结首开 09:00，开放段不冻结历史段
    _, v2 = _run_and_adopt(case, "first-start-v2", "B2", start_date="2026-09-10", evaluated_at=NOW)
    continuation = ("M2", "2026-09-10T09:00:00", "2026-09-10T14:00:00", "wip_continuation")
    assert _schedule_row(case.conn, v2["version"], point) == continuation
    v2_node = _public_gantt_node(case.conn, v2["plan_ref"], point_ref)
    assert v2_node["first_actual_start"] == "2026-09-10T09:00:00"
    assert "segments" not in v2_node, v2_node
    unchanged = ((False, "unchanged"), (0, 0))

    # 1. 补录前：从 v2 建稿判未变，两个采用入口都拦为 scenario_nothing_to_adopt
    same_draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="first-start-create-v2-01")
    assert _only_task_change(same_draft) == unchanged
    _, previews = _both_adoption_previews(case, same_draft, name="续占原样", key="first-start-save-v2-0001")
    for checked in previews:
        assert checked["validation"]["can_adopt"] is False, checked["validation"]
        assert [item["code"] for item in checked["validation"]["issues"]] == ["scenario_nothing_to_adopt"], checked["validation"]

    # 2. 现场补录一笔更早的 08:00 零时长、完成 0 件点报工
    report_internal(case, v2["version"], point, 0, start="2026-09-10T08:00:00", end="2026-09-10T08:00:00", hours=0,
                    machine="M2", operator="O2")

    # 3. 补录后：从 v2 重新建稿判实绩变化、计 1 道、换设备 0，两个采用入口都放行；经已保存方案采用写出新正式版
    first_start_draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="first-start-create-v2-02")
    assert _only_task_change(first_start_draft) == ((True, "execution_change"), (1, 0))
    saved, previews = _both_adoption_previews(case, first_start_draft, name="补录首开", key="first-start-save-v2-0002")
    for checked in previews:
        assert checked["validation"]["can_adopt"] is True, checked["validation"]
        assert "scenario_nothing_to_adopt" not in _issue_codes(checked), checked["validation"]
    adopted = _trial_adopter(case.conn).adopt(
        saved["scenario_ref"], previews[1]["write_context"]["write_token"], "first-start-adopt-v3-0001", TRIAL_INTENT
    )
    assert adopted["result"] == "committed", adopted
    v3 = adopted["data"]["official_plan"]
    assert v3["version"] == v2["version"] + 1
    assert _schedule_row(case.conn, v3["version"], point) == continuation
    v3_node = _public_gantt_node(case.conn, v3["plan_ref"], point_ref)
    assert v3_node["first_actual_start"] == "2026-09-10T08:00:00"
    assert "segments" not in v3_node, v3_node

    # 4. 按新正式版再建稿判未变，两个采用入口恢复拦截
    reopened = create(case, {"base": {"plan_ref": v3["plan_ref"]}}, key="first-start-create-v3-01")
    assert _only_task_change(reopened) == unchanged
    _, previews = _both_adoption_previews(case, reopened, name="新正式版原样", key="first-start-save-v3-0001")
    for checked in previews:
        assert checked["validation"]["can_adopt"] is False, checked["validation"]
        assert [item["code"] for item in checked["validation"]["issues"]] == ["scenario_nothing_to_adopt"], checked["validation"]
