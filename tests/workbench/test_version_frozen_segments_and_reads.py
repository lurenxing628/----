"""Batch 5 Wave 1 version regressions: frozen history segments, unified version reads, narrow windows, changeovers, and T6-3."""

import json
from contextlib import nullcontext
from datetime import datetime

from core.models.duration import HOUR_US
from core.models.workbench_changeover import ChangeoverArrangement
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_baseline import AdmissionBaseline
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.changeover_scans import ChangeoverScans, changeover_input
from core.services.workbench.facts.production_capture import official_baseline, resolve_active_scope
from core.services.workbench.facts.source_revisions import PLAN_SOURCE_KEYS
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import row_interval
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.plan_read_support import make_api
from tests.workbench.run_candidate_adoption_support import INTENT, preview
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

DAY = "2026-09-09"
DAY2 = "2026-09-10"


def _op_ref(conn, op_id: int) -> str:
    row = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()
    assert row is not None
    return str(row["ref"])


def _set_day_calendar(case) -> None:
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )


def _add_m2_o2(case) -> None:
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M2', 'Lathe 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1')")
    case.conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O2', 'Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M2')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id, op_type_id, skill_level) VALUES ('O2', 'T1', 'normal')")


def _set_finish_estimate(conn, operation_ref: str, estimated_finish_at: str, *, now: datetime, key: str) -> None:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: now, actor_provider=lambda: "local"
    ).set_finish_estimate(
        operation_ref,
        {"estimated_finish_at": estimated_finish_at, "declared_operator": "tester"},
        request_key=key,
    )
    assert result["result"] == "committed", result
    conn.commit()


def _register_pause(conn, operation_ref: str, *, now: datetime, key: str, reason: str = "让急单") -> str:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: now, actor_provider=lambda: "local"
    ).register_pause(
        operation_ref,
        {"reason": reason, "declared_operator": "tester"},
        request_key=key,
    )
    assert result["result"] == "committed", result
    conn.commit()
    return result["data"]["pause_ref"]


def _report(case, version: int, op_id: int, start: str, machine_ref: str, operator_ref: str, *, end: str = "", qty=None, hours=None, extra=None):
    payload = dict(extra) if extra else {}
    payload.update({"actual_start": start, "actual_machine_ref": machine_ref, "actual_operator_ref": operator_ref})
    if end:
        payload["actual_end"] = end
    if qty is not None:
        payload["completed_quantity"] = qty
    if hours is not None:
        payload["effective_processing_hours"] = hours
    result = case.command("create", case.task(version, op_id), payload)
    assert result["result"] == "committed", result
    return result["data"]["rows"][0]


def _adopt_first(case, settings, adopt_key: str):
    _, refs = compute(case, settings)
    return adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), adopt_key, INTENT)["data"]["official_plan"]


def _accept_and_execute(case, settings, *, now: datetime, run_key: str):
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=now.date().isoformat(), evaluated_at=now)
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], run_key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None and result["state"] == "complete" and result["candidates"], result
    return accepted["run_ref"], result["candidates"][0]["candidate_ref"]


def _accept_compute_adopt(case, settings, *, now: datetime, run_key: str, adopt_key: str):
    _, cand_ref = _accept_and_execute(case, settings, now=now, run_key=run_key)
    adopted = adoption_service(case.conn).adopt(cand_ref, preview(case, cand_ref), adopt_key, INTENT)
    assert adopted["result"] == "committed", adopted
    case.conn.commit()
    return adopted["data"]["official_plan"]


def _resource_row(occupancy_dto, kind: str, resource_ref: str):
    return next(row for row in occupancy_dto["resources"] if row["kind"] == kind and row["resource_ref"] == resource_ref)


def _row_changeover(row, *, machine_ref=None, machine_label=None, start=None, end=None, segment_index=None):
    row_start, row_end = row_interval(row)
    return ChangeoverArrangement(
        machine_ref=row["machine_ref"] if machine_ref is None else machine_ref,
        machine_label=row["machine_label"] if machine_label is None else machine_label,
        operation_ref=row["operation_ref"],
        row_ref=row["task_ref"],
        segment_index=segment_index,
        type_ref=row["op_type_ref"],
        type_label=row["op_type_label"],
        start=row_start if start is None else start,
        end=row_end if end is None else end,
        sort_key=(row["operation_ref"], row["task_ref"], -1 if segment_index is None else segment_index),
    )


def _window_changeover_count(arrangements, *, start, end, next_operation_refs):
    """One window's changeover count of ``arrangements`` as the kernel scans it, after the read snapshot closed."""
    scans = ChangeoverScans()
    handle = scans.register("version", lambda: changeover_input(arrangements), scope=next_operation_refs,
                            window=(start, end))
    return scans.scan(handle).count


def test_wip_continuation_freezes_history_and_three_windows_count_once_each(candidate_case):
    """T1 测试第 1 条：上午 08-12 已报工 50 件 + 13:00 续占到 17:00，正式版三种窗口下历史 4h、计划 4h、全天 8h，
    只看上午时该工序被窄窗计入（工作区、分页、产能、甘特、导出同口径）。"""
    case = candidate_case
    _set_day_calendar(case)
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    _add_m2_o2(case)
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", unit_us=HOUR_US // 100)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "ver-t1-1-adopt-v1")
    op1_ref = _op_ref(case.conn, case.op_id)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    morning_row = _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T12:00:00", qty=50, hours=4.0
    )
    _report(case, v1["version"], case.op_id, DAY + "T13:00:00", m1_ref, o1_ref)
    _set_finish_estimate(case.conn, op1_ref, DAY + "T17:00:00", now=datetime(2026, 9, 9, 13, 30), key="ver-t1-1-eta-0001")

    v2 = _accept_compute_adopt(
        case, case.settings("B1", start_date=DAY, end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 13, 30), run_key="ver-t1-1-run-v2-0001", adopt_key="ver-t1-1-adopt-v2-0001",
    )

    graph = json.loads(
        case.conn.execute("SELECT gantt_graph_json FROM ScheduleHistory WHERE version=?", (v2["version"],)).fetchone()[0]
    )
    node = next(item for item in graph["nodes"] if item["operation_ref"] == op1_ref)
    assert node["basis_kind"] == "planned" and len(node["segments"]) == 1
    assert node["segments"][0]["start"] == DAY + "T08:00:00"
    assert node["segments"][0]["end"] == DAY + "T12:00:00"
    assert node["segments"][0]["report_ref"] == morning_row["report_ref"]
    assert "entry_report_ref" not in node and "exit_report_ref" not in node

    api = make_api(case.path)
    path = "/" + v2["plan_ref"]
    full_ws = api.read(path + "/workspace")
    full_token = full_ws["meta"]["snapshot_ref"]
    assert full_ws["data"]["task_count"] == 2
    op1_task = next(t for t in full_ws["data"]["tasks"] if t["operation_ref"] == op1_ref)
    assert len(op1_task["occupied_segments"]) == 2
    full_m1 = _resource_row(api.read(path + "/capacity", snapshot_ref=full_token)["data"]["occupancy"], "machine", m1_ref)
    assert (full_m1["occupied_hours"], full_m1["arranged_hours"], full_m1["overlap_hours"], full_m1["operation_count"]) == (
        8.0, 8.0, 0.0, 1
    )

    am_window = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T12:00:00"}
    am_ws = api.read(path + "/workspace", **am_window)
    am_token = am_ws["meta"]["snapshot_ref"]
    assert am_ws["data"]["task_count"] == 1 and am_ws["data"]["tasks"][0]["operation_ref"] == op1_ref
    am_page = api.read(path + "/tasks", snapshot_ref=am_token, page=1, size=10, **am_window)["data"]
    assert am_page["task_count"] == 1 and am_page["tasks"][0]["operation_ref"] == op1_ref
    am_graph = api.read(path + "/gantt-graph", snapshot_ref=am_token, **am_window)["data"]["gantt_graph"]
    assert op1_ref in {n["operation_ref"] for n in am_graph["nodes"]}
    am_cap = api.read(path + "/capacity", snapshot_ref=am_token, **am_window)["data"]
    assert am_cap["occupancy"]["issues"] == []
    am_m1 = _resource_row(am_cap["occupancy"], "machine", m1_ref)
    assert am_m1["occupied_hours"] == 4.0 and am_m1["arranged_hours"] == 4.0
    am_export = api.get(path + "/export", snapshot_ref=am_token, format="csv", **am_window)
    assert am_export.status_code == 200 and int(am_export.headers["X-Workbench-Row-Count"]) == 2

    pm_window = {"range_start": DAY + "T13:00:00", "range_end": DAY + "T17:00:00"}
    pm_ws = api.read(path + "/workspace", **pm_window)
    pm_m1 = _resource_row(
        api.read(path + "/capacity", snapshot_ref=pm_ws["meta"]["snapshot_ref"], **pm_window)["data"]["occupancy"],
        "machine",
        m1_ref,
    )
    assert pm_m1["occupied_hours"] == 4.0 and pm_m1["arranged_hours"] == 4.0


