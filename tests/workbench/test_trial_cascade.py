"""Batch 6 T5：试调自动顺延同批后续工序、统一变更日志与输入契约回归测试。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime
from unittest.mock import MagicMock

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial_adoption import TrialAdoptionBlocked
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial import validation as trial_validation
from core.services.workbench.trial.adoption import (
    WorkbenchTrialAdoptionService,
    WorkbenchTrialSaveAndAdoptService,
    _preview_save_and_adopt,
)
from core.services.workbench.trial.adoption_validation import validate_trial_adoption
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.piece_chain_support import piece_layout
from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
from tests.workbench.trial_adoption_support import api as adoption_api
from tests.workbench.trial_support import (
    BASE,
    NOW,
    api,
    batch_command,
    candidate,
    create,
    read_draft,
    record_template_births,
    revise_template_hours,
    service,
    settle_part_template,
    sync_operations,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def _task_of(data, batch_id: str, sequence: int):
    return next(task for task in data["tasks"] if task["batch_id"] == batch_id and task["sequence"] == sequence)


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
        (str(op_id),),
    ).fetchone()[0]


def _run_and_adopt(case, key: str, *batch_ids: str, start_date: str, evaluated_at: datetime = NOW):
    settings = case.settings(*batch_ids, start_date=start_date, end_date="2026-09-25")
    accepted = case.accept(key=f"cascade-run-{key}", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    adopter = WorkbenchRunCandidateAdoptionService(
        case.conn, integration_enabled=True, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: evaluated_at,
    )
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"], preview["validation"]
    adopted = adopter.adopt(cand_ref, preview["write_context"]["write_token"], f"cascade-adopt-{key}", CANDIDATE_INTENT)
    assert adopted["result"] == "committed", adopted
    return cand_ref, adopted["data"]["official_plan"]


def _post_change(case, draft, task, *, start, machine_ref=None, operator_ref=None, cascade_downstream=False, key="cascade-chg-01"):
    payload = {
        "task_ref": task["task_ref"], "start": start, "cascade_downstream": cascade_downstream,
        "machine_ref": task["machine_ref"] if machine_ref is None else machine_ref,
        "operator_ref": task["operator_ref"] if operator_ref is None else operator_ref,
    }
    return service(case.conn).change(draft["draft_ref"], payload, draft["write_context"]["write_token"], key)


def _moved(case, draft, task, **kwargs):
    """``_post_change`` the draft view ``draft``, then read the draft again as the page does after the receipt."""
    assert _post_change(case, draft, task, **kwargs)["ok"] is True
    return read_draft(case.conn, draft["draft_ref"])


def test_cascade_shifts_batch_successors_keeps_unrelated_and_records_one_history(trial_case):
    """T5 第 1 条（常规顺延）：拖 A 晚 4h，同批 B/C 按原资源后移，无关批次不动，单修订单日志。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    op_a = case.op_id
    op_b = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_c = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.batch("B2", quantity=1)
    op_other = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "basic-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-basic-create")
    task_a, task_b, task_c, task_other = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2), _task_of(draft, "B1", 3), _task_of(draft, "B2", 1)
    assert (task_a["start"], task_a["end"]) == ("2026-09-09T08:00:00", "2026-09-09T09:00:00")
    assert (task_b["start"], task_b["end"]) == ("2026-09-09T09:00:00", "2026-09-09T10:00:00")
    assert (task_c["start"], task_c["end"]) == ("2026-09-09T10:00:00", "2026-09-09T11:00:00")

    res = _post_change(case, draft, task_a, start="2026-09-09T12:00:00", cascade_downstream=True, key="cascade-basic-chg-01")
    assert res["result"] == "committed" and res["data"]["cascaded_successor_count"] == 2, res
    data = read_draft(case.conn, draft["draft_ref"])
    after_a, after_b, after_c, after_other = _task_of(data, "B1", 1), _task_of(data, "B1", 2), _task_of(data, "B1", 3), _task_of(data, "B2", 1)
    assert (after_a["start"], after_a["end"]) == ("2026-09-09T12:00:00", "2026-09-09T13:00:00")
    assert (after_b["start"], after_b["end"]) == ("2026-09-09T13:00:00", "2026-09-09T14:00:00")
    assert (after_b["machine_ref"], after_b["operator_ref"]) == (task_b["machine_ref"], task_b["operator_ref"])
    assert (after_c["start"], after_c["end"]) == ("2026-09-09T14:00:00", "2026-09-09T15:00:00")
    assert (after_c["machine_ref"], after_c["operator_ref"]) == (task_c["machine_ref"], task_c["operator_ref"])
    assert (after_other["start"], after_other["end"]) == (task_other["start"], task_other["end"])
    assert data["validation"]["constraints_status"] == "valid", data["validation"]
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 2
    assert len(data["change_history"]) == 1
    entry = data["change_history"][0]
    assert entry["task_ref"] == task_a["task_ref"] and entry["before"]["start"] == task_a["start"] and entry["after"]["start"] == "2026-09-09T12:00:00"
    assert [item["task_ref"] for item in entry["cascaded"]] == [task_b["task_ref"], task_c["task_ref"]]
    assert entry["cascaded"][0]["before"]["start"] == task_b["start"] and entry["cascaded"][0]["after"]["start"] == "2026-09-09T13:00:00"
    assert entry["cascaded"][1]["after"]["start"] == "2026-09-09T14:00:00" and op_a and op_b and op_c and op_other


