"""Batch 5 R3 Wave 2: trial topology bounds, zero-change business projection, clock, WIP codes,
draft command results and live report checks."""

import json
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
from tests.workbench.run_candidate_adoption_support import preview as cand_preview
from tests.workbench.run_candidate_adoption_support import service as cand_adopter
from tests.workbench.run_jobs_support import service as run_svc_factory
from tests.workbench.trial_adoption_support import (
    INTENT as TRIAL_INTENT,
)
from tests.workbench.trial_adoption_support import (
    clocked_trial_service,
    create_draft_with_clock,
    field_create,
    op_ref,
    reopen_scenario_with_clock,
    save_scenario_with_clock,
    set_shift,
    sync_clocks,
    task_of,
)
from tests.workbench.trial_adoption_support import service as trial_adopter
from tests.workbench.trial_support import (
    BASE,
    NOW,
    api,
    batch_command,
    change,
    create,
    read_draft,
    report_internal,
    run_and_adopt,
    save_scenario,
    written_draft,
)
from tests.workbench.trial_support import service as trial_service_default
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.runtime_host import install_wall_clock


def test_trial_successor_first_actual_start_blocks_predecessor_across_lifecycle_and_adopt(trial_case, monkeypatch):
    """#1：后道已有 08:30 首次实际开工、10:00–14:00 续占尾段时，将前道拖到 09:00–10:00 在改稿/保存/重开/预览均报
    同一条 precedence_violation，允许保存带冲突方案但采用预览阻断不签票；持原合法票确认前现场补报同样在锁内拒写。"""
    case = trial_case
    set_shift(case.conn, "07:00", "18:00")
    case.conn.execute("UPDATE Batches SET quantity=4 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=900000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T07:30:00", "end_time": "2026-09-09T08:30:00"},
            {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:30:00", "end_time": "2026-09-09T12:30:00"},
        ],
    )
    case.conn.commit()

    # 1. 业务时钟与写票时钟同步推进（10:00 签票 -> 10:05/10:08 真实签票报工 -> 10:10 设 ETA -> 10:12 有效期内确认）：
    now = [datetime(2026, 9, 9, 10, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    clean_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock, key="r3-topo-clean-create-01")
    svc = clocked_trial_service(case.conn, clock=clock)
    clean_draft = written_draft(svc, svc.change(
        clean_draft["draft_ref"],
        {"task_ref": task_of(clean_draft, "B1", 2)["task_ref"], "machine_ref": case.ref("machine", "M2"),
         "operator_ref": case.ref("operator", "O2"), "start": "2026-09-09T10:00:00", "cascade_downstream": False},
        clean_draft["write_context"]["write_token"],
        "r3-topo-clean-change-02",
    ))
    clean_draft = written_draft(svc, svc.change(
        clean_draft["draft_ref"],
        {"task_ref": task_of(clean_draft, "B1", 1)["task_ref"], "machine_ref": case.ref("machine", "M1"),
         "operator_ref": case.ref("operator", "O1"), "start": "2026-09-09T09:00:00", "cascade_downstream": False},
        clean_draft["write_context"]["write_token"],
        "r3-topo-clean-change-01",
    ))
    assert clean_draft["validation"]["issues"] == [], clean_draft["validation"]
    clean_saved = save_scenario_with_clock(case.conn, clean_draft, clock=clock, name="Before actual", key="r3-topo-clean-save-01")
    adopter = trial_adopter(case.conn, clock=clock)
    clean_prev = adopter.preview(clean_saved["scenario_ref"])
    assert clean_prev["validation"]["can_adopt"] is True, clean_prev
    valid_token = clean_prev["write_context"]["write_token"]

    # 2. 经详情真实签票的 FieldAPI.create 补报 Op2 08:30–09:00（1/4）+ 开放报工 10:00 + ETA 14:00。
    op2_ref = op_ref(case.conn, op2)
    now[0] = datetime(2026, 9, 9, 10, 5)
    assert field_create(
        field_api,
        case.task(1, op2),
        case.values(1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00",
                    effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M2"),
                    actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 8)
    assert field_create(
        field_api,
        case.task(1, op2),
        {"actual_start": "2026-09-09T10:00:00", "actual_machine_ref": case.ref("machine", "M2"),
         "actual_operator_ref": case.ref("operator", "O2")},
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 10)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        op2_ref,
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "调度员"},
        request_key="r3-topo-eta-set-0001",
    )["result"] == "committed"

    # 3. 10:12 仍在 10:00 写票有效期内：锁内复核精确报 409 snapshot_stale + precedence_violation + 前后任务引用。
    now[0] = datetime(2026, 9, 9, 10, 12)
    with pytest.raises(WorkbenchCommandRejected) as adopt_exc:
        adopter.adopt(clean_saved["scenario_ref"], valid_token, "r3-topo-stale-adopt-01", TRIAL_INTENT)
    assert (adopt_exc.value.code, adopt_exc.value.status) == ("snapshot_stale", 409)
    assert [
        (item["task_ref"], item["related_task_ref"])
        for item in adopt_exc.value.conflicts
        if item["code"] == "precedence_violation"
    ] == [(task_of(clean_saved, "B1", 2)["task_ref"], task_of(clean_saved, "B1", 1)["task_ref"])]
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == 1

    # 4. 从当前现场新建试调草稿（Op2 固定为 10:00–14:00 续占），把 Op1 挪到 09:00–10:00（早于尾段但晚于 08:30 首实开）。
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock, key="r3-topo-wip-create-01")
    assert task_of(draft, "B1", 2)["execution_anchor"]["basis"] == "wip_continuation"
    moved = written_draft(svc, svc.change(
        draft["draft_ref"],
        {"task_ref": task_of(draft, "B1", 1)["task_ref"], "machine_ref": case.ref("machine", "M1"),
         "operator_ref": case.ref("operator", "O1"), "start": "2026-09-09T09:00:00", "cascade_downstream": False},
        draft["write_context"]["write_token"],
        "r3-topo-wip-change-01",
    ))
    saved = save_scenario_with_clock(case.conn, moved, clock=clock, name="Conflict kept", key="r3-topo-wip-save-01")
    reopened = reopen_scenario_with_clock(case.conn, saved["scenario_ref"], clock=clock)
    for view in (moved, saved, reopened):
        t1, t2 = task_of(view, "B1", 1), task_of(view, "B1", 2)
        pairs = [
            (item["task_ref"], item["related_task_ref"])
            for item in view["validation"]["issues"]
            if item["code"] == "precedence_violation"
        ]
        assert pairs == [(t2["task_ref"], t1["task_ref"])], view["validation"]

    blocked = adopter.preview(saved["scenario_ref"])
    assert blocked["validation"]["can_adopt"] is False
    assert blocked["write_context"]["write_token"] is None
    assert [(item["task_ref"], item["related_task_ref"]) for item in blocked["validation"]["issues"]
            if item["code"] == "precedence_violation"] == [
        (task_of(saved, "B1", 2)["task_ref"], task_of(saved, "B1", 1)["task_ref"])
    ]