def test_wip_continuation_lunch_gap_insert_counts_two_changeovers_vs_one_without_history(candidate_case):
    """T1 测试第 2 条：午休 12-13 空隙插不同工种单 B2，采用发布正式版后按版本占用分段展开换型 A->B、B->A 计 2 次；
    去掉历史段的对照只计 1 次。"""
    case = candidate_case
    _set_day_calendar(case)
    case.conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('T2', 'Milling', 'internal')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id, op_type_id, skill_level) VALUES ('O1', 'T1', 'normal')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id, op_type_id, skill_level) VALUES ('O1', 'T2', 'normal')")
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", op_type_id="T2", unit_us=HOUR_US)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "ver-t1-2-adopt-v1")
    op1_ref, b2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T12:00:00", qty=50, hours=4.0
    )
    _report(case, v1["version"], case.op_id, DAY + "T13:00:00", m1_ref, o1_ref)
    _set_finish_estimate(case.conn, op1_ref, DAY + "T17:00:00", now=datetime(2026, 9, 9, 13, 30), key="ver-t1-2-eta-0001")

    v2 = _accept_compute_adopt(
        case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 13, 30), run_key="ver-t1-2-run-v2-0001", adopt_key="ver-t1-2-adopt-v2-0001",
    )

    with WorkbenchPlanQueryService(case.conn).read_snapshot() as context:
        rows = context.schedule_rows(v2["version"])
        occ = context.version_occupancy(v2["version"], rows)
    arrangements = []
    for row in rows:
        for seg in occ.row_segments(row):
            arrangements.append(
                _row_changeover(
                    row,
                    machine_ref=seg.machine["ref"],
                    machine_label=seg.machine["label"],
                    start=seg.start,
                    end=seg.end,
                    segment_index=seg.index if seg.role == "actual" else None,
                )
            )
    day_args = {
        "start": datetime(2026, 9, 9, 8, 0),
        "end": datetime(2026, 9, 10, 0, 0),
        "next_operation_refs": {op1_ref, b2_ref},
    }
    assert _window_changeover_count(arrangements, **day_args) == 2
    assert _window_changeover_count([_row_changeover(row) for row in rows], **day_args) == 1


def test_handover_continuation_and_paused_remainder_freeze_history_in_version_reads(candidate_case):
    """T1 测试第 3 条版本读取 + 暂停让机开放段截断冻结与余段重排：
    交班（上午 M1/O1、下午 M2/O2）与暂停（10-12 截断历史 + 13-15 余段）均按各自真实段计入产能与窄窗。"""
    case = candidate_case
    _set_day_calendar(case)
    _add_m2_o2(case)
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=144000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=100)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 25)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20"), "ver-t1-3-adopt-v1")
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    op1_ref, op2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)

    _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T10:00:00", qty=50, hours=2.0
    )
    _report(case, v1["version"], case.op_id, DAY + "T13:00:00", m2_ref, o2_ref)
    _set_finish_estimate(case.conn, op1_ref, DAY + "T15:00:00", now=datetime(2026, 9, 9, 12, 30), key="ver-t1-3-eta-0001")
    _report(case, v1["version"], b2_op, DAY + "T10:00:00", m1_ref, o1_ref, qty=50)
    _register_pause(case.conn, op2_ref, now=datetime(2026, 9, 9, 12, 0), key="ver-t1-3-pause-0001")

    v2 = _accept_compute_adopt(
        case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20"),
        now=datetime(2026, 9, 9, 12, 30), run_key="ver-t1-3-run-v2-0001", adopt_key="ver-t1-3-adopt-v2-0001",
    )

    api = make_api(case.path)
    path = "/" + v2["plan_ref"]
    full_ws = api.read(path + "/workspace")
    full_cap = api.read(path + "/capacity", snapshot_ref=full_ws["meta"]["snapshot_ref"])["data"]
    assert _resource_row(full_cap["occupancy"], "machine", m1_ref)["occupied_hours"] == 6.0
    assert _resource_row(full_cap["occupancy"], "machine", m2_ref)["occupied_hours"] == 2.0

    am_window = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T12:00:00"}
    am_ws = api.read(path + "/workspace", **am_window)
    assert am_ws["data"]["task_count"] == 2
    am_cap = api.read(path + "/capacity", snapshot_ref=am_ws["meta"]["snapshot_ref"], **am_window)["data"]
    assert _resource_row(am_cap["occupancy"], "machine", m1_ref)["occupied_hours"] == 4.0
    assert all(row["resource_ref"] != m2_ref for row in am_cap["occupancy"]["resources"])