def test_cascade_weekend_rollover_and_point_successor_keeps_zero_duration(trial_case):
    """T5 第 1 条（跨周末与点工序）：周五 17:00 后顺延落周一，零工时点工序保持零时长不报 422。"""
    case = trial_case
    case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1", ('[{"start":"08:00","end":"17:00","day_offset":0}]',))
    batch_command(case, "B1", quantity=1)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=0)
    case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "wknd-v1", "B1", start_date="2026-09-11", evaluated_at=datetime(2026, 9, 11, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-wknd-create")
    task_1, task_2 = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2)
    assert task_2["start"] == task_2["end"]

    res = _post_change(case, draft, task_1, start="2026-09-11T16:00:00", cascade_downstream=True, key="cascade-wknd-chg-01")
    assert res["result"] == "committed"
    data = read_draft(case.conn, draft["draft_ref"])
    after_1, after_2, after_3 = _task_of(data, "B1", 1), _task_of(data, "B1", 2), _task_of(data, "B1", 3)
    assert (after_1["start"], after_1["end"]) == ("2026-09-11T16:00:00", "2026-09-11T17:00:00")
    assert (after_2["start"], after_2["end"]) == ("2026-09-14T08:00:00", "2026-09-14T08:00:00")
    assert after_2["event_kind"] == "point" and after_2["duration_seconds"] == 0
    assert (after_3["start"], after_3["end"]) == ("2026-09-14T08:00:00", "2026-09-14T09:00:00")
    assert data["validation"]["constraints_status"] == "valid", data["validation"]


def test_cascade_stops_when_successor_already_later_and_unchecked_keeps_precedence_violation(trial_case):
    """T5 第 2 条：后继已更晚则止步；不勾顺延只改 A（cascaded=[]）并保留 precedence_violation。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "stop-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-stop-create")
    step1 = _moved(case, draft, _task_of(draft, "B1", 2), start="2026-09-09T13:00:00", cascade_downstream=True, key="cascade-stop-0001")
    assert _task_of(step1, "B1", 3)["start"] == "2026-09-09T14:00:00"
    step2 = _moved(case, step1, _task_of(step1, "B1", 1), start="2026-09-09T11:00:00", cascade_downstream=True, key="cascade-stop-0002")
    assert _task_of(step2, "B1", 2)["start"] == "2026-09-09T13:00:00" and _task_of(step2, "B1", 3)["start"] == "2026-09-09T14:00:00"
    assert step2["change_history"][-1]["cascaded"] == []
    step3 = _moved(case, step2, _task_of(step2, "B1", 1), start="2026-09-09T14:00:00", cascade_downstream=False, key="cascade-stop-0003")
    assert _task_of(step3, "B1", 1)["start"] == "2026-09-09T14:00:00" and _task_of(step3, "B1", 2)["start"] == "2026-09-09T13:00:00"
    assert step3["change_history"][-1]["cascaded"] == []
    assert any(item["code"] == "precedence_violation" for item in step3["validation"]["issues"])


def test_in_place_drag_with_only_a_new_work_basis_writes_it_and_pushes_no_overlapped_successor(trial_case):
    """把第 1 道不勾顺延挪到 09:30（压住 09:00 开工的第 2 道），批次再从 1 件改成 2 件：原需求仍是 1 件 1 小时，只有本次
    执行目标量变了。勾着顺延原位再拖第 1 道（设备人员与起止都不变）：写入它按 2 件执行目标的新工时依据，第 2 道不顺延，
    先后冲突照旧。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    draft = create(case, candidate(case), key="cascade-basis-create")
    overlapped = _moved(case, draft, _task_of(draft, "B1", 1), start="2026-09-09T09:30:00", key="cascade-basis-0001")
    first, second = _task_of(overlapped, "B1", 1), _task_of(overlapped, "B1", 2)
    assert (first["start"], first["end"], second["start"]) == ("2026-09-09T09:30:00", "2026-09-09T10:30:00", "2026-09-09T09:00:00")
    assert first["operation_effort"]["after"]["execution_target_quantity"] == 1
    batch_command(case, "B1", quantity=2)
    stale = read_draft(case.conn, draft["draft_ref"])
    res = _post_change(case, stale, _task_of(stale, "B1", 1), start="2026-09-09T09:30:00", cascade_downstream=True,
                       key="cascade-basis-0002")
    assert res["result"] == "committed" and res["data"]["cascaded_successor_count"] == 0, res
    data = read_draft(case.conn, draft["draft_ref"])
    after_first, after_second = _task_of(data, "B1", 1), _task_of(data, "B1", 2)
    assert (after_first["start"], after_first["end"]) == (first["start"], first["end"])
    assert after_first["operation_effort"]["after"]["execution_target_quantity"] == 2
    assert after_first["operation_effort"]["after"]["required_standard_hours"] == 1
    assert (after_second["start"], after_second["end"]) == (second["start"], second["end"])
    entry = data["change_history"][-1]
    assert entry["task_ref"] == first["task_ref"] and entry["cascaded"] == []
    assert any(item["code"] == "precedence_violation" for item in data["validation"]["issues"])