def test_trial_continuation_same_tail_adopts_and_reopened_or_pinned_blocks_zero_change(trial_case, monkeypatch):
    """#2：正式版原排 08:00–16:00，补报 07:00–08:00 + 设 ETA 16:00 尾段未变但新增冻结历史与续占工时，允许预览与采用；
    普通钉死原样保留、以及从刚采用的新正式版重新建稿均拦截为 scenario_nothing_to_adopt。"""
    case = trial_case
    set_shift(case.conn, "08:00", "16:00")
    case.conn.execute("UPDATE Batches SET quantity=8 WHERE batch_id='B1'")
    case.conn.commit()
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    now = [datetime(2026, 9, 9, 7, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now[0])
    input_ref = issue_preflight_input_token(prepared)[0]
    rsvc = run_svc_factory(case.conn, clock=clock)
    run_prev = rsvc.preview(admit_preflight_input_token(input_ref), now=now[0])
    accepted = rsvc.accept(input_ref, run_prev["write_context"]["write_token"], "r3-z2-run-accept-01")
    computed = WorkbenchRunWorker(case.conn, clock=clock, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert computed is not None
    cand_ref = computed["candidates"][0]["candidate_ref"]
    v1 = cand_adopter(case.conn).adopt(cand_ref, cand_preview(case, cand_ref), "r3-z2-v1-adopt-0001", CAND_INTENT)["data"]["official_plan"]
    assert v1["version"] == 1

    # 1. 对照 A：普通未报工 V1 公开钉死后建稿原样保存 -> 必须拦 scenario_nothing_to_adopt（不因临时 retained 标签误判有变化）。
    now[0] = datetime(2026, 9, 9, 8, 30)
    pin_svc = WorkbenchBatchPinService(case.conn)
    b1_ref = case.ref("batch", "B1")
    pin_svc.set_pin(b1_ref, {"pinned": True}, request_key="r3-z2-pin-enable-01")
    pin_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": v1["plan_ref"]}}, clock=clock, key="r3-z2-pin-create-01")
    pin_saved = save_scenario_with_clock(case.conn, pin_draft, clock=clock, name="Pinned same", key="r3-z2-pin-save-0001")
    pin_prev = trial_adopter(case.conn, clock=clock).preview(pin_saved["scenario_ref"])
    assert pin_prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in pin_prev["validation"]["issues"]] == ["scenario_nothing_to_adopt"]
    assert "正式安排" in pin_prev["validation"]["issues"][0]["message"]
    assert "现场执行依据" in pin_prev["validation"]["issues"][0]["message"]
    pin_svc.set_pin(b1_ref, {"pinned": False}, request_key="r3-z2-pin-disable-01")

    # 2. 正例：补报 07:00–08:00（1/8）+ 设 ETA 16:00（尾段仍是 08:00–16:00，但冻结历史与续占工时已变）-> 允许采用。
    op1_ref = op_ref(case.conn, case.op_id)
    assert field_create(
        field_api,
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T07:00:00", actual_end="2026-09-09T08:00:00",
                    effective_processing_hours=1.0),
    )["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T16:00:00", "declared_operator": "调度员"},
        request_key="r3-z2-eta-set-0001",
    )["result"] == "committed"

    wip_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": v1["plan_ref"]}}, clock=clock, key="r3-z2-wip-create-01")
    wip_saved = save_scenario_with_clock(case.conn, wip_draft, clock=clock, name="Same tail with history", key="r3-z2-wip-save-0001")
    adopter = trial_adopter(case.conn, clock=clock)
    wip_prev = adopter.preview(wip_saved["scenario_ref"])
    assert wip_prev["validation"]["can_adopt"] is True, wip_prev
    adopted = adopter.adopt(wip_saved["scenario_ref"], wip_prev["write_context"]["write_token"], "r3-z2-v2-adopt-0001", TRIAL_INTENT)
    assert adopted["result"] == "committed", adopted
    v2 = adopted["data"]["official_plan"]
    assert v2["version"] == 2
    assert case.conn.execute("SELECT retention_reason FROM Schedule WHERE version=2").fetchone()[0] == "wip_continuation"
    effort_doc = json.loads(
        case.conn.execute("SELECT operation_effort_json FROM ScheduleHistory WHERE version=2").fetchone()[0]
    )
    assert (effort_doc["items"][0]["requirement_role"], effort_doc["items"][0]["setup_state"],
            effort_doc["items"][0]["required_standard_us"]) == ("retained", "retained_in_execution", None)

    # 3. 对照 B：从刚采用的新正式版 V2 重新建稿并原样保存 -> 业务投影完全一致，拦截为 scenario_nothing_to_adopt。
    v2_draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": v2["plan_ref"]}}, clock=clock, key="r3-z2-v2-create-001")
    v2_saved = save_scenario_with_clock(case.conn, v2_draft, clock=clock, name="Reopened V2 same", key="r3-z2-v2-save-00001")
    v2_prev = adopter.preview(v2_saved["scenario_ref"])
    assert v2_prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in v2_prev["validation"]["issues"]] == ["scenario_nothing_to_adopt"]