def test_published_version_segments_and_capacity_are_immutable_after_post_publication_report_correction(candidate_case):
    """铁律①：当前计划与基线读取对同一版给出相同实占段；版本发布后对完工或未完工工序做报工更正/补报，
    已发布版的产能与甘特完全不变，且计划读票不再绑定 execution_ledger。"""
    assert "execution_ledger" not in PLAN_SOURCE_KEYS

    case = candidate_case
    _add_m2_o2(case)
    op2 = case.operation("B1", seq=2, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.batch("B2", quantity=1)
    case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "ver-imm-adopt-v1")
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    op1_ref = _op_ref(case.conn, case.op_id)

    _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref,
        end=DAY + "T09:00:00", hours=1.0, extra=case.values(1),
    )
    r2_row = _report(
        case, v1["version"], case.op_id, DAY + "T09:00:00", m2_ref, o2_ref,
        end=DAY + "T11:00:00", hours=2.0, extra=case.values(2),
    )
    v2 = _accept_compute_adopt(
        case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20", completed_policy="preserve_actuals"),
        now=datetime(2026, 9, 9, 11, 30), run_key="ver-imm-run-v2-0001", adopt_key="ver-imm-adopt-v2-0001",
    )
    _report(
        case, v2["version"], op2, DAY + "T11:00:00", m1_ref, o1_ref,
        end=DAY + "T14:00:00", hours=3.0, extra=case.values(3),
    )
    v3 = _accept_compute_adopt(
        case, case.settings("B1", "B2", start_date=DAY2, end_date="2026-09-20", completed_policy="preserve_actuals"),
        now=datetime(2026, 9, 10, 8, 0), run_key="ver-imm-run-v3-0001", adopt_key="ver-imm-adopt-v3-0001",
    )

    api = make_api(case.path)
    v2_ws_before = api.read("/" + v2["plan_ref"] + "/workspace")
    v2_token = v2_ws_before["meta"]["snapshot_ref"]
    v2_cap_before = api.read("/" + v2["plan_ref"] + "/capacity", snapshot_ref=v2_token)["data"]
    v3_ws = api.read("/" + v3["plan_ref"] + "/workspace")
    v3_base = api.read("/" + v3["plan_ref"] + "/baseline", snapshot_ref=v3_ws["meta"]["snapshot_ref"])["data"]

    v2_task_segs = next(t for t in v2_ws_before["data"]["tasks"] if t["operation_ref"] == op1_ref)["occupied_segments"]
    v3_before_segs = next(i for i in v3_base["items"] if i["operation_ref"] == op1_ref)["before"]["occupied_segments"]
    assert v2_task_segs == v3_before_segs and len(v2_task_segs) == 2

    corr = case.command(
        "correct", r2_row["report_ref"],
        {"original_revision_ref": r2_row["revision_ref"], "effective_processing_hours": 1.5, "remark": "核对有效工时", "reason": "核对实绩工时"},
    )
    assert corr["result"] == "committed", corr
    case.conn.commit()
    assert api.read("/" + v2["plan_ref"] + "/workspace", snapshot_ref=v2_token)["data"]["tasks"] == v2_ws_before["data"]["tasks"]
    assert api.read("/" + v2["plan_ref"] + "/capacity", snapshot_ref=v2_token)["data"]["occupancy"] == v2_cap_before["occupancy"]

    case.batch("B3", quantity=10)
    b3_op1 = case.operation("B3", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US // 2)
    case.operation("B3", seq=2, machine_id="M2", operator_id="O2", unit_us=HOUR_US // 10)
    case.conn.commit()
    v4 = _accept_compute_adopt(
        case, case.settings("B2", "B3", start_date=DAY2, end_date="2026-09-20"),
        now=datetime(2026, 9, 10, 8, 0), run_key="ver-imm-run-v4-0001", adopt_key="ver-imm-adopt-v4-0001",
    )
    b3_op1_ref = _op_ref(case.conn, b3_op1)
    _report(case, v4["version"], b3_op1, DAY2 + "T08:00:00", m1_ref, o1_ref, end=DAY2 + "T10:00:00", qty=4, hours=2.0)
    _set_finish_estimate(case.conn, b3_op1_ref, DAY2 + "T15:00:00", now=datetime(2026, 9, 10, 10, 30), key="ver-imm-eta-v5-0001")
    v5 = _accept_compute_adopt(
        case, case.settings("B2", "B3", start_date=DAY2, end_date="2026-09-20"),
        now=datetime(2026, 9, 10, 10, 30), run_key="ver-imm-run-v5-0001", adopt_key="ver-imm-adopt-v5-0001",
    )
    v5_ws_before = api.read("/" + v5["plan_ref"] + "/workspace")
    v5_token = v5_ws_before["meta"]["snapshot_ref"]
    v5_cap_before = api.read("/" + v5["plan_ref"] + "/capacity", snapshot_ref=v5_token)["data"]
    _report(case, v5["version"], b3_op1, DAY2 + "T10:00:00", m2_ref, o2_ref, end=DAY2 + "T11:00:00", qty=6, hours=1.0)
    case.conn.commit()
    assert api.read("/" + v5["plan_ref"] + "/workspace", snapshot_ref=v5_token)["data"]["tasks"] == v5_ws_before["data"]["tasks"]
    assert api.read("/" + v5["plan_ref"] + "/capacity", snapshot_ref=v5_token)["data"]["occupancy"] == v5_cap_before["occupancy"]


def test_dashboard_load_execution_narrows_to_non_exited_tasks_and_skips_copy_without_exits(candidate_case, monkeypatch):
    """T6-3：值班台撤出 B1 后，台账只读 B2 的评估任务；无退出任务时不复制 planned_task_rows 列表。"""
    case = candidate_case
    case.batch("B2", quantity=5)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=HOUR_US)
    case.conn.commit()

    _adopt_first(case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20"), "ver-t6-3-adopt-v1")
    case.conn.commit()
    b1_ref, b2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)

    loaded_refs = []
    original_load = ExecutionLedgerService.load

    def tracked_load(self, scope, operation_refs, **kwargs):
        loaded_refs.append(list(operation_refs))
        return original_load(self, scope, operation_refs, **kwargs)

    monkeypatch.setattr(ExecutionLedgerService, "load", tracked_load)

    dash = WorkbenchDashboardService(case.conn)
    with dash.read_snapshot():
        sources = dash.load(datetime(2026, 9, 9, 10, 0))
    assert set(loaded_refs[-1]) == {b1_ref, b2_ref}
    assert sources.facts.planned_task_rows is sources.facts.task_rows

    withdraw_batch(case.conn, "B1")
    case.conn.commit()
    loaded_refs.clear()
    with dash.read_snapshot():
        dash.load(datetime(2026, 9, 9, 10, 0))
    assert loaded_refs == [[b2_ref]]


def test_official_baseline_and_candidate_baseline_carry_wip_continuation_frozen_history(candidate_case):
    """official_baseline_and_history 与 AdmissionBaseline.segment 对仅含续占冻结段（无 execution_seed）的正式版
    完整带出冻结历史段，并合并去重 occupied_machine_refs / occupied_operator_refs。"""
    case = candidate_case
    _set_day_calendar(case)
    _add_m2_o2(case)
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=144000000 WHERE id=?", (case.op_id,))
    case.operation("B1", seq=2, machine_id="M2", operator_id="O2", unit_us=HOUR_US // 100)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "ver-cb-adopt-v1-0001")
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    op1_ref = _op_ref(case.conn, case.op_id)

    _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T10:00:00", qty=50, hours=2.0
    )
    _report(case, v1["version"], case.op_id, DAY + "T13:00:00", m2_ref, o2_ref)
    _set_finish_estimate(case.conn, op1_ref, DAY + "T15:00:00", now=datetime(2026, 9, 9, 13, 30), key="ver-cb-eta-00001")

    now = datetime(2026, 9, 9, 13, 30)
    settings = case.settings("B1", start_date=DAY, end_date="2026-09-20")
    _accept_compute_adopt(case, settings, now=now, run_key="ver-cb-run-v2-00001", adopt_key="ver-cb-adopt-v2-0001")

    with LivePreflightFacts.open(case.conn) as facts:
        facts.bind_scope(resolve_active_scope(case.conn, batch_refs=[case.ref("batch", "B1")]))
        base = official_baseline(facts.capture)
        assert op1_ref in base["frozen_segments"] and len(base["frozen_segments"][op1_ref]) == 1

    run_ref, _ = _accept_and_execute(case, settings, now=now, run_key="ver-cb-run-v3-00001")
    store = CandidateStore(case.conn)
    with store.snapshot():
        cap = store.capture(run_ref)
        gen_facts = store.generation_facts(cap)
        disposition = {item["operation_ref"]: item for item in store.dispositions(run_ref)}
        admission = AdmissionBaseline(cap, gen_facts, disposition)
    seg = admission.operation_segment(op1_ref)
    assert seg is not None and len(seg["occupied_segments"]) == 2
    assert seg["occupied_segments"][0]["role"] == "actual"
    assert seg["occupied_segments"][0]["machine"]["ref"] == m1_ref
    assert seg["occupied_segments"][1]["role"] == "planned"
    assert seg["occupied_segments"][1]["machine"]["ref"] == m2_ref
    assert seg["occupied_machine_refs"] == [m1_ref, m2_ref]
    assert seg["occupied_operator_refs"] == [o1_ref, o2_ref]


def test_b5r1_candidate_and_official_unify_narrow_window_gantt_edges_temp_cover_pagination_span_and_frozen_labels(
    candidate_case,
):
    """Batch 5 R1 端到端回归：
    1. 上午报工 O1 (08:00-12:00) + 午间插单 B2 (12:00-13:00) + 下午临时顶班 O_TEMP 续占 (13:00-17:00)：
       候选与正式版上午窄窗均命中 1 行、候选有界导出一致、按 O1/O_TEMP 任一人筛选均命中；
    2. 候选与正式版甘特图均生成 B1 历史段 -> B2 -> B1 续占尾段 两条设备边，且正式图仍只冻结 1 条报工历史段；
    3. 临时顶班 O_TEMP 无永久设备授权，正式产能页与值班台诊断均为 0 误报（不报 assignment_not_authorized）；
    4. 同一 snapshot_ref 下分页 size=1 时第 1 页与第 2 页返回相同全窗跨度 08:00-17:00；
    5. 候选生成后改名再采用，正式版工作区资源目录、产能占用、CSV 导出与值班台均严格显示算方案时的冻结原名。
    """
    import csv
    from io import StringIO
    from types import SimpleNamespace

    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.services.workbench.dashboard.analysis import read_dashboard_analysis
    from core.services.workbench.facts.candidate_read_source import read_candidate_source
    from core.services.workbench.run.candidates import WorkbenchRunCandidateQueryService
    from core.shared.local_datetime import LocalWindow
    from tests.workbench.run_candidate_support import BASE
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    _set_day_calendar(case)
    # 临时顶班人员 O_TEMP：具备 T1 工种技能，但没有 M1 的永久设备授权（OperatorMachine 无记录）。
    case.conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O_TEMP', 'Temp cover op')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id, op_type_id, skill_level) VALUES ('O_TEMP', 'T1', 'normal')")
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "b5r1-unified-adopt-v1")
    op1_ref, b2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)
    b1_batch_ref = case.ref("batch", "B1")
    m1_ref = case.ref("machine", "M1")
    o1_ref = case.ref("operator", "O1")
    o_temp_ref = case.ref("operator", "O_TEMP")

    morning_report = _report(
        case, v1["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T12:00:00", qty=50, hours=4.0
    )
    _report(
        case,
        v1["version"],
        case.op_id,
        DAY + "T13:00:00",
        m1_ref,
        o_temp_ref,
        extra={"temporary_cover": True},
    )
    _set_finish_estimate(case.conn, op1_ref, DAY + "T17:00:00", now=datetime(2026, 9, 9, 13, 30), key="b5r1-unified-eta-0001")

    settings = case.settings("B1", "B2", start_date=DAY, end_date="2026-09-20")
    _, cand_ref = _accept_and_execute(case, settings, now=datetime(2026, 9, 9, 13, 30), run_key="b5r1-unified-run-v2")

    # 1. 候选侧：上午窄窗（08:00-12:00）命中 B1（1 行）、有界导出一致、O1/O_TEMP 均可命中、甘特两条边一致。
    am_window = {"range_start": DAY + "T08:00:00", "range_end": DAY + "T12:00:00"}
    cand_client = candidate_api(case)
    cand_full_resp = cand_client.get(BASE + "/candidates/" + cand_ref + "/workspace")
    assert cand_full_resp.status_code == 200, cand_full_resp.get_json()
    cand_full = cand_full_resp.get_json()["data"]
    assert cand_full["candidate_span"] == {"start": DAY + "T08:00:00", "end": DAY + "T17:00:00"}
    assert cand_full["task_span"] == {"start": DAY + "T08:00:00", "end": DAY + "T17:00:00"}
    cand_b1 = next(t for t in cand_full["tasks"] if t["operation_ref"] == op1_ref)
    assert [(seg["role"], seg["operator"]["ref"]) for seg in cand_b1["occupied_segments"]] == [
        ("actual", o1_ref),
        ("planned", o_temp_ref),
    ]
    assert cand_b1["occupied_operator_refs"] == [o1_ref, o_temp_ref]
    assert cand_b1["occupied_machine_refs"] == [m1_ref]

    cand_am_resp = cand_client.get(BASE + "/candidates/" + cand_ref + "/workspace", query_string=am_window)
    assert cand_am_resp.status_code == 200, cand_am_resp.get_json()
    cand_am_payload = cand_am_resp.get_json()
    assert cand_am_payload["data"]["task_count"] == 1
    assert cand_am_payload["data"]["tasks"][0]["operation_ref"] == op1_ref

    cand_am_export = cand_client.get(
        BASE + "/candidates/" + cand_ref + "/export",
        query_string={"format": "csv", "snapshot_ref": cand_am_payload["meta"]["snapshot_ref"], **am_window},
    )
    assert cand_am_export.status_code == 200 and cand_am_export.headers["X-Workbench-Task-Count"] == "1"

    cand_am_b1_resp = cand_client.get(
        BASE + "/candidates/" + cand_ref + "/workspace",
        query_string={"batch_ref": b1_batch_ref, **am_window},
    )
    assert cand_am_b1_resp.status_code == 200
    cand_am_b1_export = cand_client.get(
        BASE + "/candidates/" + cand_ref + "/export",
        query_string={
            "format": "csv",
            "batch_ref": b1_batch_ref,
            "snapshot_ref": cand_am_b1_resp.get_json()["meta"]["snapshot_ref"],
            **am_window,
        },
    )
    assert cand_am_b1_export.status_code == 200 and cand_am_b1_export.headers["X-Workbench-Task-Count"] == "1"

    cand_op_by_task = {t["row_ref"]: t["operation_ref"] for t in cand_full["tasks"]}
    cand_edges = {
        (
            cand_op_by_task[edge["from_task_ref"]],
            edge.get("from_segment"),
            cand_op_by_task[edge["to_task_ref"]],
            edge.get("to_segment"),
            edge["edge_type"],
        )
        for edge in cand_full["gantt_graph"]["critical_edges"]
    }
    assert any(e[:4] == (op1_ref, 0, b2_ref, None) for e in cand_edges), cand_edges
    assert any(e[:4] == (b2_ref, None, op1_ref, 1) for e in cand_edges), cand_edges

    # 2. 候选生成后、正式采用前修改活表名称：采用后正式版所有展示入口必须显示算方案时的冻结原名。
    case.conn.execute("UPDATE Machines SET name='Live Renamed M1' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='Live Renamed O1' WHERE operator_id='O1'")
    case.conn.execute("UPDATE Operators SET name='Live Renamed Temp' WHERE operator_id='O_TEMP'")
    case.conn.commit()

    adopted = adoption_service(case.conn).adopt(cand_ref, preview(case, cand_ref), "b5r1-unified-adopt-v2", INTENT)
    assert adopted["result"] == "committed", adopted
    case.conn.commit()
    v2 = adopted["data"]["official_plan"]

    # 正式版甘特图节点只冻结 1 条历史实绩段，但图边仍完整包含两条设备边。
    graph = json.loads(
        case.conn.execute("SELECT gantt_graph_json FROM ScheduleHistory WHERE version=?", (v2["version"],)).fetchone()[0]
    )
    node_b1 = next(item for item in graph["nodes"] if item["operation_ref"] == op1_ref)
    assert len(node_b1["segments"]) == 1 and node_b1["segments"][0]["report_ref"] == morning_report["report_ref"]
    off_op_by_task = {item["task_ref"]: item["operation_ref"] for item in graph["nodes"]}
    off_edges = {
        (
            off_op_by_task[edge["from_task_ref"]],
            edge.get("from_segment"),
            off_op_by_task[edge["to_task_ref"]],
            edge.get("to_segment"),
            edge["edge_type"],
        )
        for edge in graph["critical_edges"]
    }
    assert off_edges == cand_edges

    api = make_api(case.path)
    path = "/" + v2["plan_ref"]
    off_am = api.read(path + "/workspace", **am_window)["data"]
    assert off_am["task_count"] == 1 and off_am["tasks"][0]["operation_ref"] == op1_ref

    off_ws = api.read(path + "/workspace")
    off_token = off_ws["meta"]["snapshot_ref"]
    assert off_ws["data"]["task_count"] == 2
    assert off_ws["data"]["task_span"] == {"start": DAY + "T08:00:00", "end": DAY + "T17:00:00"}

    # 3. 正式分页与全窗跨度解耦：同一 snapshot_ref 下第 1 页与第 2 页均返回相同总跨度 08:00-17:00。
    page1 = api.read(path + "/tasks", snapshot_ref=off_token, page=1, size=1)["data"]
    page2 = api.read(path + "/tasks", snapshot_ref=off_token, page=2, size=1)["data"]
    assert page1["task_count"] == page2["task_count"] == 2
    assert page1["task_span"] == {"start": DAY + "T08:00:00", "end": DAY + "T17:00:00"}
    assert page2["task_span"] == {"start": DAY + "T08:00:00", "end": DAY + "T17:00:00"}

    # 4. 临时顶班 O_TEMP 在正式产能页与值班台均为 0 误报。
    cap = api.read(path + "/capacity", snapshot_ref=off_token)["data"]
    assert cap["occupancy"]["issues"] == []

    dash = WorkbenchDashboardService(case.conn)
    with dash.read_snapshot():
        dash_sources = dash.load(datetime(2026, 9, 9, 13, 30))
    assert dash_sources.facts.pressure["issues"] == []

    # 5. 正式版工作区目录、产能占用、导出 CSV 与值班台分析均严格使用算方案时的冻结原名。
    res_dir = {row["ref"]: row["label"] for row in off_ws["data"]["resources"]}
    assert res_dir[m1_ref] == "Original lathe"
    assert res_dir[o1_ref] == "Original operator"
    assert res_dir[o_temp_ref] == "Temp cover op"
    occ_labels = {row["resource_ref"]: row["label"] for row in cap["occupancy"]["resources"]}
    assert occ_labels[m1_ref] == "Original lathe"
    assert occ_labels[o1_ref] == "Original operator"
    assert occ_labels[o_temp_ref] == "Temp cover op"

    exp_resp = api.get(path + "/export", snapshot_ref=off_token, format="csv")
    assert exp_resp.status_code == 200
    csv_rows = list(csv.DictReader(StringIO(exp_resp.get_data(as_text=True))))
    assert {r["设备名称"] for r in csv_rows} == {"'Original lathe"}
    assert {r["人员名称"] for r in csv_rows} == {"'Original operator", "'Temp cover op"}

    timeline, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("timeline"), as_of=datetime(2026, 9, 9, 13, 30)
    )
    assert {t["machine_label"] for t in timeline["tasks"]} == {"Original lathe"}
    assert {t["operator_label"] for t in timeline["tasks"]} == {"Original operator", "Temp cover op"}
    # 确认 candidate read source 与 export 也能通过服务直接消费同一窄窗规则
    with CandidateStore(case.conn).snapshot():
        src = read_candidate_source(CandidateStore(case.conn), cand_ref)
        assert len(src.facts.execution_window_operation_refs(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0))) == 1
    svc = WorkbenchRunCandidateQueryService(case.conn)
    scope = SimpleNamespace(
        candidate_ref=cand_ref,
        batch_ref=None,
        window=LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0), end_inclusive=False),
        range_start=DAY + "T08:00:00",
        range_end=DAY + "T12:00:00",
        sort="start",
        order="asc",
        scope=lambda: {"kind": "run-candidate", "candidate_ref": cand_ref},
    )
    exp_data, _ = svc.export_workspace(scope, bind_snapshot=lambda *_a: {"snapshot_ref": "t"})
    assert exp_data["task_count"] == 1 and exp_data["tasks"][0]["operation_ref"] == op1_ref