def test_cascade_rejects_whole_edit_when_successor_is_protected(trial_case):
    """T5 第 3 条：受保护后继需挪时原子拒 422 cascade_blocked 并点名，草稿不变。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    op_b = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "prot-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-prot-create")
    rep = case.command("create", case.task(v1["version"], op_b), case.values(
        1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00",
        effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert rep["result"] == "committed", rep
    refreshed = read_draft(case.conn, draft["draft_ref"])
    task_a, task_b = _task_of(refreshed, "B1", 1), _task_of(refreshed, "B1", 2)
    with pytest.raises(WorkbenchCommandRejected) as exc:
        _post_change(case, refreshed, task_a, start="2026-09-09T11:00:00", cascade_downstream=True, key="cascade-prot-chg-01")
    assert exc.value.code == "cascade_blocked" and exc.value.status == 422
    assert "B1" in str(exc.value) and "第2道" in str(exc.value) and "Turning" in str(exc.value)
    after = read_draft(case.conn, draft["draft_ref"])
    assert _task_of(after, "B1", 1)["start"] == task_a["start"] and _task_of(after, "B1", 2)["start"] == task_b["start"]
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1


def test_cascade_rejects_whole_edit_when_successor_estimate_fails(trial_case):
    """T5 第 4 条：建稿后后继人员班次改为全休致估时失败，原子拒 422 cascade_blocked 并点名。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "est-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-est-create")
    task_a, task_b = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2)
    case.conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days,status) VALUES ('SP_REST','All Rest','2026-09-09',1,'active')")
    case.conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) VALUES ('SP_REST',0,1,'[]')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('O2','SP_REST')")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as exc:
        _post_change(case, draft, task_a, start="2026-09-09T11:00:00", cascade_downstream=True, key="cascade-est-chg-01")
    assert exc.value.code == "cascade_blocked" and exc.value.status == 422
    assert "B1" in str(exc.value) and "第2道" in str(exc.value)
    after = read_draft(case.conn, draft["draft_ref"])
    assert _task_of(after, "B1", 1)["start"] == task_a["start"] and _task_of(after, "B1", 2)["start"] == task_b["start"]
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1


