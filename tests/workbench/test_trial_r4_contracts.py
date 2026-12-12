"""Batch 5 R4 试调回归：A1 旧稿续占 ETA 顺延约束后道、A2 混合完工+钉死/HoldWindow 采用、A13 试调慢路保留具体 WIP 明细；R13 A3 续占有效尾段。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
from core.services.workbench.trial.facts import trial_source_state
from core.shared.local_datetime import datetime_to_us
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
from tests.workbench.run_jobs_support import service as run_svc_factory
from tests.workbench.trial_adoption_support import (
    INTENT as TRIAL_INTENT,
)
from tests.workbench.trial_adoption_support import (
    clocked_trial_service,
    create_draft_with_clock,
    field_create,
    field_void,
    op_ref,
    reopen_scenario_with_clock,
    save_scenario_with_clock,
    set_shift,
    sync_clocks,
    task_of,
)
from tests.workbench.trial_adoption_support import service as trial_adopter
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.trial_support import written_draft
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def _run_candidate(case, settings, *, now: datetime, key: str) -> str:
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=now.date().isoformat(), evaluated_at=now)
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    rsvc = run_svc_factory(case.conn, clock=lambda: now)
    prev = rsvc.preview(admit_preflight_input_token(input_ref), now=now)
    accepted = rsvc.accept(input_ref, prev["write_context"]["write_token"], key)
    computed = WorkbenchRunWorker(case.conn, clock=lambda: now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert computed is not None and computed["candidates"], computed
    return computed["candidates"][0]["candidate_ref"]


def test_a1_trial_stale_continuation_eta_extension_blocks_successor_consistently(trial_case, monkeypatch):
    """A1 ②：旧试调稿续占前道现场 ETA 由 11:00 延至 13:00，后道改 12:00 时改稿/保存/重开/预览一致报旧锚过期 + precedence_violation。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.conn.execute("UPDATE Batches SET quantity=4 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T13:00:00"},
        ],
    )
    case.conn.commit()

    now = [datetime(2026, 9, 9, 9, 5)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    op1_ref = op_ref(case.conn, case.op_id)
    assert field_create(
        field_api, case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 10)
    assert field_create(
        field_api, case.task(1, case.op_id),
        {"actual_start": "2026-09-09T09:00:00", "actual_machine_ref": case.ref("machine", "M1"),
         "actual_operator_ref": case.ref("operator", "O1")},
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 15)
    progress = WorkbenchExecutionProgressService(case.conn, clock=clock)
    assert progress.set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "班长"},
        request_key="b5r4-a1-trial-eta-1100",
    )["result"] == "committed"

    # 建旧稿：Op1 续占锚固定在 09:00-11:00（09:20 签改稿票，09:32 到期前使用）。
    now[0] = datetime(2026, 9, 9, 9, 20)
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock, key="b5r4-a1-trial-create-1")
    assert task_of(draft, "B1", 1)["execution_anchor"]["basis"] == "wip_continuation"
    assert task_of(draft, "B1", 1)["end"] == "2026-09-09T11:00:00"

    # 现场把 Op1 的 ETA 顺延至 13:00，再在旧稿中将 Op2 改到 12:00。
    now[0] = datetime(2026, 9, 9, 9, 30)
    assert progress.set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T13:00:00", "declared_operator": "班长"},
        request_key="b5r4-a1-trial-eta-1300",
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 9, 9, 32)
    svc = clocked_trial_service(case.conn, clock=clock)
    moved = written_draft(svc, svc.change(
        draft["draft_ref"],
        {"task_ref": task_of(draft, "B1", 2)["task_ref"], "machine_ref": case.ref("machine", "M2"),
         "operator_ref": case.ref("operator", "O2"), "start": "2026-09-09T12:00:00", "cascade_downstream": False},
        draft["write_context"]["write_token"],
        "b5r4-a1-trial-change-1",
    ))
    saved = save_scenario_with_clock(case.conn, moved, clock=clock, name="Stale ETA", key="b5r4-a1-trial-save-001")
    reopened = reopen_scenario_with_clock(case.conn, saved["scenario_ref"], clock=clock)
    preview = trial_adopter(case.conn, clock=clock).preview(saved["scenario_ref"])

    for view in (moved, saved, reopened):
        t1, t2 = task_of(view, "B1", 1), task_of(view, "B1", 2)
        assert t1["end"] == "2026-09-09T11:00:00"  # 草稿自身预约展示保持原稿内容
        codes = {item["code"] for item in view["validation"]["issues"]}
        assert "scenario_execution_anchor_outdated" in codes
        assert [(item["task_ref"], item["related_task_ref"]) for item in view["validation"]["issues"]
                if item["code"] == "precedence_violation"] == [(t2["task_ref"], t1["task_ref"])]

    assert preview["validation"]["can_adopt"] is False
    assert preview["write_context"]["write_token"] is None
    prev_codes = {item["code"] for item in preview["validation"]["issues"]}
    assert "scenario_execution_anchor_outdated" in prev_codes
    assert "precedence_violation" in prev_codes


