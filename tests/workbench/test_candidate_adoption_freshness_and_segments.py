"""Batch 5 Wave 1 cand regressions: candidate segments, WIP adoption checks, slow-path freshness, frozen labels, preflight tokens."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from typing import Iterator, List

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.production_capture import (
    SCOPED_ARCHIVE_TABLES,
    ProductionFactsCapture,
    resolve_active_scope,
)
from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
from core.services.workbench.run.decision_changeovers import DecisionChangeovers
from core.services.workbench.run.decision_source import DecisionSource
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, post, withdraw_batch
from tests.workbench.compute_business_support import pin
from tests.workbench.resource_entity_support import run_resource
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.trial_support import batch_command
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token


def _op_ref(conn, op_id: int) -> str:
    row = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()
    assert row is not None
    return str(row["ref"])


def _set_finish_estimate(conn, operation_ref: str, estimated_finish_at: str, *, at: datetime, key: str) -> None:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: at, actor_provider=lambda: "local-os-user"
    ).set_finish_estimate(
        operation_ref,
        {"estimated_finish_at": estimated_finish_at, "declared_operator": "班长"},
        request_key=key,
    )
    assert result["result"] == "committed", result


def _register_pause(conn, operation_ref: str, *, at: datetime, key: str, reason: str = "让急单") -> str:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: at, actor_provider=lambda: "local-os-user"
    ).register_pause(
        operation_ref,
        {"reason": reason, "declared_operator": "调度员"},
        request_key=key,
    )
    assert result["result"] == "committed", result
    return result["data"]["pause_ref"]


def _set_operator_machines(conn, operator_ref: str, permissions) -> None:
    svc = WorkbenchOperatorMachinePermissions(conn)
    preview_doc = svc.preview(operator_ref, permissions)
    with TransactionManager(conn).transaction(begin_immediate=True):
        svc.confirm(preview_doc)


def _accept_and_compute(case, settings, *, now: datetime, key: str):
    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day=now.date().isoformat(), evaluated_at=now
    )
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result is not None and result["state"] == "complete" and result["candidates"], result
    return accepted["run_ref"], result["candidates"][0]["candidate_ref"]


def _adopt_run(case, settings, *, now: datetime, key: str) -> int:
    _, cand_ref = _accept_and_compute(case, settings, now=now, key=f"{key}-run-0001")
    checked = adoption_service(case.conn).preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = adoption_service(case.conn).adopt(
        cand_ref, checked["write_context"]["write_token"], f"{key}-adopt-01", INTENT
    )
    assert adopted["result"] == "committed"
    return adopted["data"]["official_plan"]["version"]


def _report_ref_and_revision(conn, op_id: int):
    row = conn.execute(
        """SELECT r.report_ref, r.current_revision_ref
           FROM WorkbenchProductionReports r
           JOIN WorkbenchPlanSourceRefs psr ON psr.ref = r.operation_ref
           WHERE psr.active = 1 AND psr.source_key = ? AND r.voided = 0
           ORDER BY r.recorded_at DESC LIMIT 1""",
        (str(op_id),),
    ).fetchone()
    assert row is not None
    return row["report_ref"], row["current_revision_ref"]


def test_wip_continuation_lunch_gap_candidate_segments_changeovers_and_adoption(candidate_case):
    """T1-3/T1-4 候选侧：续占工序同时给出历史实占段与计划尾段，午休插单产生 2 次换型且采用通过。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.executescript(
        """
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2');
        """
    )
    case.batch("B2", quantity=1)
    case.operation("B2", seq=1, op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="cand-wip-v1")
    task_ref, op1_ref = case.task(v1, case.op_id), _op_ref(case.conn, case.op_id)
    case.command("create", task_ref, {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T12:00:00",
        "completed_quantity": 50, "effective_processing_hours": 4.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    case.command("create", task_ref, {
        "actual_start": "2026-09-09T13:00:00",
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 13, 10), key="cand-wip-eta-00000001"
    )

    run_ref, cand_ref = _accept_and_compute(
        case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 13, 30), key="cand-wip-run-00000001",
    )
    source = DecisionSource(CandidateStore(case.conn), run_ref)
    occ_rows, _, actual_refs = source.occupancy(cand_ref)
    op1_occ = [row for row in occ_rows if row["operation_ref"] == op1_ref]
    assert len(op1_occ) == 2
    assert {(row["start"], row["end"], (row["row_ref"], row["segment_index"]) in actual_refs) for row in op1_occ} == {
        ("2026-09-09T08:00:00", "2026-09-09T12:00:00", True),
        ("2026-09-09T13:00:00", "2026-09-09T17:00:00", False),
    }
    assert DecisionChangeovers(source).public_summary()["after"]["type_changeover_count"]["value"] == 2
    checked = adoption_service(case.conn).preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    assert adoption_service(case.conn).adopt(
        cand_ref, checked["write_context"]["write_token"], "cand-wip-adopt-v2-0001", INTENT
    )["result"] == "committed"


def test_paused_open_segment_candidate_segments_22h_adoption(candidate_case):
    """T1-3/T1-4 候选侧：100 件报 60 件 + 10:00 开工 12:00 暂停，历史段 10-12 与 22h 余段并存且采用不自撞。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="cand-pause-v1")
    task_ref, op1_ref = case.task(v1, case.op_id), _op_ref(case.conn, case.op_id)
    case.command("create", task_ref, {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T10:00:00",
        "completed_quantity": 60, "effective_processing_hours": 2.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    case.command("create", task_ref, {
        "actual_start": "2026-09-09T10:00:00", "completed_quantity": 0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _register_pause(case.conn, op1_ref, at=datetime(2026, 9, 9, 12, 0), key="cand-pause-create-0001")

    run_ref, cand_ref = _accept_and_compute(
        case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 12, 5), key="cand-pause-run-0000001",
    )
    source = DecisionSource(CandidateStore(case.conn), run_ref)
    occ_rows, _, actual_refs = source.occupancy(cand_ref)
    op1_occ = [row for row in occ_rows if row["operation_ref"] == op1_ref]
    actual_spans = {(r["start"], r["end"]) for r in op1_occ if (r["row_ref"], r["segment_index"]) in actual_refs}
    planned_spans = [(r["start"], r["end"]) for r in op1_occ if (r["row_ref"], r["segment_index"]) not in actual_refs]
    assert actual_spans == {
        ("2026-09-09T08:00:00", "2026-09-09T10:00:00"),
        ("2026-09-09T10:00:00", "2026-09-09T12:00:00"),
    }
    assert planned_spans == [("2026-09-09T12:00:00", "2026-09-11T14:00:00")]
    checked = adoption_service(case.conn).preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    assert adoption_service(case.conn).adopt(
        cand_ref, checked["write_context"]["write_token"], "cand-pause-adopt-v2-01", INTENT
    )["result"] == "committed"


def test_wip_continuation_temporary_cover_passes_and_downtime_blocks(candidate_case):
    """T1-4/T1-9：临时顶班人员（无设备操作授权）在制续占采用放行；续占尾段撞设备停机时采用拦截。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.executescript(
        """
        INSERT INTO Operators(operator_id,name) VALUES ('O_TEMP','Temp Cover');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O_TEMP','T1');
        """
    )
    case.operation("B1", seq=2, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 10)
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="temp-cover-v1")
    task_ref, op1_ref = case.task(v1, case.op_id), _op_ref(case.conn, case.op_id)
    case.command("create", task_ref, {
        "actual_start": "2026-09-09T13:00:00",
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O_TEMP"),
        "temporary_cover": True,
    })
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 13, 10), key="temp-cover-eta-000001"
    )

    _, cand_ref = _accept_and_compute(
        case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 13, 30), key="temp-cover-run-000001",
    )
    ok_preview = adoption_service(case.conn).preview(cand_ref)
    assert ok_preview["validation"]["can_adopt"] is True, ok_preview

    case.conn.execute(
        """INSERT INTO MachineDowntimes(
               machine_id, scope_type, start_time, end_time, start_us, end_us, reason_code, status
           ) VALUES ('M1', 'machine', '2026-09-09T14:00:00', '2026-09-09T15:00:00', ?, ?, 'breakdown', 'active')""",
        (datetime_to_us(datetime(2026, 9, 9, 14, 0)), datetime_to_us(datetime(2026, 9, 9, 15, 0))),
    )
    case.conn.commit()
    blocked = adoption_service(case.conn).preview(cand_ref)
    assert blocked["validation"]["can_adopt"] is False
    assert blocked["validation"]["issues"][0]["code"] == "candidate_calendar_duration_conflict"