def test_cascade_shifts_merged_external_group_together_and_keeps_dragged_member_unmerged(trial_case):
    """T5 第 5 条：合并外协组整组同周期后移；拖组内成员保留 external_group_split；前道再推不倒拉。"""
    case = trial_case
    case.conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    case.conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) VALUES ('G','P1',2,4,'merged',172800000000,'S1')")
    for seq, unit_us in ((1, HOUR_US), (5, HOUR_US)):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','internal',0,?)", (seq, unit_us))
    for seq in (2, 3, 4):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','external','S1','G',0,0)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    sync_operations(case, "B1", "cascade-ext-sync-0001")
    batch_command(case, "B1", quantity=1)
    _, v1 = _run_and_adopt(case, "ext-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-ext-create")

    moved = _moved(case, draft, _task_of(draft, "B1", 1), start="2026-09-09T13:00:00", cascade_downstream=True, key="cascade-ext-chg-01")
    for seq in (2, 3, 4):
        assert (_task_of(moved, "B1", seq)["start"], _task_of(moved, "B1", seq)["end"]) == ("2026-09-09T14:00:00", "2026-09-11T14:00:00")
        # 外协不占本厂设备人员，当前侧占用段为空。
        assert _task_of(moved, "B1", seq)["occupancy"] == []
    assert (_task_of(moved, "B1", 5)["start"], _task_of(moved, "B1", 5)["end"]) == ("2026-09-11T14:00:00", "2026-09-11T15:00:00")
    assert moved["validation"]["constraints_status"] == "valid", moved["validation"]

    split = _moved(case, moved, _task_of(moved, "B1", 2), start="2026-09-10T08:00:00", machine_ref=None, operator_ref=None, cascade_downstream=True, key="cascade-ext-chg-02")
    assert _task_of(split, "B1", 2)["start"] == "2026-09-10T08:00:00"
    assert _task_of(split, "B1", 3)["start"] == "2026-09-09T14:00:00" and _task_of(split, "B1", 4)["start"] == "2026-09-09T14:00:00"
    assert any(item["code"] == "external_group_split" for item in split["validation"]["issues"])

    rejoined_res = _post_change(case, split, _task_of(split, "B1", 1), start="2026-09-09T14:00:00", cascade_downstream=True, key="cascade-ext-chg-03")
    assert rejoined_res["result"] == "committed"
    rejoined = read_draft(case.conn, split["draft_ref"])
    assert _task_of(rejoined, "B1", 1)["end"] == "2026-09-09T15:00:00"
    for seq in (2, 3, 4):
        assert (_task_of(rejoined, "B1", seq)["start"], _task_of(rejoined, "B1", seq)["end"]) == ("2026-09-10T08:00:00", "2026-09-12T08:00:00")
    assert rejoined["validation"]["constraints_status"] == "valid", rejoined["validation"]


def test_cascade_paused_remainder_successor_respects_release_time_and_remaining_hours(trial_case):
    """T5 第 6 条：暂停余段后继顺延后不早于释放时刻且按暂停剩余工时估时。"""
    case = trial_case
    batch_command(case, "B1", quantity=10)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=360000000 WHERE id=?", (case.op_id,))
    op_2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "pause-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))
    assert case.command("create", case.task(v1["version"], op_2), case.values(
        6, actual_start="2026-09-10T09:00:00", actual_end="2026-09-10T10:00:00",
        effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10, 0)).register_pause(
        _op_ref(case.conn, op_2), {"reason": "临时让机", "declared_operator": "班长"}, request_key="cascade-pause-op2")["result"] == "committed"
    _, v2 = _run_and_adopt(case, "pause-v2", "B1", start_date="2026-09-10", evaluated_at=NOW)
    draft = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="cascade-pause-create")
    task_1, task_2 = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2)
    assert task_2["hours"]["total_hours"] == pytest.approx(2.0) and task_2["start"] >= "2026-09-10T10:00:00"
    res = _post_change(case, draft, task_1, start="2026-09-10T12:00:00", cascade_downstream=True, key="cascade-pause-chg-01")
    assert res["result"] == "committed"
    moved = read_draft(case.conn, draft["draft_ref"])
    assert (_task_of(moved, "B1", 2)["start"], _task_of(moved, "B1", 2)["end"]) == ("2026-09-10T13:00:00", "2026-09-10T15:00:00")


def test_change_input_requires_bool_cascade_downstream_and_binds_to_request_key(trial_case):
    """T5 第 7 条：cascade_downstream 缺失/非布尔报 400；同请求键异值报 409。"""
    case = trial_case
    draft = create(case)
    client, task, token = api(case), draft["tasks"][0], draft["write_context"]["write_token"]
    base_input = {"task_ref": task["task_ref"], "machine_ref": case.ref("machine", "M2"),
                  "operator_ref": case.ref("operator", "O2"), "start": "2026-09-09T13:00:00"}
    assert client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": token, "request_key": "cascade-bad-missing", "input": base_input}).status_code == 400
    for idx, bad in enumerate((1, 0, "true", None)):
        resp = client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": token, "request_key": f"cascade-bad-type-{idx}", "input": {**base_input, "cascade_downstream": bad}})
        assert resp.status_code == 400, (bad, resp.get_json())
    ok = client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": token, "request_key": "cascade-idem-key-01", "input": {**base_input, "cascade_downstream": False}})
    assert ok.status_code == 200, ok.get_json()
    conflict = client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": token, "request_key": "cascade-idem-key-01", "input": {**base_input, "cascade_downstream": True}})
    assert conflict.status_code == 409 and conflict.get_json()["error"]["code"] == "request_key_conflict"