def test_trial_adoption_reads_clock_once_and_preserves_specific_wip_codes(trial_case, monkeypatch):
    """采用宿主统一读钟（preview 1 次、adopt 锁内 1 次且与落库同值），并精准保留 wip_eta_expired 与 paused_remaining_quantity_unknown。"""
    case = trial_case
    publish_official_plan(
        case.conn,
        1,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}],
    )
    case.conn.commit()
    op1_ref = op_ref(case.conn, case.op_id)
    now = [datetime(2026, 9, 9, 9, 0)]
    clock, field_api = sync_clocks(case, monkeypatch, now)

    # 1. 试调采用：preview 读钟 1 次，adopt 锁内只读钟 1 次并用于校验与 adopted_at。
    ticks = [datetime(2026, 9, 9, 10, 0, 11), datetime(2026, 9, 9, 10, 0, 22)]
    reads = []

    def counted_clock():
        value = ticks[min(len(reads), len(ticks) - 1)]
        now[0] = value
        reads.append(value)
        return value

    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock, key="r3-clk-create-0001")
    moved = written_draft(clocked_trial_service(case.conn, clock=clock), clocked_trial_service(case.conn, clock=clock).change(
        draft["draft_ref"],
        {"task_ref": draft["tasks"][0]["task_ref"], "machine_ref": case.ref("machine", "M2"),
         "operator_ref": case.ref("operator", "O2"), "start": "2026-09-09T10:00:00", "cascade_downstream": False},
        draft["write_context"]["write_token"],
        "r3-clk-change-0001",
    ))
    saved = save_scenario_with_clock(case.conn, moved, clock=clock, name="Clock once", key="r3-clk-save-00001")
    adopter = trial_adopter(case.conn, clock=counted_clock)
    prev = adopter.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is True and len(reads) == 1
    adopted = adopter.adopt(saved["scenario_ref"], prev["write_context"]["write_token"], "r3-clk-adopt-0001", TRIAL_INTENT)
    assert adopted["result"] == "committed" and len(reads) == 2
    assert case.conn.execute("SELECT adopted_at FROM ScheduleHistory WHERE version=2").fetchone()[0] == "2026-09-09T10:00:22"

    # 2. 开放报工 + ETA 11:00，在 12:00 核对：保留具体 wip_eta_expired（含 batch_id、task_ref、动作提示）。
    now[0] = datetime(2026, 9, 9, 10, 5)
    assert field_create(
        field_api,
        case.task(2, case.op_id),
        {"actual_start": "2026-09-09T10:00:00", "actual_machine_ref": case.ref("machine", "M2"),
         "actual_operator_ref": case.ref("operator", "O2")},
    )["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "调度员"},
        request_key="r3-clk-eta-set-001",
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 30)
    eta_draft = create_draft_with_clock(
        case.conn, {"base": {"plan_ref": adopted["data"]["official_plan"]["plan_ref"]}},
        clock=clock, key="r3-wip-code-create-1",
    )
    eta_saved = save_scenario_with_clock(
        case.conn, eta_draft, clock=clock, name="ETA check", key="r3-wip-code-save-001",
    )
    now[0] = datetime(2026, 9, 9, 12, 0)
    expired_prev = trial_adopter(case.conn, clock=clock).preview(eta_saved["scenario_ref"])
    assert expired_prev["validation"]["can_adopt"] is False
    eta_issues = [item for item in expired_prev["validation"]["issues"] if item["code"] == "wip_eta_expired"]
    assert len(eta_issues) == 1
    assert eta_issues[0]["batch_id"] == "B1" and eta_issues[0]["task_ref"] == eta_saved["tasks"][0]["task_ref"]
    assert "预计完工已过" in eta_issues[0]["message"]

    # 3. 开放报工无完成量并登记暂停 -> 保留具体 paused_remaining_quantity_unknown（含 batch_id、task_ref、动作提示）。
    now[0] = datetime(2026, 9, 9, 12, 5)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).register_pause(
        op1_ref, {"reason": "待核对", "declared_operator": "调度员"}, request_key="r3-pause-unknown-01",
    )["result"] == "committed"
    paused_draft = read_draft(case.conn, eta_draft["draft_ref"])
    paused_issues = [
        item for item in paused_draft["validation"]["issues"] if item["code"] == "paused_remaining_quantity_unknown"
    ]
    assert len(paused_issues) == 1
    assert paused_issues[0]["batch_id"] == "B1" and paused_issues[0]["task_ref"] == eta_draft["tasks"][0]["task_ref"]
    assert "剩余数量未知" in paused_issues[0]["message"]