@pytest.mark.parametrize("retention_mode", ["pinned", "hold_window"])
def test_a2_mixed_completed_and_retained_adopts_reopened_zero_change_and_all_completed_blocks(trial_case, monkeypatch, retention_mode):
    """A2：同批一道实际完工 07:30-07:45 + 另一道钉死/HoldWindow 可试调预览与持票采用；
    基于新正式版重建同稿报 scenario_nothing_to_adopt；纯全完工仍报 no_eligible_operations。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=1.0 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T10:00:00"},
        ],
    )
    if retention_mode == "hold_window":
        case.config(freeze_window_enabled="yes", freeze_window_days=2)
    case.conn.commit()

    now = [datetime(2026, 9, 9, 7, 50)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    assert field_create(
        field_api, case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T07:30:00", actual_end="2026-09-09T07:45:00", effective_processing_hours=0.25),
    )["result"] == "committed"
    if retention_mode == "pinned":
        assert WorkbenchBatchPinService(case.conn).set_pin(
            case.ref("batch", "B1"), {"pinned": True}, request_key="b5r4-a2-pin-b1-0001"
        )["result"] == "committed"

    # 1. 混合（实完 07:30-07:45 + 钉死/HoldWindow）：预览与持票采用通过。
    now[0] = datetime(2026, 9, 9, 8, 0)
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock, key=f"b5r4-a2-create-{retention_mode}")
    saved = save_scenario_with_clock(case.conn, draft, clock=clock, name="Mixed retained", key=f"b5r4-a2-save-{retention_mode}")
    adopter = trial_adopter(case.conn, clock=clock)
    prev = adopter.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is True, prev
    adopted = adopter.adopt(saved["scenario_ref"], prev["write_context"]["write_token"], f"b5r4-a2-adopt-{retention_mode}", TRIAL_INTENT)
    assert adopted["result"] == "committed", adopted
    v2 = adopted["data"]["official_plan"]
    assert v2["version"] == 2

    # 2. 基于刚发布的 V2 重建同稿 -> 报 scenario_nothing_to_adopt。
    now[0] = datetime(2026, 9, 9, 8, 5)
    v2_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": v2["plan_ref"]}}, clock=clock, key=f"b5r4-a2-v2-cr-{retention_mode}")
    v2_saved = save_scenario_with_clock(case.conn, v2_draft, clock=clock, name="Same V2", key=f"b5r4-a2-v2-sv-{retention_mode}")
    v2_prev = adopter.preview(v2_saved["scenario_ref"])
    assert v2_prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in v2_prev["validation"]["issues"]] == ["scenario_nothing_to_adopt"]

    # 3. Op2 也全部完工 -> 纯全完工仍报 no_eligible_operations。
    now[0] = datetime(2026, 9, 9, 10, 5)
    assert field_create(
        field_api, case.task(2, op2),
        case.values(1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=1.0,
                    actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 10)
    done_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": v2["plan_ref"]}}, clock=clock, key=f"b5r4-a2-done-cr-{retention_mode}")
    done_saved = save_scenario_with_clock(case.conn, done_draft, clock=clock, name="All done", key=f"b5r4-a2-done-sv-{retention_mode}")
    done_prev = adopter.preview(done_saved["scenario_ref"])
    assert done_prev["validation"]["can_adopt"] is False
    assert any(row["code"] == "no_eligible_operations" for row in done_prev["validation"]["issues"])


@pytest.mark.parametrize(("has_row", "mode"), [(True, "eta"), (True, "pause"), (False, "eta"), (False, "pause")])
def test_a13_trial_slow_path_preserves_snapshot_stale_and_specific_wip_details(trial_case, monkeypatch, has_row, mode):
    """A13（试调慢路四格矩阵）：B2 有试调行 / 建稿时已结案无试调行后撤报恢复在制 × ETA 过期 / 暂停缺剩余量；
    09:06 签票、09:15 有效期内确认（余 6 分钟），预览与持票确认均得 409 snapshot_stale、具体 WIP 码与 B2 工序标识，正式版保持 V1。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.batch("B2", quantity=2, due_date="2026-09-12")
    b2_op = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    b2_op_code = case.conn.execute("SELECT op_code FROM BatchOperations WHERE id=?", (b2_op,)).fetchone()[0]
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": b2_op, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        ],
    )
    case.conn.commit()
    b2_op_ref, b2_task_v1 = op_ref(case.conn, b2_op), case.task(1, b2_op)
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")

    now = [datetime(2026, 9, 9, 9, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    b2_done_report_ref = None
    if has_row:
        base_intent = {"base": {"plan_ref": case.plan_ref(1)}}
    else:
        now[0] = datetime(2026, 9, 9, 9, 2)
        done_res = field_create(
            field_api, b2_task_v1,
            case.values(2, actual_start="2026-09-08T08:00:00", actual_end="2026-09-08T08:30:00",
                        effective_processing_hours=0.5, actual_machine_ref=m2_ref, actual_operator_ref=o2_ref),
        )
        assert done_res["result"] == "committed"
        b2_done_report_ref = done_res["data"]["rows"][0]["report_ref"]
        now[0] = datetime(2026, 9, 9, 9, 4)
        cand_ref = _run_candidate(
            case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"),
            now=now[0], key=f"b5r5-a13-run-{mode}",
        )
        base_intent = {"base": {"candidate_ref": cand_ref}}

    # 1. 09:06 建稿、改 B1、保存并签发合法采用写票（有效期至 09:21）。
    now[0] = datetime(2026, 9, 9, 9, 6)
    tag = f"{'row' if has_row else 'norow'}-{mode}"
    draft = create_draft_with_clock(case.conn, base_intent, clock=clock, key=f"b5r5-a13-cr-{tag}")
    b2_rows = [t for t in draft["tasks"] if t["batch_id"] == "B2"]
    assert bool(b2_rows) is has_row, b2_rows
    b1_task = task_of(draft, "B1", 1)
    moved = written_draft(clocked_trial_service(case.conn, clock=clock), clocked_trial_service(case.conn, clock=clock).change(
        draft["draft_ref"],
        {"task_ref": b1_task["task_ref"], "machine_ref": case.ref("machine", "M3"),
         "operator_ref": case.ref("operator", "O3"), "start": "2026-09-09T10:00:00", "cascade_downstream": False},
        draft["write_context"]["write_token"],
        f"b5r5-a13-ch-{tag}",
    ))
    saved = save_scenario_with_clock(case.conn, moved, clock=clock, name=f"A13 {tag}", key=f"b5r5-a13-sv-{tag}")
    b2_saved_task_ref = task_of(saved, "B2", 1)["task_ref"] if has_row else None
    clean_prev = trial_adopter(case.conn, clock=clock).preview(saved["scenario_ref"])
    assert clean_prev["validation"]["can_adopt"] is True, clean_prev
    valid_token = clean_prev["write_context"]["write_token"]

    # 2. 顺时钟推进：无行格先撤销误报结案恢复在制，再统一补开放报工 + ETA 09:12 或登记暂停。
    if b2_done_report_ref is not None:
        now[0] = datetime(2026, 9, 9, 9, 7)
        assert field_void(field_api, b2_task_v1, b2_done_report_ref, "误报结案撤销")["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 8)
    assert field_create(
        field_api, b2_task_v1,
        {"actual_start": "2026-09-09T09:00:00", "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref},
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 9)
    progress = WorkbenchExecutionProgressService(case.conn, clock=clock)
    if mode == "eta":
        assert progress.set_finish_estimate(
            b2_op_ref, {"estimated_finish_at": "2026-09-09T09:12:00", "declared_operator": "班长"},
            request_key=f"b5r5-a13-eta-{tag}",
        )["result"] == "committed"
        detail_code = "wip_eta_expired"
    else:
        assert progress.register_pause(
            b2_op_ref, {"reason": "核对数量", "declared_operator": "班长"},
            request_key=f"b5r5-a13-pau-{tag}",
        )["result"] == "committed"
        detail_code = "paused_remaining_quantity_unknown"

    # 3. 09:15 有效期内（距 09:21 过期尚余 6 分钟）：预览与持原票确认各读钟 1 次，均报 snapshot_stale + B2 具体 WIP 码。
    now[0] = datetime(2026, 9, 9, 9, 15)
    reads = []

    def counted_clock():
        reads.append(now[0])
        return now[0]

    def matches_b2(item: dict) -> bool:
        if item["code"] != detail_code or item.get("batch_id") != "B2":
            return False
        return (
            item.get("task_ref") == b2_saved_task_ref
            if has_row
            else item.get("task_ref") is None and b2_op_code in item["message"]
        )

    adopter = trial_adopter(case.conn, clock=counted_clock)
    blocked_prev = adopter.preview(saved["scenario_ref"])
    assert len(reads) == 1
    assert blocked_prev["validation"]["can_adopt"] is False and blocked_prev["write_context"]["write_token"] is None
    assert blocked_prev["validation"]["issues"][0]["code"] == "snapshot_stale"
    assert any(matches_b2(item) for item in blocked_prev["validation"]["issues"]), blocked_prev["validation"]["issues"]

    reads.clear()
    with pytest.raises(WorkbenchCommandRejected) as adopt_exc:
        adopter.adopt(saved["scenario_ref"], valid_token, f"b5r5-a13-ad-{tag}", TRIAL_INTENT)
    assert len(reads) == 1
    assert (adopt_exc.value.code, adopt_exc.value.status) == ("snapshot_stale", 409)
    assert any(matches_b2(item) for item in adopt_exc.value.conflicts), adopt_exc.value.conflicts
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("mode", "detail_code", "action_hint"),
    [
        ("eta", "wip_eta_expired", "请到现场填预计完工或登记暂停"),
        ("pause", "paused_remaining_quantity_unknown", "请先补齐报工数量"),
    ],
)
def test_a13_same_batch_partial_no_row_wip_preview_reports_once_with_op_code_and_action(
    trial_case, monkeypatch, mode, detail_code, action_hint
):
    """A13 同批部分无行：V1 仅排 B1-1（B1-2 待料无行）→ 到料后 V2 排两道 → V1 来源在 V2 底盘建稿；
    报完 B1-1、报开工 B1-2 并制造 ETA 过期 / 暂停缺剩余量，采用预览精确报一次 B1-2、具体 WIP 码及现场处理动作。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT1','钢材','件')")
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    op2_code = case.conn.execute("SELECT op_code FROM BatchOperations WHERE id=?", (op2,)).fetchone()[0]
    case.conn.commit()
    b1_ref, op2_ref = case.ref("batch", "B1"), op_ref(case.conn, op2)

    def set_op2_material(available: int, *, row_key=None):
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(BatchFacts(case.conn, material_day="2026-09-09"), command=True,
                                   mode="single_instance", target_ref=b1_ref)
            WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
                "removed_keys": [],
                "rows": [{"row_key": row_key, "material_ref": case.ref("material", "MAT1"), "required_quantity": 2,
                          "available_quantity": available, "operation_ref": op2_ref, "arrivals": []}],
            }))

    def run_and_adopt(now_dt: datetime, tag: str):
        cand_ref = _run_candidate(
            case,
            case.settings("B1", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage"),
            now=now_dt,
            key=f"b5r6-a13-part-run-{tag}-{mode}",
        )
        cadopter = WorkbenchRunCandidateAdoptionService(
            case.conn, integration_enabled=True, context_factory=issue_write_context,
            context_admitter=admit_write_context, clock=lambda: now_dt,
        )
        aprev = cadopter.preview(cand_ref)
        assert aprev["validation"]["can_adopt"] is True, aprev
        res = cadopter.adopt(cand_ref, aprev["write_context"]["write_token"], f"b5r6-a13-part-ad-{tag}-{mode}", CAND_INTENT)
        assert res["result"] == "committed", res
        return res["data"]["official_plan"]

    now = [datetime(2026, 9, 9, 7, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    set_op2_material(0)
    v1 = run_and_adopt(now[0], "v1")
    assert [r[0] for r in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v1["version"],))] == [case.op_id]

    mat_row_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B1'").fetchone()[0]
    set_op2_material(2, row_key=material_row_key(b1_ref, mat_row_id))
    now[0] = datetime(2026, 9, 9, 7, 5)
    v2 = run_and_adopt(now[0], "v2")
    assert {r[0] for r in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v2["version"],))} == {case.op_id, op2}

    now[0] = datetime(2026, 9, 9, 9, 0)
    draft = create_draft_with_clock(
        case.conn, {"base": {"plan_ref": v1["plan_ref"]}}, clock=clock, key=f"b5r6-a13-part-cr-{mode}",
    )
    assert [(t["batch_id"], t["sequence"]) for t in draft["tasks"]] == [("B1", 1)]
    saved = save_scenario_with_clock(
        case.conn, draft, clock=clock, name=f"A13 partial {mode}", key=f"b5r6-a13-part-sv-{mode}",
    )

    now[0] = datetime(2026, 9, 9, 9, 5)
    assert field_create(
        field_api, case.task(v2["version"], case.op_id),
        case.values(2, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M1"),
                    actual_operator_ref=case.ref("operator", "O1")),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 8)
    assert field_create(
        field_api, case.task(v2["version"], op2),
        {"actual_start": "2026-09-09T09:00:00", "actual_machine_ref": case.ref("machine", "M2"),
         "actual_operator_ref": case.ref("operator", "O2")},
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 9)
    progress = WorkbenchExecutionProgressService(case.conn, clock=clock)
    if mode == "eta":
        assert progress.set_finish_estimate(
            op2_ref, {"estimated_finish_at": "2026-09-09T09:12:00", "declared_operator": "班长"},
            request_key=f"b5r6-a13-part-eta-{mode}",
        )["result"] == "committed"
    else:
        assert progress.register_pause(
            op2_ref, {"reason": "核对剩余量", "declared_operator": "班长"},
            request_key=f"b5r6-a13-part-pau-{mode}",
        )["result"] == "committed"

    now[0] = datetime(2026, 9, 9, 9, 15)
    prev = trial_adopter(case.conn, clock=clock).preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is False and prev["write_context"]["write_token"] is None
    issues = prev["validation"]["issues"]
    assert issues[0]["code"] == "snapshot_stale"
    op2_issues = [
        item for item in issues
        if item["code"] in {detail_code, "execution_anchor_unproven"} or op2_code in item["message"]
    ]
    assert len(op2_issues) == 1, issues
    assert op2_issues[0]["code"] == detail_code
    assert op2_issues[0]["batch_id"] == "B1" and op2_issues[0].get("task_ref") is None
    assert op2_code in op2_issues[0]["message"] and action_hint in op2_issues[0]["message"]


@pytest.mark.parametrize(("source", "started"), [(s, t) for s in ("plan", "candidate") for t in ("before_draft", "after_draft")])
def test_a3_trial_wip_tail_overlap_and_downtime_survive_save_reopen_and_adoption(trial_case, monkeypatch, source, started):
    """R13 A3：B1 在 M1/O1 08:00 起在制，B2 拖到同设备同人员 14:30–15:30；ETA 14:00 改 17:00 并登记 M1 16:00–16:30 停机后，草稿、
    保存后按回执重开的方案都按有效尾段报人机重叠与停机（任务仍是所选安排终点），两类采用预检拒绝、旧票提交 409。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.batch("B2", quantity=4)
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2")
    publish_official_plan(case.conn, 1, [dict(op_id=op, machine_id=f"M{n}", operator_id=f"O{n}", start_time="2026-09-09T08:00:00",
                                              end_time=f"2026-09-09T{end}:00:00") for op, n, end in ((case.op_id, 1, 11), (b2_op, 2, "09"))])
    case.conn.commit()
    clock, field_api = sync_clocks(case, monkeypatch, now := [datetime(2026, 9, 9, 8, 5)])
    m1, o1, progress = case.ref("machine", "M1"), case.ref("operator", "O1"), WorkbenchExecutionProgressService(case.conn, clock=clock)
    def report(*, start: bool, eta: int):  # 公开报工开工（success 已核 200/ok），再登记预计完工。
        if start:
            field_create(field_api, case.task(1, case.op_id), {"actual_start": "2026-09-09T08:00:00", "actual_machine_ref": m1, "actual_operator_ref": o1})
        assert progress.set_finish_estimate(op_ref(case.conn, case.op_id), {"estimated_finish_at": f"2026-09-09T{eta}:00:00",
            "declared_operator": "班长"}, request_key=f"b6r13-a3-trial-eta-{eta}")["result"] == "committed"
    if started == "before_draft":
        report(start=True, eta=14)
    base = {"plan_ref": case.plan_ref(1)} if source == "plan" else {"candidate_ref": _run_candidate(
        case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"), now=now[0], key="b6r13-a3-trial-run")}
    draft = create_draft_with_clock(case.conn, {"base": base}, clock=clock, key="b6r13-a3-trial-create")
    svc, adopter = clocked_trial_service(case.conn, clock=clock), trial_adopter(case.conn, clock=clock)
    moved = written_draft(svc, svc.change(draft["draft_ref"], {"task_ref": task_of(draft, "B2", 1)["task_ref"], "machine_ref": m1, "operator_ref": o1,
        "start": "2026-09-09T14:30:00", "cascade_downstream": False}, draft["write_context"]["write_token"], "b6r13-a3-trial-change"))
    old = save_scenario_with_clock(case.conn, moved, clock=clock, name="Before ETA", key="b6r13-a3-trial-save-0")
    one_step = WorkbenchTrialSaveAndAdoptService(case.conn, integration_enabled=True, context_factory=issue_write_context,
                                                 context_admitter=admit_write_context, clock=clock)
    previews = lambda: (adopter.preview(old["scenario_ref"]), one_step.preview_save_and_adopt(moved["draft_ref"], expected_revision=moved["revision"]))
    tickets = [checked["write_context"]["write_token"] for checked in previews()]
    assert all(tickets), previews()
    now[0] = datetime(2026, 9, 9, 8, 20)
    report(start=started == "after_draft", eta=17)
    case.conn.execute("INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) VALUES ('M1',"
                      "'2026-09-09 16:00:00','2026-09-09 16:30:00',?,?,'maintenance','active')", [datetime_to_us(datetime(2026, 9, 9, 16, m)) for m in (0, 30)])
    case.conn.commit()
    with candidate_read_snapshot(case.conn):
        current = svc.get(moved["draft_ref"], header=svc.require_draft_header(moved["draft_ref"]), source_state=trial_source_state(case.conn))
    saved = save_scenario_with_clock(case.conn, current, clock=clock, name="After ETA", key="b6r13-a3-trial-save-1")
    for view in (current, saved):
        t1, t2 = task_of(view, "B1", 1)["task_ref"], task_of(view, "B2", 1)["task_ref"]
        assert task_of(view, "B1", 1)["end"] == task_of(draft, "B1", 1)["end"]  # 任务仍显示所选安排的旧终点
        found = {(item["code"], item.get("task_ref"), item.get("related_task_ref")) for item in view["validation"]["issues"]}
        assert {("machine_downtime", t1, None), ("scenario_execution_anchor_outdated", t1, None)} <= found and ("machine_downtime", t2, None) not in found, found
        assert {code for code, *pair in found if set(pair) == {t1, t2}} >= {"machine_overlap", "operator_overlap"}, found
        assert next(row["segments"] for row in view["capacity"]["resources"] if row["resource_ref"] == m1) == [
            {"start": f"2026-09-09T{a}:00", "end": f"2026-09-09T{b}:00", "concurrent_operations": n}
            for a, b, n in (("08:00", "14:30", 1), ("14:30", "15:30", 2), ("15:30", "17:00", 1))]
    for checked in (preview["validation"] for preview in previews()):
        assert checked["can_adopt"] is False and {"machine_overlap", "operator_overlap", "machine_downtime"} <= {i["code"] for i in checked["issues"]}, checked
    for submit, args in ((adopter.adopt, (old["scenario_ref"], tickets[0], "b6r13-a3-trial-adopt-0", TRIAL_INTENT)), (one_step.save_and_adopt,
                         (moved["draft_ref"], tickets[1], "b6r13-a3-trial-adopt-1", {"name": "One step", "declared_operator": "班长"}))):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            submit(*args)
        assert rejected.value.status == 409, rejected.value
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == 1