def test_cascade_excludes_exited_background_successor_without_false_block(trial_case):
    """A03 回归 1：已退出背景后道（exited_refs）排除出顺延图，不误报 422 cascade_blocked。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    for seq in (1, 2):
        case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) VALUES ('P1',?,'T1','Turning','internal',0,3600000000)", (seq,))
    settle_part_template(case.conn)
    record_template_births(case.conn, "B1")
    accepted = case.accept(key="cascade-exit-run-01", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 7, 0), solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    revise_template_hours(case.conn, "cascade-exit-rev-01", {2: {"unit_hours": 0.5}})
    sync_operations(case, "B1", "cascade-exit-sync-01")
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="cascade-exit-create")
    task_1, task_2 = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2)
    assert task_2["edit_context"]["can_change"] is False
    res = _post_change(case, draft, task_1, start="2026-09-09T12:00:00", cascade_downstream=True, key="cascade-exit-chg-01")
    moved = read_draft(case.conn, draft["draft_ref"])
    assert res["result"] == "committed" and res["data"]["cascaded_successor_count"] == 0, res
    assert _task_of(moved, "B1", 1)["start"] == "2026-09-09T12:00:00"
    assert _task_of(moved, "B1", 2)["start"] == task_2["start"] and moved["change_history"][-1]["cascaded"] == []


def test_cascade_blocks_protected_continuation_successor_by_actual_start(trial_case):
    """A03 回归 2：续占后道按 TrialRowFacts.start（first_actual_start）识别受挤并返回 422 cascade_blocked。"""
    case = trial_case
    batch_command(case, "B1", quantity=10)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=360000000 WHERE id=?", (case.op_id,))
    op_2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "cont-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))
    assert case.command("create", case.task(v1["version"], op_2), case.values(
        2, actual_start="2026-09-10T11:00:00", actual_end="2026-09-10T12:00:00",
        effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW).set_finish_estimate(
        _op_ref(case.conn, op_2), {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"}, request_key="cascade-cont-eta-01")["result"] == "committed"
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="cascade-cont-create")
    task_1, task_2 = _task_of(draft, "B1", 1), _task_of(draft, "B1", 2)
    assert (task_2["start"], task_2["end"]) == ("2026-09-10T12:00:00", "2026-09-10T15:00:00")
    with pytest.raises(WorkbenchCommandRejected) as exc:
        _post_change(case, draft, task_1, start="2026-09-10T10:30:00", cascade_downstream=True, key="cascade-cont-chg-01")
    assert exc.value.code == "cascade_blocked" and exc.value.status == 422
    assert "B1" in str(exc.value) and "第2道" in str(exc.value)
    assert _task_of(read_draft(case.conn, draft["draft_ref"]), "B1", 1)["start"] == task_1["start"]
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1


def test_unarranged_started_successor_enforces_precedence_and_blocks_cascade(trial_case):
    """R2-A02：未排已首开参与后道（报工+暂停+工序级缺料）纳入前后序与顺延拓扑。"""
    case = trial_case
    batch_command(case, "B1", quantity=2)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op_2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "unarr-v1", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    assert case.command("create", case.task(v1["version"], op_2), case.values(
        1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00",
        effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))["result"] == "committed"
    op2_ref, b1_ref = _op_ref(case.conn, op_2), case.ref("batch", "B1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 10, 0)).register_pause(
        op2_ref, {"reason": "待补料", "declared_operator": "班长"}, request_key="cascade-unarr-pause")["result"] == "committed"
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 2, "available_quantity": 0, "operation_ref": op2_ref, "arrivals": []}]}))
    accepted = case.accept(key="cascade-unarr-run", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"))
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "partial", run
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="cascade-unarr-create")
    task_1, = draft["tasks"]
    assert task_1["sequence"] == 1 and [u["operation_ref"] for u in draft["unplanned_operations"]] == [op2_ref]
    client = api(case)
    base_inp = {"task_ref": task_1["task_ref"], "machine_ref": task_1["machine_ref"], "operator_ref": task_1["operator_ref"], "start": "2026-09-09T11:00:00"}
    blk = client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": draft["write_context"]["write_token"], "request_key": "cascade-unarr-blk-01", "input": {**base_inp, "cascade_downstream": True}})
    assert blk.status_code == 422 and blk.get_json()["error"]["code"] == "cascade_blocked"
    assert _task_of(read_draft(case.conn, draft["draft_ref"]), "B1", 1)["start"] == task_1["start"]
    assert case.conn.execute("SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0] == 1
    chg = client.post(f"{BASE}/drafts/{draft['draft_ref']}/change", json={"write_token": draft["write_context"]["write_token"], "request_key": "cascade-unarr-chg-01", "input": {**base_inp, "cascade_downstream": False}})
    assert chg.status_code == 200, chg.get_json()
    changed = client.get(f"{BASE}/drafts/{draft['draft_ref']}").get_json()["data"]
    prec = [i for i in changed["validation"]["issues"] if i["code"] == "precedence_violation"]
    assert len(prec) == 1 and prec[0]["severity"] == "blocker" and prec[0]["batch_id"] == "B1" and prec[0]["related_task_ref"] == task_1["task_ref"] and prec[0]["operation_ref"] == op2_ref
    sv = client.post(f"{BASE}/drafts/{draft['draft_ref']}/save", json={"write_token": changed["write_context"]["write_token"], "request_key": "cascade-unarr-save-01", "input": {"name": "Unarranged started"}})
    assert sv.status_code == 200, sv.get_json()
    saved = client.get(f"{BASE}/scenarios/{sv.get_json()['data']['scenario_ref']}").get_json()["data"]
    assert any(i["code"] == "precedence_violation" and i["batch_id"] == "B1" and i["operation_ref"] == op2_ref for i in saved["validation"]["issues"])
    kw = dict(integration_enabled=True, context_factory=issue_write_context, context_admitter=admit_write_context, clock=lambda: NOW)
    sa_prev = WorkbenchTrialSaveAndAdoptService(case.conn, **kw).preview_save_and_adopt(draft["draft_ref"], expected_revision=2)
    ad_prev = WorkbenchTrialAdoptionService(case.conn, **kw).preview(saved["scenario_ref"])
    assert sa_prev["validation"]["can_adopt"] is False and any(i["code"] == "precedence_violation" and i["operation_ref"] == op2_ref for i in sa_prev["validation"]["issues"])
    assert ad_prev["validation"]["can_adopt"] is False and any(i["code"] == "precedence_violation" and i["operation_ref"] == op2_ref for i in ad_prev["validation"]["issues"])


def test_split_piece_unarranged_started_preserves_distinct_conflicts_and_cascade_labels(trial_case, monkeypatch):
    """R8-A4：同批同序同工种 A/B 两分件无槽已开工，草稿/保存/双预检/两条 409 提交守卫均保留 2 条带 operation_ref 与分件
    文案冲突；同步覆盖无槽与有槽分件顺延拒绝文案及 predecessor_missing 新文案。R12 Non-A #8：两件共享的缺料未排第 2 道每次前序拓扑只读一次执行投影。"""
    case = trial_case
    batch_command(case, "B1", quantity=1)
    case.batch("B2", quantity=2)
    case.operation("B2", seq=1, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 2)
    op_c2 = case.operation("B2", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_a3 = case.operation("B2", seq=3, piece_id="A", op_code="B2-A", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op_b3 = case.operation("B2", seq=3, piece_id="B", op_code="B2-B", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    _, v1 = _run_and_adopt(case, "piece-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    op_c2_ref, op_a3_ref, op_b3_ref, b2_ref = _op_ref(case.conn, op_c2), _op_ref(case.conn, op_a3), _op_ref(case.conn, op_b3), case.ref("batch", "B2")
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 15, 0))

    for op_id, m_id, o_id in ((op_a3, "M2", "O2"), (op_b3, "M3", "O3")):
        assert case.command("create", case.task(v1["version"], op_id), case.values(
            0, actual_start="2026-09-09T14:00:00", actual_end="2026-09-09T15:00:00",
            effective_processing_hours=0.5, actual_machine_ref=case.ref("machine", m_id), actual_operator_ref=case.ref("operator", o_id)))["result"] == "committed"

    slot_draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="piece-r8a4-slot-draft")
    with pytest.raises(WorkbenchCommandRejected) as slot_exc:
        _post_change(case, slot_draft, _task_of(slot_draft, "B2", 2), start="2026-09-09T14:30:00", cascade_downstream=True, key="piece-r8a4-slot-casc")
    assert (slot_exc.value.code, slot_exc.value.status) == ("cascade_blocked", 422) and "分件 A" in str(slot_exc.value)

    for ref, tag in ((op_a3_ref, "a"), (op_b3_ref, "b")):
        assert progress.register_pause(ref, {"reason": "待料让机", "declared_operator": "班长"}, request_key=f"piece-r8a4-pause-{tag}")["result"] == "committed"

    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [], "rows": [
                {"row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 2, "available_quantity": 0, "operation_ref": op_c2_ref, "arrivals": []}
            ]}))

    acc = case.accept(key="piece-r8a4-stage-run", settings=case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-25", material_strategy="stage"))
    stage_run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(acc["run_ref"], admit_claim=nullcontext(True))
    assert stage_run["state"] == "partial", stage_run
    spies, topology = [], trial_validation.draft_predecessor_topology

    def spied_topology(origin, rows, trial_rows, reported, **kwargs):
        spies.append(MagicMock(**{"__getitem__.side_effect": reported.__getitem__}))
        return topology(origin, rows, trial_rows, spies[-1], **kwargs)

    monkeypatch.setattr(trial_validation, "draft_predecessor_topology", spied_topology)
    draft = create(case, {"base": {"candidate_ref": stage_run["candidates"][0]["candidate_ref"]}}, key="piece-r8a4-stage-draft")

    with pytest.raises(WorkbenchCommandRejected) as unarr_exc:
        _post_change(case, draft, _task_of(draft, "B2", 1), start="2026-09-09T14:30:00", cascade_downstream=True, key="piece-r8a4-unarr-casc")
    assert (unarr_exc.value.code, unarr_exc.value.status) == ("cascade_blocked", 422) and "分件 A" in str(unarr_exc.value)

    moved = _moved(case, draft, _task_of(draft, "B2", 1), start="2026-09-09T14:30:00", cascade_downstream=False, key="piece-r8a4-move-01")

    def _assert_two_piece_conflicts(rows, *, related_ref):
        for code, need_rel in (("precedence_violation", True), ("predecessor_missing", False)):
            matched = [i for i in rows if i["code"] == code]
            assert len(matched) == 2, (code, rows)
            by_op = {i["operation_ref"]: i for i in matched}
            assert set(by_op) == {op_a3_ref, op_b3_ref}
            for ref, piece in ((op_a3_ref, "A"), (op_b3_ref, "B")):
                row = by_op[ref]
                assert row["batch_id"] == "B2" and f"分件 {piece}" in row["message"] and "op_id" not in row
                if need_rel:
                    assert row["related_task_ref"] == related_ref
                else:
                    assert "请把前一道工序也放进草稿" not in row["message"] and "重新建立试调" in row["message"]

    # ``moved`` 就是写后读的草稿视图：实时核对与上次写入时存下的核对都带两件各自的冲突。
    draft_c1_ref = _task_of(moved, "B2", 1)["task_ref"]
    _assert_two_piece_conflicts(moved["validation"]["issues"], related_ref=draft_c1_ref)
    _assert_two_piece_conflicts(moved["validation_at_last_write"]["issues"], related_ref=draft_c1_ref)

    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"], {"name": "Blocked split"}, moved["write_context"]["write_token"], "piece-r8a4-save-blk"
    ))
    sc_c1_ref = _task_of(saved, "B2", 1)["task_ref"]
    _assert_two_piece_conflicts(saved["validation"]["issues"], related_ref=sc_c1_ref)

    ad_client = adoption_api(case)

    sa_prev = ad_client.post(f"{BASE}/drafts/{draft['draft_ref']}/save-and-adopt-preview", json={"expected_revision": moved["revision"]}).get_json()["data"]
    ad_prev = ad_client.post(f"{BASE}/scenarios/{saved['scenario_ref']}/adopt-preview", json={}).get_json()["data"]
    assert sa_prev["validation"]["can_adopt"] is False and ad_prev["validation"]["can_adopt"] is False
    for bucket in (sa_prev["validation"]["issues"], sa_prev["write_context"]["blocked_reasons"]):
        _assert_two_piece_conflicts(bucket, related_ref=draft_c1_ref)
    for bucket in (ad_prev["validation"]["issues"], ad_prev["write_context"]["blocked_reasons"]):
        _assert_two_piece_conflicts(bucket, related_ref=sc_c1_ref)

    with pytest.raises(TrialAdoptionBlocked) as sa_err:
        _preview_save_and_adopt(case.conn, draft["draft_ref"], clock=lambda: NOW, expected_revision=moved["revision"])
    assert sa_err.value.status == 409
    _assert_two_piece_conflicts(sa_err.value.conflicts, related_ref=draft_c1_ref)

    with pytest.raises(TrialAdoptionBlocked) as ad_err:
        validate_trial_adoption(case.conn, saved["scenario_ref"], clock=lambda: NOW)
    assert ad_err.value.status == 409
    _assert_two_piece_conflicts(ad_err.value.conflicts, related_ref=sc_c1_ref)
    assert {tuple(call.args[0] for call in spy.__getitem__.call_args_list) for spy in spies} == {(op_c2_ref,)}