def test_trial_draft_commands_and_zero_change_adoption_keep_their_results(trial_case):
    """D-P5-03：草稿 GET / 改稿 / 保存 / 放弃以最新正式计划为基准照常提交；无待排工序的零变化采用，现场与草稿准入归档
    吻合或不吻合，结论都是没有可采用的变化。"""
    case = trial_case
    _, v1 = run_and_adopt(case, "d-p5-03", "B1", start_date="2026-09-10")
    plan = {"base": {"plan_ref": v1["plan_ref"]}}
    edited = create(case, plan, key="dp503-create-edit-01")
    dropped = create(case, plan, key="dp503-create-drop-01")
    read_draft(case.conn, edited["draft_ref"])
    receipt = change(case, edited, start="2026-09-10T13:00:00", machine="M2", operator="O2", key="dp503-change-0001")
    assert receipt["result"] == "committed", receipt
    moved = read_draft(case.conn, edited["draft_ref"])
    saved = trial_service_default(case.conn).save(
        edited["draft_ref"], {"name": "D-P5-03 save"}, moved["write_context"]["write_token"], "dp503-save-000001"
    )
    assert saved["result"] == "committed", saved
    discarded = trial_service_default(case.conn).discard(
        dropped["draft_ref"], {"confirm": True}, dropped["write_context"]["write_token"], "dp503-discard-0001"
    )
    assert discarded["result"] == "committed", discarded

    WorkbenchBatchPinService(case.conn).set_pin(
        case.ref("batch", "B1"), {"pinned": True}, request_key="dp503-pin-enable-01"
    )
    pinned = create(case, plan, key="dp503-create-pin-001")
    scenario = save_scenario(case.conn, pinned, "D-P5-03 pinned same", "dp503-save-pin-0001")
    adopter = trial_adopter(case.conn, clock=lambda: NOW)

    def assert_nothing_to_adopt():
        preview = adopter.preview(scenario["scenario_ref"])
        codes = [row["code"] for row in preview["validation"]["issues"]]
        assert codes == ["scenario_nothing_to_adopt"], preview["validation"]

    assert_nothing_to_adopt()
    # 与这次试调无关的设备目录变动让现场不再吻合准入归档，结论不变。
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M9','Lathe 9')")
    case.conn.commit()
    assert_nothing_to_adopt()