def test_candidate_adoption_slow_path_non_work_edits_pass_and_freeze_generation_labels(candidate_case):
    """T5-3 & 第六节第 1 项：受理后改批次/报工备注、改设备/人员/工种/零件名，采用通过且新正式版一律用生成归档名。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET part_name='旧零件名' WHERE batch_id='B1'")
    case.operation("B1", seq=2, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="label-v1")
    case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 3, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _, cand_ref = _accept_and_compute(
        case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 10, 0), key="label-run-0000000002",
    )

    report_ref, rev_ref = _report_ref_and_revision(case.conn, case.op_id)
    assert case.command(
        "correct", report_ref, {"original_revision_ref": rev_ref, "reason": "补备注", "remark": "只改了报工备注"}
    )["result"] == "committed"
    case.conn.executescript(
        """
        UPDATE Batches SET remark='新批次备注', part_name='新零件名' WHERE batch_id='B1';
        UPDATE Parts SET part_name='新零件名' WHERE part_no='P1';
        UPDATE Machines SET name='新设备名' WHERE machine_id='M1';
        UPDATE Operators SET name='新人员名' WHERE operator_id='O1';
        UPDATE OpTypes SET name='新工种名' WHERE op_type_id='T1';
        UPDATE BatchOperations SET op_type_name='新工种名' WHERE batch_id='B1';
        """
    )
    case.conn.commit()

    checked = adoption_service(case.conn).preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = adoption_service(case.conn).adopt(
        cand_ref, checked["write_context"]["write_token"], "label-adopt-v2-000001", INTENT
    )
    assert adopted["result"] == "committed"
    v2 = adopted["data"]["official_plan"]["version"]
    sched_row = case.conn.execute(
        "SELECT machine_label, operator_label, op_type_label, op_type_name FROM Schedule WHERE version=? AND op_id=?",
        (v2, case.op_id),
    ).fetchone()
    assert dict(sched_row) == {
        "machine_label": "Original lathe", "operator_label": "Original operator",
        "op_type_label": "Turning", "op_type_name": "Turning",
    }
    head_row = case.conn.execute(
        "SELECT part_name FROM ScheduleVersionBatches WHERE version=? AND batch_id='B1'", (v2,)
    ).fetchone()
    assert head_row["part_name"] == "旧零件名"
    graph = json.loads(case.conn.execute("SELECT gantt_graph_json FROM ScheduleHistory WHERE version=?", (v2,)).fetchone()[0])
    seg = next(node["segments"][0] for node in graph["nodes"] if node.get("segments"))
    assert seg["machine_label"] == "Original lathe" and seg["operator_label"] == "Original operator"


@pytest.mark.parametrize("mutation", ["unit_hours", "quantity", "pinned", "withdrawn", "recreated_machine"])
def test_candidate_adoption_slow_path_rejects_work_scope_changes_as_snapshot_stale(candidate_case, mutation):
    """T5 测试第 2 条：受理后经公开入口改工时、数量、钉死、撤出，或副机解除引用后公开删建同号设备，均返回 snapshot_stale。
    改工时、改数量两例不先采用 v1：正式计划里的批次结构冻结，公开维护改不了它们。"""
    case = candidate_case
    if mutation not in ("unit_hours", "quantity"):
        _adopt_run(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                   now=datetime(2026, 9, 9, 8, 0), key=f"stale-{mutation}-v1")
    if mutation == "recreated_machine":
        # 副机 M2 仅服务尚未采用候选自动分配的 B2（无正式计划/工艺/停机/报工引用），经公开解绑→公开删除→公开同号重建验证永久编号变化。
        t2_ref = run_resource(case.conn, "op_type", "create", {"business_code": "T2", "label": "Aux Op", "fields": {}})["data"]["entity_ref"]
        old_m2_ref = run_resource(
            case.conn, "machine", "create",
            {"business_code": "M2", "label": "Aux Lathe", "fields": {}, "relationships": {"op_type_refs": [t2_ref]}},
        )["data"]["entity_ref"]
        o2_ref = run_resource(
            case.conn, "operator", "create",
            {"business_code": "O2", "label": "Aux Op", "fields": {}, "relationships": {"skill_refs": [t2_ref]}},
        )["data"]["entity_ref"]
        _set_operator_machines(case.conn, o2_ref, [{"machine_ref": old_m2_ref, "skill_level": "normal", "is_primary": "yes"}])
        case.batch("B2", quantity=1)
        b2_op = case.operation(
            "B2", seq=1, op_type_id="T2", op_type_name="Aux Op", machine_id=None, operator_id=None, unit_us=HOUR_US
        )
        case.conn.commit()
        _, cand_ref = _accept_and_compute(
            case, case.settings(
                "B1", "B2", start_date="2026-09-09", end_date="2026-09-20", missing_resource_policy="auto_assign"
            ),
            now=datetime(2026, 9, 9, 10, 0), key=f"stale-run-0000-{mutation}",
        )
        assigned = case.conn.execute(
            "SELECT machine_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?",
            (cand_ref, b2_op),
        ).fetchone()
        assert assigned is not None and assigned["machine_id"] == "M2"
        _set_operator_machines(case.conn, o2_ref, [])
        run_resource(case.conn, "machine", "delete", {}, code="M2")
        new_m2_ref = run_resource(
            case.conn, "machine", "create",
            {"business_code": "M2", "label": "Aux Lathe", "fields": {}, "relationships": {"op_type_refs": [t2_ref]}},
        )["data"]["entity_ref"]
        assert new_m2_ref != old_m2_ref
        _set_operator_machines(case.conn, o2_ref, [{"machine_ref": new_m2_ref, "skill_level": "normal", "is_primary": "yes"}])
    else:
        _, cand_ref = _accept_and_compute(
            case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
            now=datetime(2026, 9, 9, 10, 0), key=f"stale-run-0000-{mutation}",
        )
        if mutation == "unit_hours":
            response = post(batch_route_client(case.conn), "operation_update",
                            {"operation_ref": _op_ref(case.conn, case.op_id), "fields": {"unit_hours": 1.25}},
                            key="stale-unit-hours-0001", ref=case.ref("batch", "B1"))
            assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
        elif mutation == "quantity":
            batch_command(case, "B1", quantity=4)
        elif mutation == "pinned":
            pin(case, "B1", key="stale-pinned")
        elif mutation == "withdrawn":
            withdraw_batch(case.conn, "B1")

    with pytest.raises(WorkbenchCommandRejected) as exc:
        adoption_service(case.conn).preview(cand_ref)
    assert exc.value.code == "snapshot_stale"


def test_candidate_adoption_slow_path_outside_closed_out_report_overlap_and_remark(candidate_case):
    """T5 测试第 3 条：外批历史报工只改备注不拦；更正到与候选同机同时段被重叠复核拦下。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.batch("B2", quantity=1)
    case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="outside-v1")
    case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 3, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _adopt_run(case, case.settings("B2", start_date="2026-09-10", end_date="2026-09-20"),
               now=datetime(2026, 9, 10, 8, 0), key="outside-v2")

    _, cand_ref = _accept_and_compute(
        case, case.settings("B2", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 10, 0), key="outside-run-00000003",
    )

    # 1) 外批 B1 已结案，只改报工备注 → 采用预检通过。
    report_ref, rev_ref = _report_ref_and_revision(case.conn, case.op_id)
    case.command("correct", report_ref, {"original_revision_ref": rev_ref, "reason": "补备注", "remark": "外批备注更新"})
    ok_preview = adoption_service(case.conn).preview(cand_ref)
    assert ok_preview["validation"]["can_adopt"] is True, ok_preview

    # 2) 在 T2-1 自动带入底盘下，v3 同底盘的 B3 自动进入候选有效范围；受理后 B3 报完工令处置语义变化 → 慢路拦截。
    case.batch("B3", quantity=1)
    b3_op = case.operation("B3", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()
    v3 = _adopt_run(case, case.settings("B2", "B3", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="outside-v3")
    _, cand_b2 = _accept_and_compute(
        case, case.settings("B2", start_date="2026-09-09", end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 8, 5), key="outside-run-00000004",
    )
    case.command("create", case.task(v3, b3_op), {
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T10:00:00",
        "completed_quantity": 1, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    blocked = adoption_service(case.conn).preview(cand_b2)
    assert blocked["validation"]["can_adopt"] is False
    assert blocked["validation"]["issues"][0]["code"] == "candidate_disposition_mismatch"


def test_outside_actual_before_run_start_blocks_preflight_and_matches_fast_and_slow_adoption(
    candidate_case, monkeypatch
):
    """Cluster 1 三段实证：
    ① 9 日 14-15 点范围外实绩 + 13-17 点续占 + 10 日起排在预检/受理即阻断、无新正式版；
    ② 同时段不同资源的合法安排真实走快路采用成功，且受理归档冻结了起日前外批永久编号与报工；
    ③ 合法候选生成后，非工作改备注走慢路以同一 occupancy_since 重读起日前范围外实占，公开报工更正制造冲突后慢路拒绝。
    """
    from core.services.workbench.run import candidate_adoption_storage as adoption_storage

    case = candidate_case
    case.conn.executescript(
        """
        UPDATE WorkbenchCalendarDefaults SET periods_json='[{"start":"08:00","end":"18:00","day_offset":0}]' WHERE singleton=1;
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
        """
    )
    case.batch("B2", quantity=10)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.operation("B2", seq=2, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 10)
    case.conn.commit()

    v1 = _adopt_run(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="lower-v1")
    # B1 先在 09-09 14:00-15:00 于 M1/O1 报完工结案，随后采纳只含 B2 的 v2（09-10 起日），使 B1 退出底盘成为起日前范围外实占。
    case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T14:00:00", "actual_end": "2026-09-09T15:00:00",
        "completed_quantity": 3, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    v2 = _adopt_run(case, case.settings("B2", start_date="2026-09-10", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 15, 10), key="lower-v2")
    b1_ref, b2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)
    case.command("create", case.task(v2, b2_op), {
        "actual_start": "2026-09-09T13:00:00",
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _set_finish_estimate(
        case.conn, b2_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 15, 20), key="lower-bound-eta-00001"
    )

    now = datetime(2026, 9, 9, 15, 30)
    run_settings = case.settings("B2", start_date="2026-09-10", end_date="2026-09-20")

    # ① 预检与受理预览在源头即阻断，无新正式版写入；对同一真实预检事实走生产归档编解码后仍报同一工序/人机/时段重叠。
    prepared = PreflightService(case.conn).evaluate_input(
        run_settings, material_day="2026-09-09", evaluated_at=now
    )
    overlap_blockers = [
        item for item in prepared.blockers if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(overlap_blockers) == 1, prepared.blockers
    assert overlap_blockers[0]["operation_ref"] == b2_ref
    assert b1_ref in prepared.execution_projections.by_ref

    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev_blocked = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev_blocked["write_context"]["capabilities"]["scheduling.run"] is False
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v2

    # ② 同时段不同资源的合法安排：经公开更正将 B2 迁到 M2/O2（与仍在 M1/O1 14-15 的外批 B1 资源不同）
    #    → 预检通过，受理归档冻结起日前外批 B1 永久身份与报工，修订全等真实走快路采用成功写出 v3。
    b2_report_ref, b2_rev_ref = _report_ref_and_revision(case.conn, b2_op)
    assert case.command("correct", b2_report_ref, {
        "original_revision_ref": b2_rev_ref,
        "reason": "现场改在 M2/O2 加工",
        "actual_machine_ref": case.ref("machine", "M2"),
        "actual_operator_ref": case.ref("operator", "O2"),
    })["result"] == "committed"

    run_ref, cand_ref = _accept_and_compute(case, run_settings, now=now, key="lower-bound-ok-run-001")
    job_row = case.conn.execute(
        "SELECT conditions_archive_json, execution_json FROM WorkbenchRunJobs WHERE run_ref=?",
        (run_ref,),
    ).fetchone()
    archived_payload = json.loads(job_row["conditions_archive_json"])
    psr_cols = archived_payload["columns"]["WorkbenchPlanSourceRefs"]
    archived_op_refs = {r[psr_cols.index("ref")] for r in archived_payload["tables"]["WorkbenchPlanSourceRefs"]}
    exec_op_refs = {item["operation_ref"] for item in json.loads(job_row["execution_json"])}
    assert b1_ref in archived_op_refs
    assert b1_ref in exec_op_refs

    # 修订全等真实走快路（不进入 same_work_scope）预览并正式采用写出 v3。
    orig_same_scope = adoption_storage.same_work_scope
    monkeypatch.setattr(
        adoption_storage,
        "same_work_scope",
        lambda *_args, **_kwargs: pytest.fail("快路修订全等时不应回退到慢路 same_work_scope"),
    )
    fast_preview = adoption_service(case.conn).preview(cand_ref)
    assert fast_preview["validation"]["can_adopt"] is True, fast_preview
    fast_adopted = adoption_service(case.conn).adopt(
        cand_ref, fast_preview["write_context"]["write_token"], "lower-bound-fast-adopt-01", INTENT
    )
    assert fast_adopted["result"] == "committed"
    v3 = fast_adopted["data"]["official_plan"]["version"]
    assert v3 == v2 + 1
    monkeypatch.setattr(adoption_storage, "same_work_scope", orig_same_scope)

    # ③ 慢路实证：带同底盘未结案批次 B3 生成合法候选后，
    #    a) 非工作改备注触发慢路，确认慢路以同一 occupancy_since=09-09 13:00 重读起日前外批 B1 并放行；
    #    b) 经公开报工更正将 B3-1 挪到 M2/O2 14-15 与 B2 续占尾段重叠，慢路精准拒绝且不写出新版本。
    case.batch("B3", quantity=3)
    b3_op1 = case.operation("B3", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 4)
    case.operation("B3", seq=2, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 4)
    case.conn.commit()
    v4 = _adopt_run(case, case.settings("B2", "B3", start_date="2026-09-10", end_date="2026-09-20"),
                    now=now, key="lower-v4-b3")
    assert case.command("create", case.task(v4, b3_op1), {
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T10:00:00",
        "completed_quantity": 3, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    _, cand_slow = _accept_and_compute(
        case, case.settings("B2", "B3", start_date="2026-09-10", end_date="2026-09-20"),
        now=now, key="lower-bound-slow-run-03",
    )
    seen_since = []
    orig_reported_since = adoption_storage.reported_since

    def track_reported_since(ledger, since, *, exclude_refs, scene):
        seen_since.append(since)
        return orig_reported_since(ledger, since, exclude_refs=exclude_refs, scene=scene)

    monkeypatch.setattr(adoption_storage, "reported_since", track_reported_since)
    case.conn.execute("UPDATE Batches SET remark='触发慢路下界验证' WHERE batch_id='B2'")
    case.conn.commit()
    slow_ok = adoption_service(case.conn).preview(cand_slow)
    assert slow_ok["validation"]["can_adopt"] is True, slow_ok
    assert seen_since == ["2026-09-09T13:00:00"]

    b3_report_ref, b3_rev_ref = _report_ref_and_revision(case.conn, b3_op1)
    assert case.command("correct", b3_report_ref, {
        "original_revision_ref": b3_rev_ref,
        "reason": "现场复核 B3-1 实际在 14-15 占用了 M2/O2",
        "actual_start": "2026-09-09T14:00:00",
        "actual_end": "2026-09-09T15:00:00",
        "actual_machine_ref": case.ref("machine", "M2"),
        "actual_operator_ref": case.ref("operator", "O2"),
    })["result"] == "committed"
    slow_blocked = adoption_service(case.conn).preview(cand_slow)
    assert slow_blocked["validation"]["can_adopt"] is False
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == v4


def test_preflight_token_remark_edit_admitted_and_semantic_or_pin_change_stale(candidate_case):
    """T5-4 & Cluster 4：检查后只改备注与设备名照常受理；钉死/解钉或停用设备均返回 409 snapshot_stale。"""
    case = candidate_case
    now = datetime(2026, 9, 10, 12, 0)
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    svc = run_service(case.conn, clock=lambda: now)

    # 先采纳 v1 使 B1 存在底盘原预约，随后测试未钉死→钉死→解钉对预检令牌的影响。
    _adopt_run(case, settings, now=datetime(2026, 9, 9, 8, 0), key="pf-token-base-v1")

    prepared = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-10", evaluated_at=now)
    assert project_preflight_public_data(prepared)["tasks"][0]["held"] is None
    input_ref = issue_preflight_input_token(prepared)[0]
    case.conn.execute("UPDATE Batches SET remark='检查后只改备注' WHERE batch_id='B1'")
    case.conn.execute("UPDATE Machines SET name='检查后改名设备' WHERE machine_id='M1'")
    case.conn.commit()

    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    assert svc.accept(input_ref, prev["write_context"]["write_token"], "pf-token-remark-ok-01")["result"] == "accepted"

    # 钉死前拿票，随后钉死 B1 → 旧票预览与提交均返回 409 snapshot_stale。
    prepared_unpinned = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-10", evaluated_at=now)
    unpinned_ref = issue_preflight_input_token(prepared_unpinned)[0]
    unpinned_prev = svc.preview(admit_preflight_input_token(unpinned_ref), now=now)
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as exc_pin_prev:
        svc.preview(admit_preflight_input_token(unpinned_ref), now=now)
    assert exc_pin_prev.value.code == "snapshot_stale"
    with pytest.raises(WorkbenchCommandRejected) as exc_pin_acc:
        svc.accept(unpinned_ref, unpinned_prev["write_context"]["write_token"], "pf-token-pin-stale-01")
    assert exc_pin_acc.value.code == "snapshot_stale"

    # 钉死后拿票，随后解钉 B1 → 旧票返回 409 snapshot_stale。
    prepared_pinned = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-10", evaluated_at=now)
    assert project_preflight_public_data(prepared_pinned)["tasks"][0]["held"]["basis"] == "batch_pinned"
    pinned_ref = issue_preflight_input_token(prepared_pinned)[0]
    case.conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='B1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as exc_unpin:
        svc.preview(admit_preflight_input_token(pinned_ref), now=now)
    assert exc_unpin.value.code == "snapshot_stale"

    # 停用设备导致处置语义变化返回 409 snapshot_stale。
    prepared2 = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-10", evaluated_at=now)
    input_ref2 = issue_preflight_input_token(prepared2)[0]
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as exc:
        svc.preview(admit_preflight_input_token(input_ref2), now=now)
    assert exc.value.code == "snapshot_stale"


#: FROM / JOIN 后的表名（引号可有可无），按名精确比较：``Schedule`` 不会匹配到 ``ScheduleHistory`` 等版本表。
_SQL_TABLE = re.compile(r'\b(?:FROM|JOIN)\s+"?(\w+)"?', re.IGNORECASE)
_LEDGER_TABLES = frozenset({
    "WorkbenchProductionReports", "WorkbenchProductionReportRevisions", "WorkbenchProductionReportVoids",
    "OperationExecutionPauses", "OperationExecutionStates", "OperationFinishEstimates", "OperationLogs",
})


@contextmanager
def _sql_trace(conn) -> Iterator[List[str]]:
    statements: List[str] = []
    conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        conn.set_trace_callback(None)


def _reading(statements, *tables):
    """``statements`` 里 FROM / JOIN 了 ``tables`` 中任一张表的语句。"""
    wanted = set(tables)
    return [sql for sql in statements if wanted & set(_SQL_TABLE.findall(sql))]


#: 捕获按绑定闭包的版本整表读 ``Schedule``（``WorkbenchPreflightFactsRepository.capture_table``）的语句。
_SCHEDULE_CAPTURE = re.compile(r'\bFROM\s+"Schedule"\s+WHERE\b.*\bORDER BY rowid\s*$', re.DOTALL)


def _schedule_capture_statements(conn) -> List[str]:
    """正对照：现场按最新正式版本闭包整表读一次 ``Schedule`` 的语句，证明 ``_SCHEDULE_CAPTURE`` 认得它。"""
    with _sql_trace(conn) as statements:
        conn.execute("BEGIN")
        try:
            capture = ProductionFactsCapture(conn)
            capture.bind_scope(resolve_active_scope(conn))
            capture.table("Schedule")
        finally:
            conn.rollback()
    return [sql for sql in statements if _SCHEDULE_CAPTURE.search(sql)]


def _external_pair_batch(case, batch_id, *, merge_mode="merged"):
    """``batch_id``：一批两道同组外协（供应商 S1，各一天周期；``merge_mode`` 为 ``merged`` 时两道合并成一个外协周期，
    ``separate`` 时各走各的），工序按模板复制并冻结外协周期记录。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT_M','External Pair Part','yes');
    """)
    conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
                 "VALUES ('GM1','P_EXT_M',10,20,?,?,'S1')", (merge_mode, 172800000000 if merge_mode == "merged" else None))
    conn.executescript("""
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id)
        VALUES ('P_EXT_M',10,'EXT','External','external','S1',86400000000,'GM1'),
               ('P_EXT_M',20,'EXT','External','external','S1',86400000000,'GM1');
    """)
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES (?,'P_EXT_M',2,'2026-09-25','yes')", (batch_id,))
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        part_ops = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT_M" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT_M"}
        writer.copy_prepared_templates([TemplateCopyTarget(batch_id, writer.prepare_templates(part_ops, facts=facts,
                                                                                            groups=groups))])
    conn.commit()
    return [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))]


def _report_external(case, version, op_id, *, start, end):
    outcome = case.command("create", case.task(version, op_id), case.external_values(2, actual_start=start, actual_end=end))
    assert outcome["result"] == "committed", outcome


def test_incomplete_candidate_is_refused_before_reading_its_tasks_or_any_live_fact(candidate_case):
    """候选自身不完整（缺设备且选了“缺资源就不排”，第 2、3 道跳过）：候选自身范围证明先拒绝，不读保存的安排，也不读任何
    现场生产表与执行台账。"""
    case = candidate_case
    case.operation(seq=2, machine_id=None)
    case.operation(seq=3)
    case.conn.commit()
    _run_ref, refs = compute(case, case.settings(missing_resource_policy="exclude"))
    with _sql_trace(case.conn) as statements:
        denied = adoption_service(case.conn).preview(refs[0])
    assert [item["code"] for item in denied["validation"]["issues"]] == ["candidate_incomplete"]
    assert _reading(statements, "WorkbenchRunCandidates")
    assert _reading(statements, "WorkbenchRunCandidateTasks", *SCOPED_ARCHIVE_TABLES, *_LEDGER_TABLES) == []


def test_candidate_behind_a_newer_official_version_is_stale_without_reading_plan_rows_tasks_or_ledger(candidate_case):
    """还没有正式计划时生成的纯自制候选，在第 1 版正式计划发布后采用：现场正式版本号已不是受理时的，按过期拒绝。现场只点查
    正式头、读在用底盘的批次头与工序行判出没有可能分裂的合并外协组，不读本版排程行、保存的安排、预检表与执行台账。"""
    case = candidate_case
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    _, behind = _accept_and_compute(case, settings, now=datetime(2026, 9, 9, 8, 0), key="stale-behind-run-0001")
    assert _adopt_run(case, settings, now=datetime(2026, 9, 9, 8, 0), key="stale-behind-v1") == 1
    with _sql_trace(case.conn) as statements:
        with pytest.raises(WorkbenchCommandRejected) as stale:
            adoption_service(case.conn).preview(behind)
    assert (stale.value.code, stale.value.conflicts) == ("snapshot_stale", [])
    assert str(stale.value).startswith("排产时的正式计划已经变了")
    assert _reading(statements, "ScheduleVersionBatches") and _reading(statements, "BatchOperations")
    assert _reading(statements, "Schedule", "WorkbenchRunCandidateTasks", "Batches", "BatchExternalContexts",
                    "WorkbenchSourceRevisions", *_LEDGER_TABLES) == []


def test_candidate_behind_a_newer_official_version_with_only_separate_external_pairs_reads_no_ledger(candidate_case):
    """还没有正式计划时只排 B1 的候选，在含两道同组分开外协（非合并）批 EXT_S 的第 1 版发布后采用：按过期拒绝，没有分裂
    明细。EXT_S 有两道外协工序，先读批次行与外协冻结记录判有效合并组；它没有合并组，不读任何执行台账，也不碰
    ``Schedule``。"""
    case = candidate_case
    _external_pair_batch(case, "EXT_S", merge_mode="separate")
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    _, behind = _accept_and_compute(case, settings, now=datetime(2026, 9, 9, 8, 0), key="separate-behind-run-0001")
    assert _adopt_run(case, case.settings("B1", "EXT_S", start_date="2026-09-09", end_date="2026-09-20"),
                      now=datetime(2026, 9, 9, 8, 0), key="separate-behind-v1") == 1
    with _sql_trace(case.conn) as statements:
        with pytest.raises(WorkbenchCommandRejected) as stale:
            adoption_service(case.conn).preview(behind)
    assert (stale.value.code, stale.value.conflicts) == ("snapshot_stale", [])
    assert str(stale.value).startswith("排产时的正式计划已经变了")
    # 两道外协工序命中第一级筛选：读了批次行与外协冻结记录才判出没有合并组。
    assert _reading(statements, "Batches") and _reading(statements, "BatchExternalContexts")
    assert _reading(statements, "Schedule", "WorkbenchRunCandidateTasks", "WorkbenchSourceRevisions", *_LEDGER_TABLES) == []


def test_candidate_behind_a_newer_official_version_reports_its_merged_external_split_without_plan_rows(candidate_case):
    """还没有正式计划时只排 B1 的候选，在含合并外协批 EXT_M 的第 1 版发布、EXT_M 同组两道报工时间不一致后采用：按过期
    拒绝并点名 EXT_M 首道的周期分裂。判分裂读报工台账与外协冻结记录，不读保存的安排与来源修订，也不整版物化本版排程行。"""
    case = candidate_case
    ext_first, ext_second = _external_pair_batch(case, "EXT_M")
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    _, behind = _accept_and_compute(case, settings, now=datetime(2026, 9, 9, 8, 0), key="split-behind-run-0001")
    v1 = _adopt_run(case, case.settings("B1", "EXT_M", start_date="2026-09-09", end_date="2026-09-20"),
                    now=datetime(2026, 9, 9, 8, 0), key="split-behind-v1")
    for op_id in (ext_first, ext_second):
        _report_external(case, v1, op_id, start="2026-09-09T08:00:00", end="2026-09-10T08:00:00")
    report_ref, revision_ref = _report_ref_and_revision(case.conn, ext_first)
    corrected = case.command("correct", report_ref, {
        "original_revision_ref": revision_ref, "reason": "现场更正外协时间",
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-10T09:00:00",
    })
    assert corrected["result"] == "committed", corrected

    with _sql_trace(case.conn) as statements:
        blocked = adoption_service(case.conn).preview(behind)
    issues = blocked["validation"]["issues"]
    assert issues[0]["code"] == "snapshot_stale" and issues[0]["message"].startswith("排产时的正式计划已经变了")
    splits = [item for item in issues if item["code"] == "external_cycle_actuals_differ"]
    assert [(item["batch_id"], item["operation_ref"], item["severity"]) for item in splits] == [
        ("EXT_M", _op_ref(case.conn, ext_first), "blocker")
    ]
    assert splits[0]["message"].startswith("合并外协组各道工序已登记的实际时间不一致")
    assert _reading(statements, "WorkbenchProductionReports") and _reading(statements, "BatchExternalContexts")
    assert _reading(statements, "WorkbenchRunCandidateTasks", "WorkbenchSourceRevisions") == []
    # 不整版物化本版排程行（正对照先证整版物化语句认得出）。
    assert _schedule_capture_statements(case.conn)
    assert [sql for sql in statements if _SCHEDULE_CAPTURE.search(sql)] == []