def test_split_pieces_sharing_predecessors_cascade_by_the_draft_rows_alone(trial_case, monkeypatch):
    """真实分件批（第 10 道分出三件各两道，再合到第 40 道）全有槽：草稿 GET 与顺延都不构全源前序图，三件首道从第 10 道新完工起顺延，合流后道接在三件末道之后。"""
    case = trial_case
    ops = piece_layout(case)
    _, v1 = _run_and_adopt(case, "split-shared", "B1", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7, 0))
    graph_builds, build_graph = [], trial_validation.source_predecessors
    monkeypatch.setattr(trial_validation, "source_predecessors", lambda origin: graph_builds.append(origin) or build_graph(origin))
    draft = read_draft(case.conn, create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="split-shared-draft")["draft_ref"])
    first = _task_of(draft, "B1", 10)
    pushed = _moved(case, draft, first, start="2026-09-09T10:00:00", cascade_downstream=True, key="split-shared-push")
    tasks = {(task["piece_id"], task["sequence"]): task for task in pushed["tasks"]}
    assert graph_builds == [] and pushed["validation"]["constraints_status"] == "valid", pushed["validation"]
    assert {tasks[piece, 20]["start"] for piece in ("item-A", "item-B", "item-C")} == {tasks[None, 10]["end"]}
    assert tasks[None, 40]["start"] == max(tasks[piece, 30]["end"] for piece in ("item-A", "item-B", "item-C"))
    assert len(ops) == len(tasks) and len(pushed["change_history"][-1]["cascaded"]) == len(tasks) - 1