def _only_batch_candidate(case, batch_id):
    """还没有正式计划时只排 ``batch_id`` 一批的首个候选：从它建稿，试调行只有这一批，之后正式计划里的工序都在范围外。"""
    accepted = case.accept(key=f"a02-run-{batch_id}-00001",
                           settings=case.settings(batch_id, start_date="2026-09-09", end_date="2026-09-20"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


_OCCUPANCY_CODES = frozenset({
    "machine_overlap", "operator_overlap", "execution_resource_overlap", "execution_resource_release_unknown",
    "execution_resource_interval_unknown", "execution_resource_unknown",
})


def test_a02_drafts_occupying_no_segment_keep_live_report_checks(trial_case):
    """A-02：正式版 v2 按 B1 的暂停把余段排在 M1/O1；从只排一批的候选各建一稿后，B3 在 M3 开工，进行中报工未填人员，
    现场随之不再与各稿准入归档吻合。正时长自制 B2 稿、纯外协 BEXT 稿与没有历史实占的纯零工时点 BPT 稿查看时都照常报
    B3 的资源不明，BPT 要用的 M3 照常报释放未知。"""
    case = trial_case
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,status) VALUES ('S1','外协甲','active')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT1','热处理','external')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT1')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P_EXT','外协件')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,status) "
                      "VALUES ('P_EXT',1,'EXT1','热处理','external','S1',?,'active')", (2 * DAY_US,))
    case.batch("BEXT", part_no="P_EXT")
    case.operation("BEXT", op_type_id="EXT1", op_type_name="热处理", source="external", setup_us=None, unit_us=None,
                   machine_id=None, operator_id=None, supplier_id="S1", ext_us=2 * DAY_US)
    case.batch("BPT")
    case.operation("BPT", setup_us=0, unit_us=0, machine_id="M3", operator_id="O3")
    case.batch("B2")
    case.operation("B2", setup_us=0, unit_us=HOUR_US, machine_id="M2", operator_id="O2")
    case.batch("B3")
    b3 = case.operation("B3", machine_id="M3", operator_id="O3")
    case.conn.commit()
    candidates = {batch_id: _only_batch_candidate(case, batch_id) for batch_id in ("B2", "BEXT", "BPT")}

    # v1 排 B1、B3；B1 报 08:00–09:00 完工 1 件后 09:00 登记暂停，v2 把余下 2 件排在 M1/O1 09:00–11:00。
    _, v1 = run_and_adopt(case, "a02-v1", "B1", "B3", start_date="2026-09-09")
    report_internal(case, v1["version"], case.op_id, 1, start="2026-09-09T08:00:00", end="2026-09-09T09:00:00",
                    hours=1, machine="M1", operator="O1")
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 0)).register_pause(
        op_ref(case.conn, case.op_id), {"reason": "让急单", "declared_operator": "调度员"},
        request_key="a02-pause-b1-00001",
    )
    assert paused["result"] == "committed", paused
    _, v2 = run_and_adopt(case, "a02-v2", "B1", "B3", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 9, 10))
    remainder = case.conn.execute(
        "SELECT start_time, end_time FROM Schedule WHERE version=? AND op_id=?", (v2["version"], case.op_id)
    ).fetchone()
    assert tuple(remainder) == ("2026-09-09T09:00:00", "2026-09-09T11:00:00")
    drafts = {
        batch_id: create(case, {"base": {"candidate_ref": ref}}, key=f"a02-draft-{batch_id}-00001")
        for batch_id, ref in candidates.items()
    }
    assert {
        batch_id: [(task["source"], task["start"] < task["end"], task["machine_ref"]) for task in draft["tasks"]]
        for batch_id, draft in drafts.items()
    } == {
        "B2": [("internal", True, case.ref("machine", "M2"))],
        "BEXT": [("external", True, None)],
        "BPT": [("internal", False, case.ref("machine", "M3"))],
    }
    started = case.command("create", case.task(v2["version"], b3), case.values(
        1, actual_start="2026-09-09T09:30:00", actual_end=None, effective_processing_hours=None,
        actual_machine_ref=case.ref("machine", "M3"), actual_operator_ref=None))
    assert started["result"] == "committed", started

    def viewed(draft):
        view = read_draft(case.conn, draft["draft_ref"])
        return sorted(
            (item["code"], item.get("task_ref")) for item in view["validation"]["issues"]
            if item["code"] in _OCCUPANCY_CODES
        )

    point_ref = drafts["BPT"]["tasks"][0]["task_ref"]
    resource_unknown = ("execution_resource_unknown", None)
    assert {batch_id: viewed(draft) for batch_id, draft in drafts.items()} == {
        "B2": [resource_unknown],
        "BEXT": [resource_unknown],
        "BPT": [("execution_resource_release_unknown", point_ref), resource_unknown],
    }