def test_b5r2_a8_actual_gantt_frozen_segment_labels_and_a3_frozen_pause_refs_and_batch_window_export(
    candidate_case, monkeypatch
):
    """A8：现场实际甘特与导出对历史实绩段资源一律优先本版冻结名、仅发布后全新报工资源取活表名；
    A3：暂停余段在甘特图节点冻结 pause_ref 并由 HistoryDocuments.frozen_pause_refs 暴露；
    清创：单批次+窄窗候选导出不触发全归档 execution_window_operation_refs 扫描。"""
    import csv
    from io import StringIO

    from core.services.workbench.execution.actual_gantt import ActualGanttService
    from core.services.workbench.execution.actual_gantt_export import actual_gantt_csv
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope, admit_actual_gantt_view
    from core.services.workbench.facts.candidate_facts import GenerationFacts
    from tests.workbench.run_candidate_support import BASE
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    _set_day_calendar(case)
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','历史二号机-旧名')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','历史二号工-旧名')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level) VALUES ('O2','T1','normal')")
    case.conn.execute("UPDATE Batches SET quantity=3, due_date='2026-09-12' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=3600000000, machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-12")
    op2 = case.operation("B2", seq=1, unit_us=HOUR_US, machine_id="M1", operator_id="O1")
    case.conn.commit()

    # 1. 采用 v1（全部计划行在 M1/O1）。
    v1 = _adopt_first(case, case.settings("B1", "B2", start_date=DAY, end_date="2026-09-12"), "b5r2-a8-a3-adopt-v1")
    op1_ref = _op_ref(case.conn, case.op_id)
    op2_ref = _op_ref(case.conn, op2)
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")

    # 2. 在 M2/O2 报工 1 件并暂停 B1.op1（M2/O2 仅出现在历史实绩段，不出现在计划尾段 M1/O1）。
    _report(case, v1["version"], case.op_id, DAY + "T08:00:00", m2_ref, o2_ref,
            end=DAY + "T09:00:00", qty=1, hours=1.0)
    pause_ref = _register_pause(case.conn, op1_ref, now=datetime(2026, 9, 9, 9, 30), key="b5r2-a8-a3-pause-001", reason="待检暂停")

    # 3. 跑 v2 候选并采用 v2（计划尾段仍在 M1/O1）。
    _, v2_cand_ref = _accept_and_execute(
        case,
        case.settings("B1", "B2", start_date=DAY, end_date="2026-09-12"),
        now=datetime(2026, 9, 9, 10, 0),
        run_key="b5r2-a8-a3-run-v2-01",
    )

    # 清创回归：单批次 + 窄窗候选导出不调用全归档 execution_window_operation_refs。
    b1_batch_ref = case.ref("batch", "B1")
    cand_client = candidate_api(case)
    ws_resp = cand_client.get(
        BASE + "/candidates/" + v2_cand_ref + "/workspace",
        query_string={"batch_ref": b1_batch_ref, "range_start": DAY + "T08:00:00", "range_end": DAY + "T09:00:00"},
    )
    assert ws_resp.status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(
            GenerationFacts,
            "execution_window_operation_refs",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("batch+window export scanned full archive")),
        )
        exp_resp = cand_client.get(
            BASE + "/candidates/" + v2_cand_ref + "/export",
            query_string={
                "format": "csv",
                "batch_ref": b1_batch_ref,
                "range_start": DAY + "T08:00:00",
                "range_end": DAY + "T09:00:00",
                "snapshot_ref": ws_resp.get_json()["meta"]["snapshot_ref"],
            },
        )
    assert exp_resp.status_code == 200 and exp_resp.headers["X-Workbench-Task-Count"] == "1"

    v2 = adoption_service(case.conn).adopt(v2_cand_ref, preview(case, v2_cand_ref), "b5r2-a8-a3-adopt-v2", INTENT)["data"]["official_plan"]
    case.conn.commit()

    # A3：HistoryDocuments.frozen_pause_refs 精确记录暂停余段的 pause_ref，非暂停工序不写入。
    plan_reader = WorkbenchPlanQueryService(case.conn)
    with plan_reader.read_snapshot() as pctx:
        docs = pctx.history_documents(v2["version"])
        assert docs.frozen_pause_refs == {op1_ref: pause_ref}
        nodes_by_op = {n["operation_ref"]: n for n in docs.gantt_graph["nodes"]}
        assert nodes_by_op[op1_ref]["pause_ref"] == pause_ref
        assert "pause_ref" not in nodes_by_op[op2_ref]

    # 4. v2 采用后将 M2/O2 改名，并新增全新设备 M3/人员 O3 在 v2 发布后报工给 B2.op2。
    case.conn.execute("UPDATE Machines SET name='历史二号机-活表新名' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='历史二号工-活表新名' WHERE operator_id='O2'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M3','发布后新机M3')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O3','发布后新工O3')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M3','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O3','M3')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level) VALUES ('O3','T1','normal')")
    case.conn.commit()
    m3_ref, o3_ref = case.ref("machine", "M3"), case.ref("operator", "O3")
    _report(case, v2["version"], op2, DAY + "T10:00:00", m3_ref, o3_ref,
            end=DAY + "T11:00:00", qty=1, hours=1.0)

    # A8：/actual-gantt 与 /actual-gantt/export 中，M2/O2 均保持 v2 冻结旧名，全新 M3/O3 取活表名。
    from core.services.workbench.facts.history_documents import build_official_version_graph_artifact
    from core.services.workbench.plan.queries import open_window_seed_snapshot, read_official_version_graph_inputs

    with open_window_seed_snapshot(case.conn) as repo:
        raw_graph, reservations = read_official_version_graph_inputs(repo, v2["version"])
    artifact = build_official_version_graph_artifact(v2["version"], raw_graph, reservations)
    ag = ActualGanttService(case.conn)
    ag_scope = ActualGanttScope.parse({"plan_ref": v2["plan_ref"]})
    with ag.read_snapshot(version_graphs={v2["version"]: artifact}) as ag_read:
        full_doc, _ = ag.workspace(ag_read, ag_scope, artifact=artifact)
    with ag.read_snapshot() as ag_read:
        exp_doc, _ = ag.export_workspace(ag_read, ag_scope)

    for doc in (full_doc, exp_doc):
        labels = {row["ref"]: row["label"] for row in doc["resources"]}
        assert labels[m2_ref] == "历史二号机-旧名"
        assert labels[o2_ref] == "历史二号工-旧名"
        assert labels[m3_ref] == "发布后新机M3"
        assert labels[o3_ref] == "发布后新工O3"

    csv_bytes, _, _ = actual_gantt_csv(
        exp_doc,
        {"as_of": DAY + "T12:00:00", "snapshot_ref": "snap-a8"},
        admit_actual_gantt_view({}),
    )
    csv_rows = list(csv.DictReader(StringIO(csv_bytes.decode("utf-8-sig"))))
    by_op_csv = {r["工序编号"]: r for r in csv_rows}
    assert by_op_csv[op1_ref]["实际设备"] == "历史二号机-旧名"
    assert by_op_csv[op1_ref]["实际人员"] == "历史二号工-旧名"
    assert by_op_csv[op2_ref]["实际设备"] == "发布后新机M3"
    assert by_op_csv[op2_ref]["实际人员"] == "发布后新工O3"