def test_cascade_downstream_advances_paused_successor_to_pause_release_at(trial_case):
    """前道顺延完工落在后道有效暂停工序 [原计划开工, pause_release_at) 之间时，勾选顺延后道自动并入 pause_release_at
    并求首个合法班段，不误报 cascade_blocked / before_execution_release；手动直接把暂停工序拖早于 pause_release_at 仍返 422。"""
    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    # v1: seq1 为 08:00-09:30（3 件 × 0.5h = 1.5h），seq2 为 09:30-13:30（3 件 × 1h = 3h）。
    # 现场给 seq2 在 11:00-12:00 报工 1 件并在 15:00 登记暂停让机 -> first_actual_start=11:00, pause_release_at=15:00, 余段 2 件（2h）。
    _, v1 = _run_and_adopt(case, "pause-casc-v1", "B1", start_date="2026-09-10", evaluated_at=datetime(2026, 9, 10, 7, 0))

    rep = case.command(
        "create",
        case.task(v1["version"], op2),
        case.values(
            1,
            actual_start="2026-09-10T11:00:00",
            actual_end="2026-09-10T12:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 15, 0))
    assert progress.register_pause(
        _op_ref(case.conn, op2),
        {"reason": "后道让机", "declared_operator": "班长"},
        request_key="pause-casc-reg-01",
    )["result"] == "committed"

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="pause-casc-draft-01")
    seq1 = _task_of(draft, "B1", 1)
    seq2 = _task_of(draft, "B1", 2)
    assert seq2["start"] == "2026-09-10T09:30:00"
    assert seq2["edit_context"]["pause_constraint"] == {
        "paused_at": "2026-09-10T15:00:00",
        "reason": "后道让机",
        "pause_release_at": "2026-09-10T15:00:00",
        "slot_quantity": 2,
    }

    # 手动直接把暂停工序 seq2 拖早于 pause_release_at（14:00 < 15:00）仍被 422 before_execution_release 拦截。
    with pytest.raises(WorkbenchCommandRejected) as direct_err:
        _post_change(case, draft, seq2, start="2026-09-10T14:00:00", cascade_downstream=False, key="pause-casc-early-01")
    assert (direct_err.value.code, direct_err.value.status) == ("before_execution_release", 422)

    # 拖动前道 seq1 到 09:30-11:00（完工 11:00 落在 [09:30, 15:00) 之间），勾选顺延后道：
    # 后道 seq2 自动并入 pause_release_at=15:00（下午班至 16:00 计 1h + 次日 08:00-09:00 计 1h），不报 cascade_blocked 且整单 valid！
    pushed = _post_change(case, draft, seq1, start="2026-09-10T09:30:00", cascade_downstream=True, key="pause-casc-push-01")
    assert pushed["result"] == "committed", pushed
    pushed_data = read_draft(case.conn, draft["draft_ref"])
    assert pushed_data["validation"]["constraints_status"] == "valid", pushed_data["validation"]
    moved_seq1 = _task_of(pushed_data, "B1", 1)
    moved_seq2 = _task_of(pushed_data, "B1", 2)
    assert (moved_seq1["start"], moved_seq1["end"]) == ("2026-09-10T09:30:00", "2026-09-10T11:00:00")
    assert (moved_seq2["start"], moved_seq2["end"]) == ("2026-09-10T15:00:00", "2026-09-11T09:00:00")
    assert len(pushed_data["change_history"][-1]["cascaded"]) == 1