def test_r3_01_unarranged_gap_propagates_ancestor_bound_to_started_successor(trial_case):
    """R3-01：第 1 道有槽（08:00-09:00），第 2、3 道待料未排，现场第 3 道已于 10:00 实际首开：
    勾选顺延移第 1 道至 11:00-12:00 原子拒 422 cascade_blocked（修订与槽位不变）；
    不勾顺延时，改稿后草稿 GET 与保存后方案重开两处均 blocked 且报同一 precedence_violation。"""
    case = trial_case
    batch_command(case, "B1", quantity=2)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    t0 = datetime(2026, 9, 9, 7, 0)
    v1_run = WorkbenchRunWorker(case.conn, clock=lambda: t0, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r3-01-v1-run-0001", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    v1_cand = v1_run["candidates"][0]["candidate_ref"]
    v1 = cand_adopter(case.conn).adopt(v1_cand, cand_preview(case, v1_cand), "r3-01-v1-adopt-01", CAND_INTENT)["data"]["official_plan"]

    # 现场第 3 道于 10:00 实际首开并暂停；第 2 道登记钢材缺料 -> 阶段齐套下仅排第 1 道，第 2、3 道待料未排入草稿。
    rep = case.command(
        "create",
        case.task(v1["version"], op3),
        case.values(
            1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:30:00",
            effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", "M3"),
            actual_operator_ref=case.ref("operator", "O3"),
        ),
    )
    assert rep["result"] == "committed", rep
    op2_ref, op3_ref, b1_ref = op_ref(case.conn, op2), op_ref(case.conn, op3), case.ref("batch", "B1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 10, 30)).register_pause(
        op3_ref, {"reason": "待前序", "declared_operator": "班长"}, request_key="r3-01-pause-op3-1",
    )["result"] == "committed"
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                      "required_quantity": 2, "available_quantity": 0, "operation_ref": op2_ref, "arrivals": []}],
        }))
    stage_run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r3-01-stage-run-1", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    draft = create(case, {"base": {"candidate_ref": stage_run["candidates"][0]["candidate_ref"]}}, key="r3-01-draft-create")
    task_1, = draft["tasks"]
    assert (task_1["sequence"], task_1["start"], task_1["end"]) == (1, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    assert {item["operation_ref"] for item in draft["unplanned_operations"]} == {op2_ref, op3_ref}

    install_wall_clock(case.app, lambda: NOW)
    client = api(case)
    move_inp = {"task_ref": task_1["task_ref"], "machine_ref": task_1["machine_ref"],
                "operator_ref": task_1["operator_ref"], "start": "2026-09-09T11:00:00"}
    blocked = client.post(
        f"{BASE}/drafts/{draft['draft_ref']}/change",
        json={"write_token": draft["write_context"]["write_token"], "request_key": "r3-01-cascade-blk",
              "input": {**move_inp, "cascade_downstream": True}},
    )
    assert blocked.status_code == 422 and blocked.get_json()["error"]["code"] == "cascade_blocked"
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1
    unchanged = read_draft(case.conn, draft["draft_ref"])
    assert (unchanged["tasks"][0]["start"], unchanged["tasks"][0]["end"]) == ("2026-09-09T08:00:00", "2026-09-09T09:00:00")

    moved_resp = client.post(
        f"{BASE}/drafts/{draft['draft_ref']}/change",
        json={"write_token": draft["write_context"]["write_token"], "request_key": "r3-01-no-cascade1",
              "input": {**move_inp, "cascade_downstream": False}},
    )
    assert moved_resp.status_code == 200, moved_resp.get_json()
    draft_get = client.get(f"{BASE}/drafts/{draft['draft_ref']}")
    assert draft_get.status_code == 200, draft_get.get_json()
    moved = draft_get.get_json()["data"]
    assert (moved["tasks"][0]["start"], moved["tasks"][0]["end"]) == ("2026-09-09T11:00:00", "2026-09-09T12:00:00")
    save_resp = client.post(
        f"{BASE}/drafts/{draft['draft_ref']}/save",
        json={"write_token": moved["write_context"]["write_token"], "request_key": "r3-01-save-000001",
              "input": {"name": "R3-01 transitive precedence"}},
    )
    assert save_resp.status_code == 200, save_resp.get_json()
    saved = save_resp.get_json()["data"]
    reopen_resp = client.get(f"{BASE}/scenarios/{saved['scenario_ref']}")
    assert reopen_resp.status_code == 200, reopen_resp.get_json()

    for label, view in (("draft_get", moved), ("scenario_get", reopen_resp.get_json()["data"])):
        assert view["validation"]["constraints_status"] == "blocked", (label, view["validation"])
        prec = [item for item in view["validation"]["issues"] if item["code"] == "precedence_violation"]
        assert len(prec) == 1, (label, view["validation"])
        assert prec[0]["severity"] == "blocker"
        assert prec[0]["batch_id"] == "B1"
        assert prec[0]["related_task_ref"] == view["tasks"][0]["task_ref"]