def test_b5r1_arrangement_segments_export_text_frozen_window_cache_and_version_archive_contract(candidate_case, monkeypatch):
    """锁定 arrangement_segments 四态展开、导出实占/计划段文案区分、frozen_window_ops 读快照缓存与 VersionArchive 构造收紧。"""
    from types import SimpleNamespace

    import pytest

    from core.services.workbench.facts.arrangement_segments import (
        HistorySegment,
        arrangement_segments,
        occupied_segment_dtos,
    )
    from core.services.workbench.facts.history_documents import HistoryDocuments
    from core.services.workbench.facts.version_archive import NO_VERSION_ARCHIVE, VersionArchive
    from core.services.workbench.run.decision_preparation_export import _arrangement_text
    from core.shared.local_datetime import LocalWindow

    t8, t12, t13, t17 = (
        datetime(2026, 9, 9, 8),
        datetime(2026, 9, 9, 12),
        datetime(2026, 9, 9, 13),
        datetime(2026, 9, 9, 17),
    )
    m1 = {"ref": "m1", "label": "M1"}
    o1 = {"ref": "o1", "label": "O1"}
    ot = {"ref": "ot", "label": "OT"}
    hist = (HistorySegment(t8, t12, m1, o1, "rep-1"),)

    # 1. 四态展开：外协空、点事件空、普通预约单计划段、完工种子仅实绩、续占/暂停为实绩+计划且不冒用 report_ref。
    assert arrangement_segments(source="external", retention_reason="none", interval=(t8, t12), machine=None, operator=None, history=()) == ()
    assert arrangement_segments(source="internal", retention_reason="none", interval=(t8, t8), machine=m1, operator=o1, history=()) == ()
    ordinary = arrangement_segments(source="internal", retention_reason="none", interval=(t8, t12), machine=m1, operator=o1, history=())
    assert len(ordinary) == 1 and ordinary[0].role == "planned" and ordinary[0].report_ref is None
    assert occupied_segment_dtos(ordinary) == []
    seed = arrangement_segments(source="internal", retention_reason="report_protected", interval=(t8, t12), machine=m1, operator=o1, history=hist)
    assert [(s.role, s.index, s.report_ref) for s in seed] == [("actual", 0, "rep-1")]
    wip = arrangement_segments(source="internal", retention_reason="wip_continuation", interval=(t13, t17), machine=m1, operator=ot, history=hist)
    assert [(s.role, s.index, s.report_ref) for s in wip] == [("actual", 0, "rep-1"), ("planned", 1, None)]

    # 2. 导出文案区分实占段与计划段。
    text = _arrangement_text({
        "row_ref": "row-1",
        "start": t13.isoformat(),
        "end": t17.isoformat(),
        "machine": m1,
        "operator": ot,
        "source": "internal",
        "occupied_segments": occupied_segment_dtos(wip),
    })
    assert "实占开始" in text and "实占结束" in text
    assert "计划段开始" in text and "计划段结束" in text

    # 3. VersionArchive 构造收紧：只接受 (version, *, source)，NO_VERSION_ARCHIVE 为零版本空归档，deferred 保持惰性。
    assert (NO_VERSION_ARCHIVE.version, NO_VERSION_ARCHIVE.rows, NO_VERSION_ARCHIVE.batches, NO_VERSION_ARCHIVE.deferred) == (0, (), {}, {})
    with pytest.raises(TypeError):
        VersionArchive(1, rows=())  # type: ignore[call-arg]
    read_tables = []

    def fake_table(name):
        read_tables.append(name)
        return []

    arch = VersionArchive(2, source=SimpleNamespace(table=fake_table))
    assert arch.rows == () and arch.batches == {}
    assert "ScheduleDeferredOperations" not in read_tables
    assert arch.deferred == {} and "ScheduleDeferredOperations" in read_tables

    # 4. PlanReadContext.frozen_window_ops 在同一读快照按 (version, window) 缓存复用。
    case = candidate_case
    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "b5r1-cache-adopt-v1")
    calls = []
    orig_scan = HistoryDocuments.frozen_segment_window_ops

    def spy_scan(self, start, end):
        calls.append((start, end))
        return orig_scan(self, start, end)

    monkeypatch.setattr(HistoryDocuments, "frozen_segment_window_ops", spy_scan)
    win = LocalWindow(t8, t12, end_inclusive=False)
    with WorkbenchPlanQueryService(case.conn).read_snapshot() as context:
        assert context.frozen_window_ops(v1["version"], win) == context.frozen_window_ops(v1["version"], win)
        assert context.frozen_window_ops(v1["version"], win) == frozenset()
    assert len(calls) == 1


