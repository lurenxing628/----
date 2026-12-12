"""T2-1 自动带入在用底盘、T2-3/T2-4 钉死与保留种子统一物化复核、T6-4 冻结零工时点事件端到端回归。"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.run.fixed_topology import (
    apply_fixed_windows,
    build_retention_fixed_bounds,
    build_retention_topology,
)
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history_entries.conditions import production_conditions
from core.services.workbench.history_entries.conditions_source import ConditionSource
from core.services.workbench.history_entries.packets import RunPacket
from core.services.workbench.run import preflight as preflight_module
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import PreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.trial_adoption_support import INTENT as TRIAL_INTENT
from tests.workbench.trial_adoption_support import preview as trial_preview
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import changed as trial_changed
from tests.workbench.trial_support import create as trial_create
from tests.workbench.trial_support import service as trial_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

RUN_NOW = datetime(2026, 9, 9, 10, 0, 0)


def _preflight(case, *batches, evaluated_at=RUN_NOW, **settings):
    raw = case.settings(*batches, **settings) if batches else dict(case.settings("B1", **settings), batch_refs=[])
    return PreflightService(case.conn).evaluate_input(
        raw,
        material_day=date.today().isoformat(),
        evaluated_at=evaluated_at,
    )


def _run_and_get_candidate(case, key, *batches, evaluated_at=RUN_NOW, **settings):
    raw = case.settings(*batches, **settings) if batches else dict(case.settings("B1", **settings), batch_refs=[])
    prepared = PreflightService(case.conn).evaluate_input(
        raw, material_day=date.today().isoformat(), evaluated_at=evaluated_at
    )
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: evaluated_at)
    preview = svc.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
    accepted = svc.accept(input_ref, preview["write_context"]["write_token"], "scope-run-request-" + key)
    run = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] in ("complete", "partial"), run
    return accepted["run_ref"], run["candidates"][0]["candidate_ref"]


def _adopt(case, key, candidate_ref):
    adopter = adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(candidate_ref, checked["write_context"]["write_token"], "scope-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _pin(case, batch_id, pinned=True, key="pin-req"):
    outcome = WorkbenchBatchPinService(case.conn).set_pin(
        case.ref("batch", batch_id), {"pinned": pinned}, request_key="scope-pin-request-" + key
    )
    assert outcome["result"] in ("committed", "unchanged"), outcome


def _op_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_id),)
    ).fetchone()[0]


def _trial_move_and_adopt(case, plan_ref, *, op_id, start, machine, operator, key):
    """通过真实试调建稿、调整、保存、预览与采用生成指定时刻的新正式版，不直接改写 Schedule 表。"""
    draft = trial_create(case, {"base": {"plan_ref": plan_ref}}, key=f"scope-trial-create-{key}")
    target_ref = _op_ref(case, op_id)
    task_index = next(idx for idx, task in enumerate(draft["tasks"]) if task["operation_ref"] == target_ref)
    moved = trial_changed(
        case,
        draft,
        start=start,
        machine=machine,
        operator=operator,
        task=task_index,
        key=f"scope-trial-change-{key}",
    )
    saved = trial_service(case.conn).save(
        moved["draft_ref"],
        {"name": f"Moved plan {key}"},
        moved["write_context"]["write_token"],
        f"scope-trial-save-{key}",
    )["data"]
    token = trial_preview(case, saved)
    adopted = trial_adoption_service(case.conn).adopt(
        saved["scenario_ref"], token, f"scope-trial-adopt-{key}", TRIAL_INTENT
    )
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]


def test_auto_includes_active_chassis_when_selecting_only_a_new_batch(candidate_case):
    """T2 测试 1：有正式计划时只勾新批 B2，预检自动带入存活底盘 B1 并返回 chassis_batch_refs，受理/计算/采用按有效范围无 official_scope_not_covered。"""
    case = candidate_case
    _, v1_cand = _run_and_get_candidate(case, "v1", "B1")
    _adopt(case, "v1", v1_cand)

    case.batch("B2")
    op_b2 = case.operation("B2")
    case.conn.commit()

    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    prepared = _preflight(case, "B2")
    data = prepared.data
    assert data["blockers"] == [], data["blockers"]
    assert data["selected_batch_refs"] == [b2_ref]
    assert data["chassis_batch_refs"] == [b1_ref]
    expected_effective = sorted([b1_ref, b2_ref])
    assert data["effective_batch_refs"] == expected_effective
    assert data["normalized_input"]["batch_refs"] == expected_effective
    assert data["scope"]["batch_refs"] == expected_effective
    assert prepared.run_input.settings["batch_refs"] == expected_effective
    assert all(row["blocked"] is False for row in data["tasks"])

    # 手选同时包含底盘 B1 与新批 B2 时，selected_batch_refs 仍扣除底盘只保留纯手选增补 B2。
    both_data = _preflight(case, "B1", "B2").data
    assert both_data["selected_batch_refs"] == [b2_ref]
    assert both_data["chassis_batch_refs"] == [b1_ref]
    assert both_data["effective_batch_refs"] == expected_effective

    _, v2_cand = _run_and_get_candidate(case, "v2-only-b2", "B2")
    v2 = _adopt(case, "v2-only-b2", v2_cand)
    rows = {row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (v2["version"],))}
    assert rows == {case.op_id, op_b2}


def test_empty_manual_selection_succeeds_with_active_chassis_and_blocks_without_chassis(candidate_case):
    """T2 测试 2 & 4：手选为空但有底盘时能检查、计算、采用；撤出最后一批后无底盘再空选仍报 no_eligible_tasks，撤出过的批次可再手选。"""
    case = candidate_case
    _, v1_cand = _run_and_get_candidate(case, "v1-empty", "B1")
    _adopt(case, "v1-empty", v1_cand)

    b1_ref = case.ref("batch", "B1")
    data = _preflight(case).data
    assert data["blockers"] == [], data["blockers"]
    assert data["selected_batch_refs"] == []
    assert data["chassis_batch_refs"] == [b1_ref]
    assert data["effective_batch_refs"] == [b1_ref]
    assert data["normalized_input"]["batch_refs"] == [b1_ref]

    _, v2_cand = _run_and_get_candidate(case, "v2-empty")
    v2 = _adopt(case, "v2-empty", v2_cand)
    assert v2["version"] == 2

    # 钉死后再撤出最后一批：撤出后无活跃底盘，空选拒绝；重选 B1 可照常排且不再产生钉死种子。
    _pin(case, "B1", True, key="pin-before-wd-1")
    withdraw_batch(case.conn, "B1")
    empty = _preflight(case).data
    assert empty["selected_batch_refs"] == []
    assert empty["chassis_batch_refs"] == []
    assert empty["effective_batch_refs"] == []
    assert [item["code"] for item in empty["blockers"]] == ["no_eligible_tasks"]

    _, v3_cand = _run_and_get_candidate(case, "v3-reselect", "B1", start_date="2026-09-11")
    v3 = _adopt(case, "v3-reselect", v3_cand)
    reason = case.conn.execute(
        "SELECT retention_reason FROM Schedule WHERE version=? AND op_id=?", (v3["version"], case.op_id)
    ).fetchone()[0]
    assert reason == "none"


def test_effective_scope_enforces_operation_and_batch_limits(candidate_case, monkeypatch):
    """T2 测试 3：自动带入的在用底盘批次计入单次工序上限与批次上限，超限文案点明含自动带入。"""
    case = candidate_case
    _, v1_cand = _run_and_get_candidate(case, "v1-limit", "B1")
    _adopt(case, "v1-limit", v1_cand)

    case.batch("B2")
    case.operation("B2")
    case.conn.commit()

    # 手选 B2 仅 1 道工序，加上自动带入的 B1 共 2 道 > 上限 1 道。
    monkeypatch.setattr(preflight_module, "MAX_SOLVE_OPERATIONS", 1)
    with pytest.raises(WorkbenchCommandRejected) as op_exc:
        _preflight(case, "B2")
    assert op_exc.value.code == "invalid_input"
    assert "含自动带入的在用计划批次" in str(op_exc.value)
    assert "2 道工序" in str(op_exc.value)

    monkeypatch.setattr(preflight_module, "MAX_SOLVE_OPERATIONS", 100)
    monkeypatch.setattr(preflight_module, "MAX_WINDOW_BATCHES", 1)
    with pytest.raises(WorkbenchCommandRejected) as batch_exc:
        _preflight(case, "B2")
    assert batch_exc.value.code == "invalid_input"
    assert batch_exc.value.fields == ("batch_refs",)


def test_pinned_batch_retains_original_arrangement_and_schedules_arrived_deferred_op(candidate_case):
    """T2 测试 5a：钉死批次在重排与采用中按 batch_pinned 原样保留；仅重算全钉死底盘合法；既有待料后道补齐到料后照常排在固定前道之后。"""
    case = candidate_case
    op_deferred = case.operation("B1", seq=2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b1_ref = case.ref("batch", "B1")
    mat_ref = case.ref("material", "STEEL")
    op2_ref = _op_ref(case, op_deferred)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True, mode="single_instance", target_ref=b1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None, "material_ref": mat_ref, "required_quantity": 1, "available_quantity": 0,
                "operation_ref": op2_ref, "arrivals": [],
            }],
        }))

    _, v1_cand = _run_and_get_candidate(case, "v1-pin", "B1", material_strategy="stage")
    v1 = _adopt(case, "v1-pin", v1_cand)
    # 经真实试调保存并采用把 B1-1 挪到 10:00-10:45，验证重排时钉死种子保住 10:00-10:45 而不是被提前到 08:00。
    v1 = _trial_move_and_adopt(
        case,
        v1["plan_ref"],
        op_id=case.op_id,
        start="2026-09-09T10:00:00",
        machine="M1",
        operator="O1",
        key="pin-b1-1000",
    )
    _pin(case, "B1", True, key="pin-b1-retain-1")

    # 1. 无新批、仅重算全钉死底盘（B1-2 仍按阶段等料）：不被 all_operations_frozen / no_eligible_operations 拦截。
    pf_only = _preflight(case, material_strategy="stage").data
    assert pf_only["blockers"] == [], pf_only["blockers"]
    by_op = {row["operation_ref"]: row for row in pf_only["tasks"]}
    assert by_op[_op_ref(case, case.op_id)]["held"] == {
        "basis": "batch_pinned",
        "start": "2026-09-09T10:00:00",
        "end": "2026-09-09T10:45:00",
    }
    assert by_op[op2_ref]["held"] is None
    _, only_cand = _run_and_get_candidate(case, "v2-only-pinned", material_strategy="stage")
    v2 = _adopt(case, "v2-only-pinned", only_cand)
    v2_row = case.conn.execute(
        "SELECT start_time, end_time, retention_reason FROM Schedule WHERE version=? AND op_id=?",
        (v2["version"], case.op_id),
    ).fetchone()
    assert tuple(v2_row) == ("2026-09-09T10:00:00", "2026-09-09T10:45:00", "batch_pinned")

    # 2. 原待料第 2 道补齐物料 + 新急单 B2：B1-1 保持 10:00-10:45 (batch_pinned)，B1-2 排在 B1-1 之后 (none)。
    req_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B1'").fetchone()[0]
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True, mode="single_instance", target_ref=b1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": material_row_key(b1_ref, req_id), "material_ref": mat_ref, "required_quantity": 1,
                "available_quantity": 1, "operation_ref": op2_ref, "arrivals": [],
            }],
        }))
    case.batch("B2", priority="critical")
    case.operation("B2")
    case.conn.commit()

    _, v3_cand = _run_and_get_candidate(case, "v3-pin-arrived", "B2")
    v3 = _adopt(case, "v3-pin-arrived", v3_cand)
    rows = {
        row["op_id"]: (row["start_time"], row["end_time"], row["retention_reason"])
        for row in case.conn.execute(
            "SELECT op_id, start_time, end_time, retention_reason FROM Schedule WHERE version=?",
            (v3["version"],),
        )
    }
    assert rows[case.op_id] == ("2026-09-09T10:00:00", "2026-09-09T10:45:00", "batch_pinned")
    assert rows[op_deferred][2] == "none"
    assert datetime.fromisoformat(rows[op_deferred][0]) >= datetime(2026, 9, 9, 10, 45)


def test_pinned_conflicts_block_preflight(candidate_case):
    """T2 测试 5b：未报工且原开工早于排产起日的钉死工序、钉死撞停机、前道续占 ETA 晚于后道钉死开工均在预检阻断并提示解钉。"""
    case = candidate_case
    op2 = case.operation("B1", seq=2)
    case.conn.commit()
    _, v1_cand = _run_and_get_candidate(case, "v1-pin-conf", "B1")
    v1 = _adopt(case, "v1-pin-conf", v1_cand)
    _pin(case, "B1", True, key="pin-b1-conf-001")

    # 1. 起日前未报工的钉死工序（v1 排在 09-09，新排产起日 09-10）：预检即阻断并提示解钉。
    before_start_pf = _preflight(case, "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 9)).data
    before_codes = [item["code"] for item in before_start_pf["blockers"]]
    assert "locked_before_run_start" in before_codes, before_start_pf["blockers"]
    assert any("解除" in item["message"] for item in before_start_pf["blockers"] if item["code"] == "locked_before_run_start")

    # 2. 钉死工序撞新停机：预检阻断并提示解除钉死。
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES ('M1','machine','M1','2026-09-09 08:00:00','2026-09-09 09:00:00',?,?,'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 8)), datetime_to_us(datetime(2026, 9, 9, 9))),
    )
    case.conn.commit()
    dt_pf = _preflight(case, "B1", start_date="2026-09-09").data
    dt_blockers = [item for item in dt_pf["blockers"] if item["code"] == "locked_downtime_conflict"]
    assert dt_blockers, dt_pf["blockers"]
    assert "解除" in dt_blockers[0]["message"]
    case.conn.execute("DELETE FROM MachineDowntimes")
    case.conn.commit()

    # 3. 前道第 1 道在制续占、ETA 设到 14:00，晚于第 2 道钉死开工 08:45：预检阻断 locked_predecessor_finish_conflict。
    started = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T08:30:00", effective_processing_hours=0.5),
    )
    assert started["result"] == "committed", started
    eta_outcome = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 35)
    ).set_finish_estimate(
        _op_ref(case, case.op_id),
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "调度员"},
        request_key="scope-eta-request-b1-op1-0001",
    )
    assert eta_outcome["result"] == "committed", eta_outcome

    eta_pf = _preflight(case, "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 40)).data
    eta_blockers = [item for item in eta_pf["blockers"] if item["code"] == "locked_predecessor_finish_conflict"]
    assert eta_blockers, eta_pf["blockers"]
    assert eta_blockers[0]["operation_ref"] == _op_ref(case, op2)
    assert eta_blockers[0]["summary_title"] == "保留安排与同批工序前后顺序冲突"
    assert "解除" in eta_blockers[0]["message"]


def test_retention_priority_and_history_freeze_members_exclude_pinned(candidate_case):
    """T2 测试 7：钉死 + 不重排时段 -> batch_pinned 且不计入历史不重排时段成员；续占 + 钉死 -> wip_continuation；采用核对逐行一致。"""
    case = candidate_case
    op2 = case.operation("B1", seq=2)
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Op2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.batch("B2")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()

    _, v1_cand = _run_and_get_candidate(case, "v1-prio", "B1", "B2")
    v1 = _adopt(case, "v1-prio", v1_cand)
    # 经真实试调保存并采用把 B1-2 安排到 15:00-15:45，保证在 B1-1 续占 ETA(14:00) 之后，且三道工序均落在不重排时段内。
    v1 = _trial_move_and_adopt(
        case,
        v1["plan_ref"],
        op_id=op2,
        start="2026-09-09T15:00:00",
        machine="M1",
        operator="O1",
        key="prio-b1-1500",
    )
    _pin(case, "B1", True, key="pin-b1-prio-001")

    # B1-1 开工部分报工并设 ETA=14:00（同时处于钉死批次 + 不重排时段）。
    started = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T08:30:00", effective_processing_hours=0.5),
    )
    assert started["result"] == "committed", started
    eta_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 35)
    ).set_finish_estimate(
        _op_ref(case, case.op_id),
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "调度员"},
        request_key="scope-eta-request-b1-prio-001",
    )
    assert eta_res["result"] == "committed", eta_res

    # 加一个不在不重排时段也不钉死的新批 B3（确保不是全窗冻结），同时对 v2 开启 09-09 全天不重排时段。
    case.batch("B3")
    case.operation("B3", machine_id="M2", operator_id="O2")
    case.conn.commit()

    hold = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}
    run_ref, v2_cand = _run_and_get_candidate(
        case, "v2-prio", "B3", hold_window=hold, evaluated_at=datetime(2026, 9, 9, 8, 40)
    )
    v2 = _adopt(case, "v2-prio", v2_cand)

    reasons = {
        row["op_id"]: row["retention_reason"]
        for row in case.conn.execute("SELECT op_id, retention_reason FROM Schedule WHERE version=?", (v2["version"],))
    }
    assert reasons[case.op_id] == "wip_continuation"
    assert reasons[op2] == "batch_pinned"
    assert reasons[op_b2] == "hold_window"

    store = CandidateStore(case.conn)
    with candidate_read_snapshot(case.conn):
        capture = store.capture(run_ref)
        packet = RunPacket(
            run_ref,
            "run:" + run_ref,
            capture,
            store.generation_facts(capture),
            store.receipt(store.run(run_ref)),
            store.candidate(v2_cand),
            store.tasks(v2_cand),
        )
    projection = production_conditions(ConditionSource(packet))[0]
    members = {entity for category, entity, field in projection.rows if category == "freeze" and field == "frozen_member"}
    assert members == {_op_ref(case, op_b2)}


def test_zero_duration_point_event_in_hold_window_admits_and_adopts_without_point_work_closure(candidate_case):
    """T6-4：零工时点事件在不重排时段内受理、计算与采用全链通过，且 official_source 不再挂 point_work 全版扫描闭包。"""
    case = candidate_case
    zero_op = case.operation("B1", seq=2, setup_hours=0, unit_hours=0)
    case.conn.commit()

    _, v1_cand = _run_and_get_candidate(case, "v1-pt", "B1")
    v1 = _adopt(case, "v1-pt", v1_cand)
    assert case.conn.execute(
        "SELECT is_point_event FROM Schedule WHERE version=? AND op_id=?", (v1["version"], zero_op)
    ).fetchone()[0] == 1

    with PreflightFacts.open(case.conn) as facts:
        source = facts.official_source(v1["version"])
        assert source is not None and "documents" in source
        assert "point_work" not in source

    # 新批 B2 与不重排时段一起重排：B1 的零工时点事件在时段内按原行见证保留并采用通过。
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    hold = {"start": "2026-09-09T00:00:00", "end": "2026-09-10T00:00:00"}
    _, v2_cand = _run_and_get_candidate(case, "v2-pt", "B2", hold_window=hold)
    v2 = _adopt(case, "v2-pt", v2_cand)
    row = case.conn.execute(
        "SELECT is_point_event, retention_reason FROM Schedule WHERE version=? AND op_id=?",
        (v2["version"], zero_op),
    ).fetchone()
    assert tuple(row) == (1, "hold_window")


def test_retained_predecessor_blocks_started_successor_in_preflight_and_admission(candidate_case):
    """R3-#1：前道 08:00-08:45 分别处于钉死与不重排时段、同批后道（直连与隔自由中间序）08:15 已开工时，预检阻断且拒绝受理。"""
    case = candidate_case
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
        """
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    # B1：第 1 道 08:00-08:45（M1/O1），第 2 道 08:45-09:30（M1/O1，自由中间序），第 3 道 09:30-10:15（M2/O2，08:15 已开工暂停）。
    op2 = case.operation("B1", seq=2, machine_id="M1", operator_id="O1", setup_hours=0.25, unit_hours=0.05)
    op3 = case.operation("B1", seq=3, machine_id="M2", operator_id="O2", setup_hours=0.25, unit_hours=0.05)
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0.25, unit_hours=0.05 WHERE id=?", (case.op_id,))
    # B2：直连 2 道工序，第 1 道 08:00-08:45（M2/O2），第 2 道（M1/O1）08:15 已开工续占。
    case.batch("B2", quantity=10)
    b2_op1 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_hours=0.25, unit_hours=0.05)
    b2_op2 = case.operation("B2", seq=2, machine_id="M1", operator_id="O1", setup_hours=0.25, unit_hours=0.05)
    case.conn.commit()

    _, v1_cand = _run_and_get_candidate(case, "v1-held-pred", "B1", "B2")
    v1 = _adopt(case, "v1-held-pred", v1_cand)
    v1_rows = {
        row["op_id"]: (row["start_time"], row["end_time"])
        for row in case.conn.execute("SELECT op_id, start_time, end_time FROM Schedule WHERE version=?", (v1["version"],))
    }
    assert v1_rows[case.op_id] == ("2026-09-09T08:00:00", "2026-09-09T08:45:00")
    assert v1_rows[op2] == ("2026-09-09T08:45:00", "2026-09-09T09:30:00")
    assert v1_rows[b2_op1] == ("2026-09-09T08:00:00", "2026-09-09T08:45:00")

    # 1. B1 第 3 道在 08:15 实际开工并登记暂停（与第 1 道之间隔着第 2 道自由工序）；B2 第 2 道在 08:15 实际开工并登记续占 ETA。
    r_op3 = case.command(
        "create",
        case.task(v1["version"], op3),
        case.values(
            2,
            actual_start="2026-09-09T08:15:00",
            actual_end="2026-09-09T08:25:00",
            effective_processing_hours=0.16,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert r_op3["result"] == "committed", r_op3
    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 30)
    ).register_pause(
        _op_ref(case, op3),
        {"reason": "临时换料暂停", "declared_operator": "调度员"},
        request_key="scope-held-pred-pause-op3-0001",
    )
    assert pause_res["result"] == "committed", pause_res

    r_b2_2 = case.command(
        "create",
        case.task(v1["version"], b2_op2),
        case.values(
            2,
            actual_start="2026-09-09T08:15:00",
            actual_end="2026-09-09T08:30:00",
            effective_processing_hours=0.25,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert r_b2_2["result"] == "committed", r_b2_2
    eta_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 35)
    ).set_finish_estimate(
        _op_ref(case, b2_op2),
        {"estimated_finish_at": "2026-09-09T11:30:00", "declared_operator": "调度员"},
        request_key="scope-held-pred-eta-b2-0001",
    )
    assert eta_res["result"] == "committed", eta_res

    eval_now = datetime(2026, 9, 9, 8, 40)
    op3_ref, b2_op2_ref = _op_ref(case, op3), _op_ref(case, b2_op2)

    # 2. 不重排时段 [08:00, 08:30)：B1 第 1 道与 B2 第 1 道落入时段（08:00-08:45），B1 第 2 道在时段外为自由工序。
    hold_pf = _preflight(
        case,
        "B1",
        "B2",
        hold_window={"start": "2026-09-09T08:00:00", "end": "2026-09-09T08:30:00"},
        evaluated_at=eval_now,
    )
    hold_tasks = {row["operation_ref"]: row for row in hold_pf.data["tasks"]}
    assert hold_tasks[_op_ref(case, op2)]["held"] is None
    hold_blockers = {
        item["operation_ref"]: item
        for item in hold_pf.data["blockers"]
        if item["code"] == "locked_predecessor_finish_conflict"
    }
    assert set(hold_blockers) == {op3_ref, b2_op2_ref}, hold_pf.data["blockers"]
    for ref in (op3_ref, b2_op2_ref):
        assert hold_blockers[ref]["summary_title"] == "保留安排与同批工序前后顺序冲突"
        msg = hold_blockers[ref]["message"]
        assert "不重排时段" in msg and "2026-09-09 08:15:00" in msg and "2026-09-09 08:45:00" in msg
    hold_input_ref = issue_preflight_input_token(hold_pf)[0]
    hold_preview = run_service(case.conn, clock=lambda: eval_now).preview(
        admit_preflight_input_token(hold_input_ref), now=eval_now
    )
    assert hold_preview["write_context"]["capabilities"]["scheduling.run"] is False

    # 3. 取消 B1 第 3 道暂停并改为续占（公开钉死不允许批次仍有开放暂停），再钉死 B1 与 B2（关闭不重排时段）：预检同样当场阻断并拒绝受理。
    cancel_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 32)
    ).cancel_pause(
        _op_ref(case, op3),
        {"pause_ref": pause_res["data"]["pause_ref"]},
        request_key="scope-held-pred-cancel-pause-op3-0001",
    )
    assert cancel_res["result"] == "committed", cancel_res
    op3_eta = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 8, 35)
    ).set_finish_estimate(
        _op_ref(case, op3),
        {"estimated_finish_at": "2026-09-09T11:30:00", "declared_operator": "调度员"},
        request_key="scope-held-pred-eta-op3-0001",
    )
    assert op3_eta["result"] == "committed", op3_eta

    _pin(case, "B1", True, key="pin-b1-held-pred")
    _pin(case, "B2", True, key="pin-b2-held-pred")
    pin_pf = _preflight(case, "B1", "B2", hold_window=None, evaluated_at=eval_now)
    pin_blockers = {
        item["operation_ref"]: item
        for item in pin_pf.data["blockers"]
        if item["code"] == "locked_predecessor_finish_conflict"
    }
    assert set(pin_blockers) == {op3_ref, b2_op2_ref}, pin_pf.data["blockers"]
    assert "已钉死" in pin_blockers[b2_op2_ref]["message"]
    assert "2026-09-09 08:15:00" in pin_blockers[b2_op2_ref]["message"]
    assert "2026-09-09 08:45:00" in pin_blockers[b2_op2_ref]["message"]
    assert "已钉死" in pin_blockers[op3_ref]["message"]
    assert "2026-09-09 08:15:00" in pin_blockers[op3_ref]["message"]
    assert "2026-09-09 09:30:00" in pin_blockers[op3_ref]["message"]
    pin_input_ref = issue_preflight_input_token(pin_pf)[0]
    pin_preview = run_service(case.conn, clock=lambda: eval_now).preview(
        admit_preflight_input_token(pin_input_ref), now=eval_now
    )
    assert pin_preview["write_context"]["capabilities"]["scheduling.run"] is False


def test_apply_fixed_windows_honors_paused_start_and_touching_edges():
    """共同硬底拓扑时窗：未排暂停工序以 first_actual_start 给前道定完工上限且不伪造完工终点，端点取相接时刻。"""
    from types import SimpleNamespace

    from tests._support.algo_operations import make_algo_op

    t0800, t0900, t1000 = (datetime(2026, 9, 9, hour, 0) for hour in (8, 9, 10))
    ops = [make_algo_op(id=op_id, batch_id="B1", seq=op_id) for op_id in (1, 2, 3, 4)]
    rows = [{"op_id": op.id, "operation_ref": f"OP{op.id}", "batch_id": "B1", "sequence": op.seq,
             "predecessor_refs": [f"OP{op.id - 1}"] if op.id > 1 else []} for op in ops]
    facts = {1: SimpleNamespace(first_actual_start=t0800), 3: SimpleNamespace(first_actual_start=t1000)}
    topology = build_retention_topology(rows, groups={})
    fixed_bounds = build_retention_fixed_bounds(
        topology,
        operations=ops,
        seed_results=[{"op_id": 1, "start_time": t0800, "end_time": t0900}],
        execution_facts=facts,
    )
    _, to_schedule = apply_fixed_windows(
        topology=topology, algo_ops=ops, to_schedule=ops[1:], fixed_bounds=fixed_bounds,
    )
    windows = {op.id: (op.fixed_release_at, op.fixed_finish_by) for op in to_schedule}
    # 第 2 道夹在第 1 道完工与第 3 道暂停首实开之间，时窗端点正好是两侧固定时刻。
    assert windows[2] == (t0900, t1000)
    # 暂停工序未排定时不伪造完工终点：第 4 道只受第 1 道完工放行，第 3 道不给它完工放行；原对象不被改写。
    assert windows[4] == (t0900, None)
    assert all(op.fixed_release_at is None and op.fixed_finish_by is None for op in ops)