def _assert_handover_continuation_gantt_e2e(
    payload,
    *,
    plan_ref: str,
    op1_task_ref: str,
    op2_task_ref: str,
    m1_ref: str,
    m2_ref: str,
    o1_ref: str,
    o2_ref: str,
    expected_seg_index,
    expected_tail_start: str,
    expected_tail_end: str,
):
    from tests._support.gantt_current_js import run_current_js

    result = run_current_js(
        r"""
const C = h.module('ActualGanttContract.js');
const M = h.module('ActualGanttModel.js');
const G = h.module('GanttGraph.js');
const PG = h.module('PointGanttModel.js');
const ActualGanttWorkspace = h.module('ActualGanttWorkspace.jsx').default;
const ActualGanttWindow = h.module('ActualGanttWindow.js');
const SessionQuery = h.module('shared/session/query.js');
const { planRef, op1, op2, m1, m2, o1, o2, expectedSegIndex, tailStart, tailEnd } = sourceData;
const admitted = C.workspace(sourceData.payload);
const prepared = M.prepare(admitted.data, admitted.meta.as_of);
const graph = G.create(admitted.data.gantt_graph);
const view = { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null };
const width = 1000;

// 1. machine / operator / batch 三视图均真实画出 1 条关键边，且纵向泳道落 M2/O2/B1、横向时刻精确落尾段终点 15:00。
const laneExpectations = { machine: [m2, m1], operator: [o2, o1], batch: ['B1', null] };
for (const [mode, [goodLane, wrongLane]] of Object.entries(laneExpectations)) {
  const model = M.layoutPrepared(M.selectPrepared(M.groupPrepared(prepared, mode), view), {});
  const points = M.graphLocations(model, graph);
  const paths = G.paths(G.selection(graph, { enabled: true }), model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(points) });
  assert.strictEqual(paths.paths.length, 1, mode + ' view must draw 1 critical edge');
  assert.strictEqual(paths.paths[0].from_task_ref, op1);
  assert.strictEqual(paths.paths[0].to_task_ref, op2);
  const pt1 = points.get(op1);
  const tailBox = expectedSegIndex !== null ? pt1.criticalSegments.get(expectedSegIndex) : pt1.criticalOut;
  const goodRow = model.laneLocations.get(op1).get(goodLane);
  assert(goodRow, mode + ' view has row in target lane');
  assert.strictEqual(tailBox.top, goodRow.top, mode + ' tail anchor top must match target lane row');
  if (wrongLane) {
    const wrongRow = model.laneLocations.get(op1).get(wrongLane);
    assert.notStrictEqual(tailBox.top, wrongRow.top, mode + ' tail anchor must not sit on original planned lane');
  }
  assert.strictEqual(tailBox.start, PG.instant(tailStart));
  assert.strictEqual(tailBox.end, PG.instant(tailEnd));
  const xEnd = (PG.instant(tailEnd) - model.start) / (model.end - model.start) * width;
  const startMatch = /^M([^,]+),([^ ]+)/.exec(paths.paths[0].d);
  assert(startMatch && Math.abs(Number(startMatch[1]) - xEnd) < 0.01, mode + ' edge starts at tail end 15:00');
  assert(Math.abs(Number(startMatch[2]) - (goodRow.top + 81)) < 0.01 || Math.abs(Number(startMatch[2]) - (goodRow.top + 74)) < 0.01,
    mode + ' edge vertically leaves target lane row, got ' + paths.paths[0].d);
}

// 2. 挂载真实 ActualGanttWorkspace：折叠目标泳道 M2（与切到人员视图折叠 O2）后点击关键链详情，断言自动展开并滚到 M2/O2 + 13:00。
const origUseQuery = SessionQuery.useQuery;
SessionQuery.useQuery = () => ({ result: admitted, shown: admitted, loading: false, error: null, status: 'ready', reload() {} });
try {
  for (const [mode, laneId, wrongLaneId, modeLabel] of [['machine', m2, m1, '设备'], ['operator', o2, o1, '人员']]) {
    const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, scope: {} }, onNavigate() {} });
    let tree = await page.settle();
    if (mode !== 'machine') {
      h.walk(tree).find(n => n.type === 'button' && h.text(n) === modeLabel).props.onClick({ currentTarget: {} });
      tree = await page.settle();
    }
    const board = h.walk(tree).find(n => n.props && n.props['data-actual-scroll']).dom;
    // 先记录展开态各泳道行纵坐标，然后折叠目标泳道。
    const fullModel = M.layoutPrepared(M.selectPrepared(M.groupPrepared(prepared, mode), view), {});
    const targetRowTop = fullModel.laneLocations.get(op1).get(laneId).top;
    const wrongRowTop = fullModel.laneLocations.get(op1).get(wrongLaneId).top;
    assert.notStrictEqual(targetRowTop, wrongRowTop);
    // 折叠目标泳道。
    const groupNode = h.walk(tree).find(n => n.props && n.props['data-resource'] === laneId);
    h.walk(groupNode).find(n => n.type === 'button').props.onClick({ currentTarget: {} });
    tree = await page.settle();
    // 选中工序 op1 并打开详情与关键链。
    h.walk(tree).find(n => n.type === 'button' && n.props['aria-controls'] === 'actual-gantt-detail').props.onClick({ currentTarget: {} });
    tree = await page.settle();
    const selectBtn = h.walk(tree).find(n => n.type === 'button' && n.props.className === 'fg-task-select');
    selectBtn.props.onClick({ currentTarget: {} });
    tree = await page.settle();
    const chainDetails = h.walk(tree).find(n => n.type === 'details' && h.text(n).includes('计划关键链'));
    chainDetails.props.onToggle({ currentTarget: { open: true } });
    tree = await page.settle();
    const chainBtns = h.walk(tree).filter(n => n.props && n.props['data-chain-node'] === op1);
    const targetBtn = expectedSegIndex !== null
      ? chainBtns.find(n => n.props['data-chain-segment'] === expectedSegIndex)
      : chainBtns[0];
    assert(targetBtn, mode + ' chain button for tail segment must exist');
    board.scrollTop = 9999;
    board.scrollLeft = 9999;
    targetBtn.props.onClick({ currentTarget: {} });
    tree = await page.settle();
    // 目标泳道已展开。
    const targetGroupAfter = h.walk(tree).find(n => n.props && n.props['data-resource'] === laneId);
    assert.strictEqual(h.walk(targetGroupAfter).find(n => n.type === 'button').props['aria-expanded'], true, mode + ' target lane expanded');
    // 纵向滚到目标泳道（M2/O2），绝不是原计划泳道（M1/O1）；横向滚到尾段 13:00。
    const expectedScrollTop = Math.max(0, targetRowTop - board.clientHeight / 3);
    const wrongScrollTop = Math.max(0, wrongRowTop - board.clientHeight / 3);
    assert(Math.abs(board.scrollTop - expectedScrollTop) < 0.01, mode + ' scrollTop=' + board.scrollTop + ' expected=' + expectedScrollTop + ' wrong=' + wrongScrollTop);
    assert.notStrictEqual(Math.round(board.scrollTop), Math.round(wrongScrollTop));
    const expectedLeftFrac = (PG.instant(tailStart) - fullModel.start) / (fullModel.end - fullModel.start);
    const wrongLeftFrac = (PG.instant(admitted.data.items.find(i => i.task.task_ref === op1).task.start) - fullModel.start) / (fullModel.end - fullModel.start);
    assert(board.scrollLeft > 0 || expectedLeftFrac >= 0);
    assert(Math.abs(expectedLeftFrac - wrongLeftFrac) > 0.01);
    // 验证横向滚动更接近尾段起点 13:00 而非原计划起点 08:00。
    const innerWidth = h.walk(tree).find(n => n.props && n.props.className === 'fg-ticks').props.style.width;
    const { viewport } = ActualGanttWindow.dimensions(board.clientWidth);
    const expectedScrollLeft = expectedLeftFrac * innerWidth - viewport / 3;
    assert(Math.abs(board.scrollLeft - expectedScrollLeft) < 5, mode + ' scrollLeft=' + board.scrollLeft + ' expected=' + expectedScrollLeft);
    page.unmount();
  }
} finally {
  SessionQuery.useQuery = origUseQuery;
}

// 3. 开放报工撤销后（M2/O2 泳道无该工序记录）：画 0 条边且点击关键链提示不可定位、绝不滚去 M1。
const voidedRaw = h.clone(sourceData.payload);
const voidedOp1 = voidedRaw.data.items.find(i => i.task.task_ref === op1);
voidedOp1.execution.reports = voidedOp1.execution.reports.filter(r => r.actual_machine_ref !== m2);
const voidedAdmitted = C.workspace(voidedRaw);
const voidedPrepared = M.prepare(voidedAdmitted.data, voidedAdmitted.meta.as_of);
const voidedGraph = G.create(voidedAdmitted.data.gantt_graph);
for (const mode of ['machine', 'operator']) {
  const vm = M.layoutPrepared(M.selectPrepared(M.groupPrepared(voidedPrepared, mode), view), {});
  const vp = M.graphLocations(vm, voidedGraph);
  const vpaths = G.paths(G.selection(voidedGraph, { enabled: true }), vm, width, { left: 0, top: 0, width, height: vm.height }, { locationIndex: G.locationIndex(vp) });
  assert.strictEqual(vpaths.paths.length, 0, mode + ' after void must draw 0 edges instead of borrowing M1/O1');
}
SessionQuery.useQuery = () => ({ result: voidedAdmitted, shown: voidedAdmitted, loading: false, error: null, status: 'ready', reload() {} });
try {
  const page = h.mount(ActualGanttWorkspace, { initialContext: { plan_ref: planRef, scope: {} }, onNavigate() {} });
  let tree = page.update();
  h.walk(tree).find(n => n.type === 'button' && n.props['aria-controls'] === 'actual-gantt-detail').props.onClick({ currentTarget: {} });
  tree = page.update();
  h.walk(tree).find(n => n.type === 'button' && n.props.className === 'fg-task-select').props.onClick({ currentTarget: {} });
  tree = page.update();
  const chainDetails = h.walk(tree).find(n => n.type === 'details' && h.text(n).includes('计划关键链'));
  chainDetails.props.onToggle({ currentTarget: { open: true } });
  tree = page.update();
  const chainBtns = h.walk(tree).filter(n => n.props && n.props['data-chain-node'] === op1);
  const targetBtn = expectedSegIndex !== null
    ? chainBtns.find(n => n.props['data-chain-segment'] === expectedSegIndex)
    : chainBtns[0];
  targetBtn.props.onClick({ currentTarget: {} });
  tree = page.update();
  assert(h.text(tree).includes('无法定位'), 'Voided tail lane must report unlocatable notice');
  page.unmount();
} finally {
  SessionQuery.useQuery = origUseQuery;
}
return true;
""",
        {
            "payload": payload,
            "planRef": plan_ref,
            "op1": op1_task_ref,
            "op2": op2_task_ref,
            "m1": m1_ref,
            "m2": m2_ref,
            "o1": o1_ref,
            "o2": o2_ref,
            "expectedSegIndex": expected_seg_index,
            "tailStart": expected_tail_start,
            "tailEnd": expected_tail_end,
        },
    )
    assert result["result"] is True


def test_b5r3_actual_gantt_handover_continuation_n0_and_n1_tail_lane_and_scroll_locate(candidate_case):
    """Batch 5 R3 #6 端到端回归：
    1) N=0（无已结束历史、仅 M2/O2 开放报工续占）：后端原计划对照留在 M1/O1 08-12，gantt_graph 交付本版 M2/O2 13-15 预约；
       前端三视图均在 M2/O2/B1 泳道 15:00 画出关键边，折叠后点击详情展开并滚到 M2/O2 + 13:00；撤销开放报工后不借 M1 画假边；
    2) N=1（上午 M1/O1 08-10 历史段 + 下午 M2/O2 13-15 续占尾段）：seg 0 落 M1/O1、seg 1 落 M2/O2，点击尾段滚到 M2/O2 + 13:00。"""
    from core.services.workbench.execution.actual_gantt import ActualGanttService, bind_axis_time
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope

    case = candidate_case
    _set_day_calendar(case)
    _add_m2_o2(case)
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=144000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 50)
    case.conn.commit()

    v1 = _adopt_first(case, case.settings("B1", start_date=DAY, end_date="2026-09-20"), "b5r3-g6-adopt-v1-0001")
    op1_ref, op2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, op2)
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    settings = case.settings("B1", start_date=DAY, end_date="2026-09-20")

    def read_actual(plan_ref: str):
        from core.services.workbench.facts.history_documents import build_official_version_graph_artifact
        from core.services.workbench.plan.queries import (
            open_window_seed_snapshot,
            read_official_version_graph_inputs,
            resolve_plan_versions,
        )

        ver, _ = resolve_plan_versions(case.conn, plan_ref)
        with open_window_seed_snapshot(case.conn) as repo:
            raw_graph, reservations = read_official_version_graph_inputs(repo, ver)
        artifact = build_official_version_graph_artifact(ver, raw_graph, reservations)
        svc = ActualGanttService(case.conn)
        with svc.read_snapshot(version_graphs={ver: artifact}) as scope:
            data, _ = svc.workspace(scope, ActualGanttScope.parse({"plan_ref": plan_ref}), artifact=artifact)
        as_of = DAY + "T13:30:00"
        return {"data": bind_axis_time(data, as_of), "meta": {"as_of": as_of, "snapshot_ref": "snap-r3-g6"}}

    # 1. N=0：仅有 M2/O2 13:00 开放报工 + ETA 15:00，无已结束历史段。
    _report(case, v1["version"], case.op_id, DAY + "T13:00:00", m2_ref, o2_ref, qty=0)
    _set_finish_estimate(case.conn, op1_ref, DAY + "T15:00:00", now=datetime(2026, 9, 9, 13, 30), key="b5r3-g6-n0-eta-0001")
    v2_n0 = _accept_compute_adopt(
        case, settings, now=datetime(2026, 9, 9, 13, 30), run_key="b5r3-g6-n0-run-0001", adopt_key="b5r3-g6-n0-adopt-0001"
    )
    n0_payload = read_actual(v2_n0["plan_ref"])
    n0_items = {i["task"]["operation_ref"]: i["task"] for i in n0_payload["data"]["items"]}
    n0_nodes = {n["operation_ref"]: n for n in n0_payload["data"]["gantt_graph"]["nodes"]}
    assert n0_items[op1_ref]["machine_ref"] == m1_ref and n0_items[op1_ref]["operator_ref"] == o1_ref
    assert "segments" not in n0_nodes[op1_ref]
    assert n0_nodes[op1_ref]["reservation"] == {
        "start": DAY + "T13:00:00",
        "end": DAY + "T15:00:00",
        "machine_ref": m2_ref,
        "operator_ref": o2_ref,
        "retention_reason": "wip_continuation",
    }
    _assert_handover_continuation_gantt_e2e(
        n0_payload,
        plan_ref=v2_n0["plan_ref"],
        op1_task_ref=n0_items[op1_ref]["task_ref"],
        op2_task_ref=n0_items[op2_ref]["task_ref"],
        m1_ref=m1_ref,
        m2_ref=m2_ref,
        o1_ref=o1_ref,
        o2_ref=o2_ref,
        expected_seg_index=None,
        expected_tail_start=DAY + "T13:00:00",
        expected_tail_end=DAY + "T15:00:00",
    )

    # 2. N=1：补录上午 M1/O1 08-10 已结束历史报工（与 13:00 开放报工不重叠），重排采用 v3_n1。
    _report(case, v2_n0["version"], case.op_id, DAY + "T08:00:00", m1_ref, o1_ref, end=DAY + "T10:00:00", qty=50, hours=2.0)
    v3_n1 = _accept_compute_adopt(
        case, settings, now=datetime(2026, 9, 9, 13, 30), run_key="b5r3-g6-n1-run-0001", adopt_key="b5r3-g6-n1-adopt-0001"
    )
    n1_payload = read_actual(v3_n1["plan_ref"])
    n1_items = {i["task"]["operation_ref"]: i["task"] for i in n1_payload["data"]["items"]}
    n1_nodes = {n["operation_ref"]: n for n in n1_payload["data"]["gantt_graph"]["nodes"]}
    assert n1_items[op1_ref]["machine_ref"] == m1_ref and n1_items[op1_ref]["operator_ref"] == o1_ref
    assert len(n1_nodes[op1_ref]["segments"]) == 1
    assert n1_nodes[op1_ref]["reservation"]["machine_ref"] == m2_ref
    assert n1_nodes[op1_ref]["reservation"]["operator_ref"] == o2_ref
    _assert_handover_continuation_gantt_e2e(
        n1_payload,
        plan_ref=v3_n1["plan_ref"],
        op1_task_ref=n1_items[op1_ref]["task_ref"],
        op2_task_ref=n1_items[op2_ref]["task_ref"],
        m1_ref=m1_ref,
        m2_ref=m2_ref,
        o1_ref=o1_ref,
        o2_ref=o2_ref,
        expected_seg_index=1,
        expected_tail_start=DAY + "T13:00:00",
        expected_tail_end=DAY + "T15:00:00",
    )
