"""Batch 1 Shard B contracts: preflight/solver parity, half-open window, worker terminalization, dual-signal diagnostics."""

import json
import logging
from datetime import date, datetime

import pytest
from werkzeug.datastructures import MultiDict

from core.algorithm_contracts.material_release import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
    bound_violation_code,
    end_exceeds_bounds,
    window_deadline_label,
)
from core.models.workbench_preflight import (
    DEFAULT_PREFLIGHT_WINDOW_DAYS,
    default_preflight_date_window,
)
from core.services.workbench.facts.candidate_projection import unplanned_reason_summary
from core.services.workbench.facts.resource_projection import ResourceTaskIndex
from core.services.workbench.facts.run_input_rows import assignable_resource_ids
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import PreflightFacts
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.preflight_support import checked, payload, ref_for
from tests.workbench.preflight_support import pf as pf_fixture  # noqa: F401
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401
from tests.workbench.run_runtime_support import BASE, wait_runtime_idle
from tests.workbench.run_runtime_support import owned_case as _owned_case  # noqa: F401
from tests.workbench.run_runtime_support import runtime_api as _runtime_api  # noqa: F401
from tests.workbench.test_resource_projection import (
    MACHINE,
    at,
    calendar,
    day_calendar,
    instant,
    task,
    task_interval_map,
)
from web.bootstrap import run_compute_process
from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation


def test_preset_inactive_machine_preserves_valid_operator():
    """预设设备停用导致授权缺失时，仅清空无效设备，保留自身有效的预设人员进入单侧自动配对。"""
    machine_id, operator_id = assignable_resource_ids(
        "M_OFF", "O_OK", frozenset({"machine_missing", "machine_authorization_missing"})
    )
    assert machine_id is None
    assert operator_id == "O_OK"

    # 仅设备与人员自身均有效、缺少两者人机授权时，按原规则清除预设人员。
    assert assignable_resource_ids("M_OK", "O_OK", frozenset({"machine_authorization_missing"})) == ("M_OK", None)

    # 人员自身停用/缺技能时，仍独立清除预设人员、保留有效设备。
    assert assignable_resource_ids("M_OK", "O_BAD", frozenset({"operator_skill_missing"})) == ("M_OK", None)


def test_preflight_static_resource_pool_blocking_propagation_and_navigation(pf):
    """前检与求解共用资源池候选原语：缺可用设备池与缺合格授权人机组合均直接阻断、向后序传播、携带维护目标，且不发 auto_assign_not_evaluated。"""
    # 1. 构造缺设备池场景：新工种 OT_NO_MACH 没有任何启用设备；该批次有 2 道工序（op1 阻断 -> op2 级联阻断）。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_NO_MACH", name="无设备工种", category="internal"))
    insert_row(pf.conn, "Batches", dict(batch_id="PF-NOMACH", part_no="P1", quantity=1, ready_status="yes"))
    insert_row(
        pf.conn,
        "BatchOperations",
        dict(op_code="PF-NOMACH-1", batch_id="PF-NOMACH", seq=1, op_type_id="OT_NO_MACH",
             op_type_name="无设备工种", source="internal", setup_hours=0, unit_hours=1),
    )
    insert_row(
        pf.conn,
        "BatchOperations",
        dict(op_code="PF-NOMACH-2", batch_id="PF-NOMACH", seq=2, op_type_id="OT1",
             op_type_name="精加工", source="internal", setup_hours=0, unit_hours=1, machine_id="M1", operator_id="O1"),
    )
    # 2. 构造缺合格授权人机组合场景：工种 OT_NO_OP 有启用设备 M_SOLO，但无具备该工种技能且获授权的人员。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_NO_OP", name="无人机组合工种", category="internal"))
    insert_row(pf.conn, "Machines", dict(machine_id="M_SOLO", name="孤立机", status="active"))
    insert_row(pf.conn, "MachineOpTypes", dict(machine_id="M_SOLO", op_type_id="OT_NO_OP"))
    insert_row(pf.conn, "Batches", dict(batch_id="PF-NOOP", part_no="P1", quantity=1, ready_status="yes"))
    insert_row(
        pf.conn,
        "BatchOperations",
        dict(op_code="PF-NOOP-1", batch_id="PF-NOOP", seq=1, op_type_id="OT_NO_OP",
             op_type_name="无人机组合工种", source="internal", setup_hours=0, unit_hours=1),
    )
    insert_row(
        pf.conn,
        "BatchOperations",
        dict(op_code="PF-NOOP-2", batch_id="PF-NOOP", seq=2, op_type_id="OT1",
             op_type_name="精加工", source="internal", setup_hours=0, unit_hours=1, machine_id="M1", operator_id="O1"),
    )
    pf.conn.commit()

    for batch_id, expected_code, expected_kind in (
        ("PF-NOMACH", "auto_assign_missing_machine_pool", "machine"),
        ("PF-NOOP", "auto_assign_no_operator_combination", "operator"),
    ):
        data = checked(pf, batch_refs=[ref_for(pf.conn, batch_id)], missing_resource_policy="auto_assign")
        assert data["ready_to_schedule"] is False
        assert not any(w["code"] == "auto_assign_not_evaluated" for w in data["warnings"])
        blocker = next(b for b in data["blockers"] if b["code"] == expected_code)
        assert blocker["maintenance_target"]["kind"] == expected_kind
        tasks = {row["sequence"]: row for row in data["tasks"] if row["batch_id"] == batch_id}
        assert tasks[1]["blocked"] is True
        assert any(issue.get("maintenance_target", {}).get("kind") == expected_kind for issue in tasks[1]["issues"])
        assert tasks[2]["status"] == "skipped"
        assert any(issue["code"] == "predecessor_excluded" for issue in tasks[2]["issues"])

    # 3. 后端导航准入放行不带 entity_ref 的基础资料设备/人员维护列表跳转（携带 return_to）。
    nav_payload = {
        "version": 1,
        "view": "process",
        "context": {
            "source": "production",
            "kind": "machine",
            "return_to": {"view": "run", "context": {"start_date": "2026-09-09", "end_date": "2026-09-15"}},
        },
    }
    nav = read_navigation("process", MultiDict({"nav": json.dumps(nav_payload)}))
    assert nav == nav_payload
    with pytest.raises(WorkbenchNavigationInvalid):
        read_navigation(
            "process",
            MultiDict({"nav": json.dumps({"version": 1, "view": "process", "context": {"source": "production", "kind": "invalid_kind"}})}),
        )


def test_half_open_window_boundary_and_fixed_successor_deadline_split():
    """标准半开区间 [W_start, end_dt_exclusive) 边界与固定后道截止拆码契约。"""
    window_end = datetime(2026, 9, 10, 0, 0, 0)
    # 正时长工序恰于 end_dt_exclusive 完工：合法允许。
    assert bound_violation_code(datetime(2026, 9, 9, 16, 0, 0), window_end, end_dt_exclusive=window_end, finish_by=None) is None
    assert end_exceeds_bounds(datetime(2026, 9, 9, 16, 0, 0), window_end, end_dt_exclusive=window_end, finish_by=None) is False
    # 超过 end_dt_exclusive 1 秒：超窗。
    assert bound_violation_code(
        datetime(2026, 9, 9, 16, 0, 0), datetime(2026, 9, 10, 0, 0, 1), end_dt_exclusive=window_end, finish_by=None
    ) == SCHEDULE_WINDOW_EXCEEDED
    # 零时长点落在 end_dt_exclusive：起点 >= end_dt_exclusive 判超窗。
    assert bound_violation_code(window_end, window_end, end_dt_exclusive=window_end, finish_by=None) == SCHEDULE_WINDOW_EXCEEDED
    assert end_exceeds_bounds(window_end, window_end, end_dt_exclusive=window_end, finish_by=None) is True
    # 固定后道截止早于排产窗口止日：独立拆码为 fixed_successor_deadline_exceeded。
    fixed_deadline = datetime(2026, 9, 9, 12, 0, 0)
    code = bound_violation_code(
        datetime(2026, 9, 9, 8, 0, 0), datetime(2026, 9, 9, 14, 0, 0), end_dt_exclusive=window_end, finish_by=fixed_deadline
    )
    assert code == FIXED_SUCCESSOR_DEADLINE_EXCEEDED
    assert window_deadline_label(code, end_dt_exclusive=window_end, finish_by=fixed_deadline) == "2026-09-09 12:00"
    assert window_deadline_label(SCHEDULE_WINDOW_EXCEEDED, end_dt_exclusive=window_end, finish_by=fixed_deadline) == "2026-09-09"
    # 即使 end_dt_exclusive <= finish_by，未裁剪最早完工仍超过 finish_by 证明扩窗也绝无可能赶上固定后道 -> 独立归因固定后道。
    later_fixed = datetime(2026, 9, 10, 12, 0, 0)
    assert (
        bound_violation_code(
            datetime(2026, 9, 10, 8, 0, 0), datetime(2026, 9, 10, 14, 0, 0),
            end_dt_exclusive=window_end, finish_by=later_fixed,
        )
        == FIXED_SUCCESSOR_DEADLINE_EXCEEDED
    )
    # 相反，若未裁剪最早完工 <= finish_by 而仅超过 end_dt_exclusive，扩窗可赶上 -> 归因排产窗口受限。
    assert (
        bound_violation_code(
            datetime(2026, 9, 10, 8, 0, 0), datetime(2026, 9, 10, 11, 0, 0),
            end_dt_exclusive=window_end, finish_by=later_fixed,
        )
        == SCHEDULE_WINDOW_EXCEEDED
    )


def test_default_preflight_window_and_bounded_capacity_overview(pf, monkeypatch):
    """默认 7 天窗口单源工厂 + O(D0+R) 按需前推不冷展开 366 天 + 普通急单不双计 + 外协沿前序传递齐套与越窗跳过纳入。"""
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.run import preflight_capacity

    assert DEFAULT_PREFLIGHT_WINDOW_DAYS == 7
    assert default_preflight_date_window(date(2026, 9, 9)) == ("2026-09-09", "2026-09-15")

    # 0. 验证人员独立夜班日历与效率折算（seed_resources 在 2026-09-09 为 O1 设 23:15-07:45 普通班、效率 0.625 -> 0.75h × 0.625 = 0.46875 -> 0.47 标准小时）。
    svc = PreflightService(pf.conn)
    pf.conn.execute("UPDATE BatchOperations SET unit_hours=8, setup_hours=0 WHERE batch_id='PF-0000'")
    pf.conn.commit()
    night_ov = svc.evaluate_input(
        payload(pf, start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert night_ov["nominal_window_supply_hours"] == 0.47

    # 清除 seed_resources 的夜班特例并设标准 8h/日班表（08:00-16:00），验证 O(D0+R)、不双计与外协链（底盘 B1 未齐套被排除不应污染推荐止日）。
    pf.conn.execute("DELETE FROM WorkCalendar")
    pf.conn.execute("DELETE FROM OperatorCalendar")
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    pf.conn.commit()

    # 1. 制造超过 1 天名义供给（单机单班 8h）的大工时批次（PF-0000 quantity=3，单件 8h -> 24h），验证仅按需前推 O(D0+R) 天而不冷展开 366 天。
    probed_days = set()
    orig_effective = CalendarEngine.effective_day_segments

    def spy_effective(self, day, *, operator_id):
        probed_days.add(day)
        return orig_effective(self, day, operator_id=operator_id)

    monkeypatch.setattr(CalendarEngine, "effective_day_segments", spy_effective)
    req = payload(pf, start_date="2026-09-09", end_date="2026-09-09")
    prepared = svc.evaluate_input(req, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 0, 0))
    overview = prepared.data["capacity_overview"]
    assert overview["evaluated"] is True
    assert overview["sufficient"] is False
    assert overview["required_internal_hours"] >= 24.0
    assert overview["recommended_end_date"] == "2026-09-11"
    assert len(probed_days) <= 5, f"应仅按需前推 O(D0+R) 天，实际展开 {len(probed_days)} 天"
    assert not ({"parallel_slots", "probe_limit_reached", "reason"} & set(overview))
    assert any(w["code"] == "capacity_window_insufficient" for w in prepared.data["warnings"])
    assert prepared.data["ready_to_schedule"] is True
    monkeypatch.setattr(CalendarEngine, "effective_day_segments", orig_effective)

    # 2. 普通批 + 急单批共享唯一物理设备/人员（单日 8h）：6h + 6h = 12h > 8h 不得双计成 16h。
    insert_row(pf.conn, "Batches", dict(batch_id="PF-NORM", part_no="P1", quantity=1, priority="normal", ready_status="yes"))
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-NORM-1", batch_id="PF-NORM", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=6, machine_id="M1", operator_id="O1"),
    )
    insert_row(pf.conn, "Batches", dict(batch_id="PF-RUSH", part_no="P1", quantity=1, priority="urgent", ready_status="yes"))
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-RUSH-1", batch_id="PF-RUSH", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=6, machine_id="M1", operator_id="O1"),
    )
    # 3. 越窗齐套日 + 串行自制班表下界 + 后续外协链：ready_date=2026-09-12（周六），
    #    未设周六开班时周一 09-14 08:00-09:00 完成 1h 自制 + 3 天外协 -> 2026-09-17 09:00 -> 建议止日 2026-09-17；
    #    显式设周六开班 08:00-16:00 时周六 09-12 08:00-09:00 完成 1h 自制 + 3 天外协 -> 2026-09-15 09:00 -> 建议止日 2026-09-15。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_EXT", name="热处理", category="external"))
    insert_row(pf.conn, "Suppliers", dict(supplier_id="SUP_CAP", name="热处理厂"))
    insert_row(pf.conn, "WorkbenchSupplierOpTypes", dict(supplier_id="SUP_CAP", op_type_id="OT_EXT"))
    insert_row(pf.conn, "Parts", dict(part_no="P_EXT_CAP", part_name="外协测试件"))
    insert_row(
        pf.conn, "PartOperations",
        dict(part_no="P_EXT_CAP", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=1, status="active"),
    )
    tpl_ext_id = pf.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,status) "
        "VALUES ('P_EXT_CAP',2,'OT_EXT','热处理','external','SUP_CAP',3,'active')"
    ).lastrowid
    tpl_ext_ref = pf.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
        (str(tpl_ext_id),),
    ).fetchone()[0]
    insert_row(
        pf.conn, "Batches",
        dict(batch_id="PF-EXT-LATE", part_no="P_EXT_CAP", quantity=1, priority="normal", ready_status="yes", ready_date="2026-09-12"),
    )
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-EXT-LATE-1", batch_id="PF-EXT-LATE", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=1, machine_id="M1", operator_id="O1"),
    )
    ext_op_id = pf.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('PF-EXT-LATE-2','PF-EXT-LATE',2,'OT_EXT','热处理','external','SUP_CAP',3)"
    ).lastrowid
    pf.conn.execute(
        "INSERT INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,"
        "template_status,template_operation_ref,origin,captured_at) VALUES (?,?,?,?,?,?,?,?)",
        (ext_op_id, "P_EXT_CAP", 2, tpl_ext_id, "active", tpl_ext_ref, "template_copy", "2026-09-09 08:00:00"),
    )
    pf.conn.commit()

    shared_req = payload(
        pf,
        batch_refs=[ref_for(pf.conn, "PF-NORM"), ref_for(pf.conn, "PF-RUSH")],
        start_date="2026-09-09",
        end_date="2026-09-09",
    )
    shared_ov = svc.evaluate_input(shared_req, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 0, 0)).data["capacity_overview"]
    assert shared_ov["sufficient"] is False
    assert shared_ov["nominal_window_supply_hours"] == 8.0
    assert shared_ov["recommended_end_date"] == "2026-09-10"

    ext_req = payload(
        pf,
        batch_refs=[ref_for(pf.conn, "PF-EXT-LATE")],
        start_date="2026-09-09",
        end_date="2026-09-10",
    )
    ext_ov = svc.evaluate_input(ext_req, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 0, 0)).data["capacity_overview"]
    assert ext_ov["sufficient"] is False
    assert ext_ov["recommended_end_date"] == "2026-09-17"

    # 显式设 2026-09-12（周六）开班 08:00-16:00：1h 自制当日 09:00 完工 + 3 天外协 -> 2026-09-15。
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date,day_type,periods_json,efficiency,allow_normal,allow_urgent,remark) "
        "VALUES ('2026-09-12','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','yes','周六加班')"
    )
    pf.conn.commit()
    ext_sat_ov = svc.evaluate_input(ext_req, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 0, 0)).data["capacity_overview"]
    assert ext_sat_ov["sufficient"] is False
    assert ext_sat_ov["recommended_end_date"] == "2026-09-15"
    pf.conn.execute("DELETE FROM WorkCalendar WHERE date='2026-09-12'")
    pf.conn.commit()

    # 写锁复核路径传入 expected_scope 时，严禁计算 capacity_overview。
    with PreflightFacts.open(pf.conn) as facts:
        locked_prepared = svc.evaluate_prepared(
            prepared.run_input,
            facts=facts,
            material_day="2026-09-09",
            evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
            expected_scope=(prepared.baseline["version"], tuple(prepared.data["chassis_batch_refs"])),
        )
    assert "capacity_overview" not in locked_prepared.data

    # 窗口跨度超过 MAX_CALENDAR_DATES 时安全返回 {"evaluated": False}，不带多余 reason。
    monkeypatch.setattr(preflight_capacity, "MAX_CALENDAR_DATES", 5)
    wide_req = payload(pf, start_date="2026-09-09", end_date="2026-09-20")
    wide_prepared = svc.evaluate_input(wide_req, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 8, 0, 0))
    assert wide_prepared.data["capacity_overview"] == {"evaluated": False}


def test_worker_deterministic_business_failure_terminalizes_and_logs_info(runtime_api, caplog):
    """真实短窗口（1 个 8h 工作日排 3×8h=24h）触发 0 候选：线程与 spawn 子进程均定型为 RejectedRunResult、落盘 failed、记 INFO 且零 ERROR 日志。"""
    from core.models.workbench_run_compute import RejectedRunResult
    from core.services.workbench.run.worker import compute_archived_run
    from data.repositories.workbench_run_repo import DECISION_BASELINE_FIELDS, WorkbenchRunRepository

    client, case, runtime = runtime_api
    # 1 个 8h 工作日（2026-09-09）排 3 件 × 8h = 24h 自制工序，真实求解器必然产出 0 条可发布结果。
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=8 WHERE id=?", (case.op_id,))
    case.conn.commit()
    short_window = case.settings("B1", start_date="2026-09-09", end_date="2026-09-09")

    for mode, runner, key in (
        ("thread", None, "real-short-window-thread-01"),
        ("process", run_compute_process.run_compute_in_process, "real-short-window-process-02"),
    ):
        runtime._compute_runner = runner
        pf_resp = client.post(BASE + "/preflight", json=short_window)
        assert pf_resp.status_code == 200, pf_resp.get_json()
        input_ref = pf_resp.get_json()["data"]["input_ref"]
        preview = client.post(BASE + "/runs/preview", json={"input_ref": input_ref})
        assert preview.status_code == 200, preview.get_json()
        write_token = preview.get_json()["data"]["write_context"]["write_token"]
        caplog.clear()
        with caplog.at_level(logging.INFO):
            resp = client.post(BASE + "/runs", json={"input_ref": input_ref, "write_token": write_token, "request_key": key})
            assert resp.status_code == 202, (mode, resp.get_json())
            run_ref = resp.get_json()["run_ref"]
            assert wait_runtime_idle(runtime, 30), mode
        final = client.get(BASE + "/runs/" + run_ref).get_json()["data"]
        assert final["state"] == "failed", (mode, final)
        assert final["error"]["code"] == "schedule_window_exceeded", (mode, final)
        error_logs = [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
        info_logs = [rec for rec in caplog.records if rec.levelno == logging.INFO and run_ref in rec.getMessage()]
        assert error_logs == [], (mode, [rec.getMessage() for rec in error_logs])
        assert info_logs, mode

        # 直接核验线程出口与 spawn 子进程出口对同一归档均返回定型 RejectedRunResult。
        repo = WorkbenchRunRepository(case.conn)
        row = repo.get(run_ref)
        baseline = repo.decision_read_model(run_ref, DECISION_BASELINE_FIELDS)
        direct = compute_archived_run(row, baseline) if runner is None else runner(row, baseline)
        assert isinstance(direct, RejectedRunResult)
        assert direct.result_body.state == "failed"
        assert direct.result_body.error["code"] == "schedule_window_exceeded"


def test_dual_signal_weekend_spanning_vs_downtime_reservation_and_partial_summary():
    """跨周末正常计划预约双信号恒为 False；整道落入已知停机/休息日的预约命中 zero_capacity_reservation=True；班外实绩命中 off_shift_actual_work=True。"""
    fri, sat, sun, mon, tue = "2026-09-11", "2026-09-12", "2026-09-13", "2026-09-14", "2026-09-15"
    saved = calendar(
        day_calendar(at("00:00:00", fri), at("00:00:00", sat), [(at("08:00:00", fri), at("16:00:00", fri))]),
        day_calendar(at("00:00:00", sat), at("00:00:00", sun), []),
        day_calendar(at("00:00:00", sun), at("00:00:00", mon), []),
        day_calendar(at("00:00:00", mon), at("00:00:00", tue), [(at("08:00:00", mon), at("16:00:00", mon))]),
    )
    # 1) 正常跨周末计划预约（周五 15:00 -> 周一 10:00）：周五、周六、周日、周一及整窗双信号均为确定 False。
    spanning_rows = [task("span", "op:span", at("15:00:00", fri), at("10:00:00", mon))]
    span_idx = ResourceTaskIndex(
        spanning_rows, instant(at("00:00:00", fri)), instant(at("00:00:00", tue)),
        task_intervals=task_interval_map(spanning_rows),
    )
    whole, days = span_idx.window_with_days(MACHINE, saved)
    assert (whole["off_shift_actual_work"], whole["zero_capacity_reservation"]) == (False, False)
    assert [(d["off_shift_actual_work"], d["zero_capacity_reservation"]) for d in days] == [(False, False)] * 4

    # 2) 整道落入已知休息/停机时段（周六 09:00-11:00）+ 班外实绩（周五 20:00-21:00）：双信号精准正交。
    mixed_rows = [
        task("act", "op:act", at("20:00:00", fri), at("21:00:00", fri), segment_index=0),
        task("downtime-res", "op:dt", at("09:00:00", sat), at("11:00:00", sat)),
    ]
    mixed_idx = ResourceTaskIndex(
        mixed_rows, instant(at("00:00:00", fri)), instant(at("00:00:00", tue)),
        task_intervals=task_interval_map(mixed_rows),
        actual_occupancy_refs=frozenset({("act", 0)}),
    )
    m_whole, m_days = mixed_idx.window_with_days(MACHINE, saved)
    assert (m_whole["off_shift_actual_work"], m_whole["zero_capacity_reservation"]) == (True, True)
    assert [(d["off_shift_actual_work"], d["zero_capacity_reservation"]) for d in m_days] == [
        (True, False), (False, True), (False, False), (False, False),
    ]

    # 3) partial 候选未排原因汇总：4 类窗口截断码（含 disposition 的 ready_after_window / material_after_window）均置 has_window_truncation=True。
    solver_dispositions = {
        "op-ref-10": {
            "op_id": 10,
            "operation_ref": "op-ref-10",
            "status": "eligible",
            "predecessor_refs": [],
            "issues": [],
        },
        "op-ref-20": {
            "op_id": 20,
            "operation_ref": "op-ref-20",
            "status": "eligible",
            "predecessor_refs": [],
            "issues": [],
        },
    }
    for code in ("schedule_window_exceeded", "auto_assign_window_blocked"):
        trunc = unplanned_reason_summary(
            {"summary": {"failure_details": [
                {"op_id": 10, "code": code},
                {"op_id": 20, "code": "fixed_successor_deadline_exceeded"},
            ]}},
            solver_dispositions,
            missing_resource_policy="auto_assign",
            scheduled_op_ids=frozenset(),
            closed_out_op_ids=frozenset(),
            hard_reason_by_op={},
            group_by_op_id={},
        )
        assert trunc["has_window_truncation"] is True
        assert {item["code"] for item in trunc["items"]} == {code, "fixed_successor_deadline_exceeded"}

    for disp_code in ("ready_after_window", "material_after_window"):
        disp_trunc = unplanned_reason_summary(
            {"summary": {"failure_details": []}},
            {
                "op-ref-1": {
                    "op_id": 30,
                    "operation_ref": "op-ref-1",
                    "status": "skipped",
                    "predecessor_refs": [],
                    "issues": [{"code": disp_code, "message": "晚于止日"}],
                }
            },
            missing_resource_policy="auto_assign",
            scheduled_op_ids=frozenset(),
            closed_out_op_ids=frozenset(),
            hard_reason_by_op={},
            group_by_op_id={},
        )
        assert disp_trunc["has_window_truncation"] is True
        assert [item["code"] for item in disp_trunc["items"]] == [disp_code]

    no_trunc = unplanned_reason_summary(
        {"summary": {"failure_details": [{"op_id": 20, "code": "fixed_successor_deadline_exceeded"}]}},
        {"op-ref-20": solver_dispositions["op-ref-20"]},
        missing_resource_policy="auto_assign",
        scheduled_op_ids=frozenset(),
        closed_out_op_ids=frozenset(),
        hard_reason_by_op={},
        group_by_op_id={},
    )
    assert no_trunc["has_window_truncation"] is False
    assert [item["code"] for item in no_trunc["items"]] == ["fixed_successor_deadline_exceeded"]


def test_replan_input_makespan_comparability_and_bilateral_zero_capacity_filter(candidate_case):
    """验证 /decision 与 /decision/summary 交付 replan_input、结案批次共存时 makespan_hours 可比、以及双侧零容量预约快筛。"""
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_run_decision_resource_api import DAY, api, decision, resource_document

    case = candidate_case
    # 批次 B1 已结案完工并留在 v1 正式计划，批次 B2 为活跃待排批次。
    case.batch("B2")
    op_b2 = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=2)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": DAY + "T08:00:00", "end_time": DAY + "T09:00:00"},
            {"op_id": op_b2, "machine_id": "M1", "operator_id": "O1",
             "start_time": DAY + "T09:00:00", "end_time": DAY + "T11:00:00"},
        ],
    )
    case.conn.commit()
    # B1 报工完工（早于排产起日 2026-09-10 结案）。
    b1_qty = case.conn.execute("SELECT quantity FROM Batches WHERE batch_id='B1'").fetchone()[0]
    assert case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            b1_qty,
            actual_start=DAY + "T08:00:00",
            actual_end=DAY + "T09:00:00",
            effective_processing_hours=1.0,
        ),
    )["result"] == "committed"
    # 排产起日设为 2026-09-10，使 B1 成为已结案批次、B2 为活跃批次。
    settings = case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-12")
    accepted = case.accept(key="replan-makespan-01", settings=settings)
    result = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 8, 0, 0)).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result["state"] == "complete", result
    run_ref = accepted["run_ref"]
    cand_ref = result["candidates"][0]["candidate_ref"]

    client, _ = api(case)
    for endpoint in ("decision", "summary"):
        path = (
            f"/api/workbench/v1/scheduling/runs/{run_ref}/decision"
            if endpoint == "decision"
            else f"/api/workbench/v1/scheduling/runs/{run_ref}/decision/summary"
        )
        resp = client.get(path, query_string={"comparison_mode": "admission_official", "selected_candidate_ref": cand_ref})
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()["data"]
        replan = body["replan_input"]
        assert replan["start_date"] == "2026-09-10" and replan["end_date"] == "2026-09-12"
        assert set(replan["batch_refs"]) == {case.ref("batch", "B1"), case.ref("batch", "B2")}
        selected = next(c for c in body["candidates"] if c["candidate_ref"] == cand_ref)
        # B1 已结案、B2 双方都排入 -> makespan_hours 参与比较的非结案有效工序集合相同 -> comparable。
        assert selected["deltas"]["makespan_hours"]["state"] == "comparable", selected["deltas"]["makespan_hours"]

    # 双侧零容量快筛：构造对照侧（before）有零容量预约而所选侧（after）无零容量预约，验证无侧别快筛命中。
    case.conn.execute("INSERT INTO Operators(operator_id, name, status) VALUES ('O2', 'Operator 2', 'active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M1')")
    # 2026-09-12（周六休息日，0 容量）：v2 正式计划把 op_b2 排在周六 09:00-11:00（before 零容量预约），新排产选 2026-09-10..12 排到周四 08:00-10:00（after 非零容量）。
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": op_b2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-12T09:00:00", "end_time": "2026-09-12T11:00:00"},
        ],
    )
    case.conn.commit()
    accepted2 = case.accept(key="bilateral-zero-cap-02", settings=case.settings("B2", start_date="2026-09-10", end_date="2026-09-12"))
    res2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 8, 0, 0)).execute(
        accepted2["run_ref"], admit_claim=nullcontext(True)
    )
    assert res2["state"] == "complete", res2
    run_ref2 = accepted2["run_ref"]
    cand_ref2 = res2["candidates"][0]["candidate_ref"]
    filtered = resource_document(
        client,
        run_ref2,
        selected_candidate_ref=cand_ref2,
        comparison_mode="admission_official",
        resource_kind="machine",
        pressure_filter="zero_capacity_reservation",
    )["data"]
    assert [row["resource_ref"] for row in filtered["items"]] == [case.ref("machine", "M1")]
    item = filtered["items"][0]
    assert item["before"]["zero_capacity_reservation"] is True and item["after"]["zero_capacity_reservation"] is False
    # 同条件在小时子窗（周六 08:00-12:00）同样命中对照侧零容量预约。
    hour_filtered = resource_document(
        client,
        run_ref2,
        selected_candidate_ref=cand_ref2,
        comparison_mode="admission_official",
        resource_kind="machine",
        grain="hour",
        display_start="2026-09-12T08:00:00",
        display_end="2026-09-12T12:00:00",
        pressure_filter="zero_capacity_reservation",
    )["data"]
    assert [row["resource_ref"] for row in hour_filtered["items"]] == [case.ref("machine", "M1")]
    # 确认 decision() 查询正常返回。
    assert decision(client, run_ref2, comparison_mode="admission_official", selected_candidate_ref=cand_ref2)["ok"] is True
    assert item["filter_summary"]["matched_sides"] == ["before"]
    assert hour_filtered["items"][0]["filter_summary"]["matched_sides"] == ["before"]


def test_r2_preflight_topology_efficiency_priority_and_zero_calendar_read(pf, monkeypatch):
    """R2 B1：
    1. 真实依赖拓扑拒收非窗口阻断后道（设备池阻断后标的 predecessor_excluded 不回收进产能估算）；
    2. 班段效率（150% -> 12h / 80% -> 6.4h）与优先级（仅普通班段不填急件缺口）名义标准小时核算；
    3. 停用或不适配设备不误报人员缺授权；
    4. 纯外协范围零全局日历读取。"""
    from core.services.workbench.run.preflight_facts import PreflightFacts as PFFacts

    svc = PreflightService(pf.conn)
    pf.conn.execute("DELETE FROM WorkCalendar")
    pf.conn.execute("DELETE FROM OperatorCalendar")
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )

    # 1. 阻断前道（缺设备池）+ 后道（predecessor_excluded）：后道绝不计入 required_internal_hours。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_BLK_R2", name="阻断工种", category="internal"))
    insert_row(pf.conn, "Batches", dict(batch_id="PF-BLK-R2", part_no="P1", quantity=1, ready_status="yes"))
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-BLK-R2-1", batch_id="PF-BLK-R2", seq=1, op_type_id="OT_BLK_R2",
             op_type_name="阻断工种", source="internal", setup_hours=0, unit_hours=10),
    )
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-BLK-R2-2", batch_id="PF-BLK-R2", seq=2, op_type_id="OT1",
             op_type_name="精加工", source="internal", setup_hours=0, unit_hours=20, machine_id="M1", operator_id="O1"),
    )
    # 2. 效率与急件隔离夹具。
    insert_row(pf.conn, "Batches", dict(batch_id="PF-EFF-N", part_no="P1", quantity=1, priority="normal", ready_status="yes"))
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-EFF-N-1", batch_id="PF-EFF-N", seq=1, op_type_id="OT1",
             op_type_name="精加工", source="internal", setup_hours=0, unit_hours=10, machine_id="M1", operator_id="O1"),
    )
    insert_row(pf.conn, "Batches", dict(batch_id="PF-EFF-U", part_no="P1", quantity=1, priority="urgent", ready_status="yes"))
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-EFF-U-1", batch_id="PF-EFF-U", seq=1, op_type_id="OT1",
             op_type_name="精加工", source="internal", setup_hours=0, unit_hours=2, machine_id="M1", operator_id="O1"),
    )
    # 3. 停用设备 M_INACT_R2（不给 O1 授权）-> 仅报 machine_missing，不误报 machine_authorization_missing。
    insert_row(pf.conn, "Machines", dict(machine_id="M_INACT_R2", name="停用机", status="inactive"))
    insert_row(pf.conn, "MachineOpTypes", dict(machine_id="M_INACT_R2", op_type_id="OT1"))
    # 4. 纯外协批次。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_EXT_R2", name="纯外协", category="external"))
    insert_row(pf.conn, "Suppliers", dict(supplier_id="SUP_R2", name="外协厂"))
    insert_row(pf.conn, "WorkbenchSupplierOpTypes", dict(supplier_id="SUP_R2", op_type_id="OT_EXT_R2"))
    insert_row(pf.conn, "Parts", dict(part_no="P_ONLY_EXT_R2", part_name="纯外协件"))
    tpl_id = pf.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,status) "
        "VALUES ('P_ONLY_EXT_R2',1,'OT_EXT_R2','纯外协','external','SUP_R2',2,'active')"
    ).lastrowid
    tpl_ref = pf.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
        (str(tpl_id),),
    ).fetchone()[0]
    insert_row(pf.conn, "Batches", dict(batch_id="PF-ONLY-EXT", part_no="P_ONLY_EXT_R2", quantity=1, ready_status="yes"))
    op_ext_id = pf.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('PF-ONLY-EXT-1','PF-ONLY-EXT',1,'OT_EXT_R2','纯外协','external','SUP_R2',2)"
    ).lastrowid
    pf.conn.execute(
        "INSERT INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,"
        "template_status,template_operation_ref,origin,captured_at) VALUES (?,?,?,?,?,?,?,?)",
        (op_ext_id, "P_ONLY_EXT_R2", 1, tpl_id, "active", tpl_ref, "template_copy", "2026-09-09 08:00:00"),
    )
    pf.conn.commit()

    # 断言 1：阻断前道后道不计入容量。
    blk_ov = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-BLK-R2")], start_date="2026-09-09", end_date="2026-09-09", missing_resource_policy="auto_assign"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert blk_ov["required_internal_hours"] == 0.0
    assert blk_ov["sufficient"] is True

    # 断言 2a：150% 效率 8h -> 12 标准小时（10h 普通单日满足）。
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date,day_type,periods_json,efficiency,allow_normal,allow_urgent,remark) "
        "VALUES ('2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.5,'yes','no','150%普通班')"
    )
    pf.conn.commit()
    eff150 = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-EFF-N")], start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert eff150["nominal_window_supply_hours"] == 12.0
    assert eff150["sufficient"] is True

    # 断言 2b：当日仅允许普通件（allow_urgent='no'），急件 PF-EFF-U（2h）不能被普通班填补，须推到次日 2026-09-10。
    urg_sep = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-EFF-N"), ref_for(pf.conn, "PF-EFF-U")], start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert urg_sep["sufficient"] is False
    assert urg_sep["recommended_end_date"] == "2026-09-10"

    # 断言 2c：80% 效率 8h -> 6.4 标准小时。
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkCalendar(date,day_type,periods_json,efficiency,allow_normal,allow_urgent,remark) "
        "VALUES ('2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',0.8,'yes','yes','80%班')"
    )
    pf.conn.commit()
    eff80 = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-EFF-N")], start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert eff80["nominal_window_supply_hours"] == 6.4
    assert eff80["sufficient"] is False

    # 断言 3：停用设备 M_INACT_R2 不误报 machine_authorization_missing。
    with PFFacts.open(pf.conn) as facts:
        checks = facts.checks()
        res_codes = [item["code"] for item in checks.resources(
            {"source": "internal", "op_type_id": "OT1", "machine_id": "M_INACT_R2", "operator_id": "O1"}
        )]
        assert res_codes == ["machine_missing"]

    # 断言 4：纯外协范围零全局班表读取（facts.calendar 零调用）。
    cal_calls = []
    orig_cal = PFFacts.calendar
    monkeypatch.setattr(PFFacts, "calendar", lambda self, ops: (cal_calls.append(ops), orig_cal(self, ops))[1])
    ext_only_ov = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-ONLY-EXT")], start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert cal_calls == []
    assert ext_only_ov["sufficient"] is False
    assert ext_only_ov["recommended_end_date"] == "2026-09-10"


def test_r2_unscheduled_reason_parity_worker_no_redecode_and_cross_window_precompute(candidate_case, monkeypatch):
    """R2 B2 + B3：
    1. 零行拒绝与 partial 原因码同源：dispositions 里的 ready_after_window / machine_missing / predecessor_excluded 均保留精确原义；
    2. worker 业务拒绝复用已准入归档构造历史摘要，不再调用 prepare_terminal_without_results_from_row 二次解码；
    3. 归档跨窗计划预约在预存四表默认关注线（0.9）与切换关注线（0.8）即时读下 zero_capacity_reservation 完全一致。"""
    from contextlib import nullcontext

    from core.services.scheduler.run.schedule_persistence_errors import no_actionable_schedule_rejection
    from core.services.workbench.run import worker as worker_mod
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.test_run_decision_resource_api import api, resource_document

    # 1. 同源未排原因分类：machine_missing 与 predecessor_excluded 不折成“其他原因未排入”，零行拒绝也能识别 dispositions 里的 ready_after_window。
    summary = unplanned_reason_summary(
        {"summary": {"failure_details": []}},
        {
            "op-1": {
                "op_id": 1,
                "operation_ref": "op-1",
                "status": "skipped",
                "predecessor_refs": [],
                "issues": [{"code": "machine_missing", "message": "缺设备"}],
            },
            "op-2": {
                "op_id": 2,
                "operation_ref": "op-2",
                "status": "skipped",
                "predecessor_refs": ["op-1"],
                "issues": [{"code": "predecessor_excluded", "message": "前道未排"}],
            },
        },
        missing_resource_policy="exclude",
        scheduled_op_ids=frozenset(),
        closed_out_op_ids=frozenset(),
        hard_reason_by_op={},
        group_by_op_id={},
    )
    labels_by_code = {item["code"]: item["label"] for item in summary["items"]}
    assert labels_by_code["machine_missing"] != "其他原因未排入"
    assert labels_by_code["predecessor_excluded"] != "其他原因未排入"
    assert summary["has_window_truncation"] is False
    code, _msg, _issues = no_actionable_schedule_rejection(
        operations=[],
        missing_internal_resource_op_ids=set(),
        failure_details=(),
        dispositions=[{
            "op_id": 1,
            "operation_ref": "op-1",
            "status": "skipped",
            "predecessor_refs": [],
            "issues": [{"code": "ready_after_window", "message": "晚于止日"}],
        }],
        missing_resource_policy="auto_assign",
        closed_out_op_ids=frozenset(),
        hard_reason_by_op={},
        group_by_op_id={},
    )
    assert code == SCHEDULE_WINDOW_EXCEEDED

    # 2. worker 业务拒绝零二次解码（prepare_terminal_without_results_from_row 0 调用）。
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=8 WHERE id=?", (case.op_id,))
    case.conn.commit()
    accepted = case.accept(key="r2-no-redecode-01", settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-09"))
    redecode_calls = []
    monkeypatch.setattr(
        worker_mod,
        "prepare_terminal_without_results_from_row",
        lambda *a, **kw: redecode_calls.append((a, kw)),
    )
    res = worker_mod.WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert res["state"] == "failed" and res["error"]["code"] == SCHEDULE_WINDOW_EXCEEDED
    assert redecode_calls == []

    # 3. 跨窗计划预约同源交付：v1 正式计划在周六 2026-09-12 22:00 到周日 2026-09-13 02:00（跨出 2026-09-10..12 默认显示窗、
    #    且周六/周日均为归档确认 0 容量休息日），验证预存默认关注线（0.9）与切换关注线（0.8）的 before.zero_capacity_reservation 均为 True。
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=2 WHERE id=?", (case.op_id,))
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-12T22:00:00", "end_time": "2026-09-13T02:00:00"},
        ],
    )
    case.conn.commit()
    accepted_cw = case.accept(
        key="r2-cross-window-precompute-01",
        settings=case.settings("B1", start_date="2026-09-10", end_date="2026-09-12"),
    )
    res_cw = worker_mod.WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 8, 0, 0)).execute(
        accepted_cw["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_cw["state"] == "complete", res_cw
    client, _ = api(case)
    cw_run = accepted_cw["run_ref"]
    cw_cand = res_cw["candidates"][0]["candidate_ref"]
    default_doc = resource_document(
        client, cw_run, selected_candidate_ref=cw_cand, comparison_mode="admission_official",
        resource_kind="machine", pressure_threshold=0.9,
    )["data"]
    switched_doc = resource_document(
        client, cw_run, selected_candidate_ref=cw_cand, comparison_mode="admission_official",
        resource_kind="machine", pressure_threshold=0.8,
    )["data"]
    m1_ref = case.ref("machine", "M1")
    default_m1 = next(row for row in default_doc["items"] if row["resource_ref"] == m1_ref)
    switched_m1 = next(row for row in switched_doc["items"] if row["resource_ref"] == m1_ref)
    assert default_m1["before"]["zero_capacity_reservation"] is True
    assert switched_m1["before"]["zero_capacity_reservation"] is True
    assert default_doc["summary"]["before"]["zero_capacity_reservation_count"] == 1
    assert switched_doc["summary"]["before"]["zero_capacity_reservation_count"] == 1


def test_r3_a1_a2_preflight_expandable_criterion_budget_cache_and_combo_grouping(pf, monkeypatch):
    """R3 A1 + A2 + B 档回归：
    1. 晚齐套且静态设备池为空：前检不捞回产能、不推荐无效扩窗止日，且工序详情保留完整原因列表；
    2. 串行推进与累计供给共用统一预算与 (自然日, 人员) 班段缓存（零 add_effective_hours 调用，每 (day, oid) 至多投影 1 次）；
    3. 同约束 (op_type_id, eff_machine, eff_operator) 多道工序仅调用 1 次 matching_pairs；
    4. 离岗人员仅报 operator_missing，不叠加技能与设备授权缺口。"""
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.run.input_execution import ProvenAutoPairChecker

    svc = PreflightService(pf.conn)
    pf.conn.execute("DELETE FROM WorkCalendar")
    pf.conn.execute("DELETE FROM OperatorCalendar")
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )

    # 1. 晚齐套 + 无可用设备池工种 OT_R3_EMPTY。
    insert_row(pf.conn, "OpTypes", dict(op_type_id="OT_R3_EMPTY", name="空池工种", category="internal"))
    insert_row(
        pf.conn, "Batches",
        dict(batch_id="PF-R3-EMPTY", part_no="P1", quantity=1, ready_status="yes", ready_date="2026-09-15"),
    )
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-R3-EMPTY-1", batch_id="PF-R3-EMPTY", seq=1, op_type_id="OT_R3_EMPTY",
             op_type_name="空池工种", source="internal", setup_hours=0, unit_hours=10),
    )

    # 2. 同约束多道工序（5 道同 OT1 + 无固定设备人员），检验 matching_pairs 单次求值与 (day, oid) 零重复投影。
    insert_row(pf.conn, "Batches", dict(batch_id="PF-R3-BULK", part_no="P1", quantity=1, ready_status="yes"))
    for seq in range(1, 6):
        insert_row(
            pf.conn, "BatchOperations",
            dict(op_code=f"PF-R3-BULK-{seq}", batch_id="PF-R3-BULK", seq=seq, op_type_id="OT1",
                 op_type_name="精加工", source="internal", setup_hours=0, unit_hours=2),
        )

    # 3. 离岗人员 O_INACT_R3（既无技能也无授权）。
    insert_row(pf.conn, "Operators", dict(operator_id="O_INACT_R3", name="离岗人", status="inactive"))
    insert_row(pf.conn, "WorkbenchOperatorProfiles", dict(operator_id="O_INACT_R3", skills_declared=1))
    pf.conn.commit()

    # 断言 1：晚齐套且静态设备池为空 -> 不捞回产能、不给推荐止日、详情保留完整原因。
    empty_data = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-R3-EMPTY")], start_date="2026-09-09", end_date="2026-09-09",
                missing_resource_policy="auto_assign"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data
    assert empty_data["capacity_overview"]["required_internal_hours"] == 0.0
    assert empty_data["capacity_overview"]["recommended_end_date"] is None
    empty_row = next(row for row in empty_data["tasks"] if row["batch_id"] == "PF-R3-EMPTY")
    assert {item["code"] for item in empty_row["issues"]} >= {"ready_after_window", "machine_missing"}

    # 断言 2 & 3：零 add_effective_hours + (day, oid) 每键至多投影 1 次 + 5 道同约束工序单次 matching_pairs。
    monkeypatch.setattr(
        CalendarEngine,
        "add_effective_hours",
        lambda *_a, **_kw: pytest.fail("preflight_capacity 不应再调无预算 add_effective_hours"),
    )
    probed_keys = []
    orig_eff = CalendarEngine.effective_day_segments

    def spy_eff(self, day, *, operator_id):
        probed_keys.append((day, operator_id))
        return orig_eff(self, day, operator_id=operator_id)

    monkeypatch.setattr(CalendarEngine, "effective_day_segments", spy_eff)
    pair_calls = []
    orig_matching = ProvenAutoPairChecker.matching_pairs

    def spy_matching(self, op_type_id, **kwargs):
        pair_calls.append((op_type_id, kwargs.get("machine_id"), kwargs.get("operator_id")))
        return orig_matching(self, op_type_id, **kwargs)

    monkeypatch.setattr(ProvenAutoPairChecker, "matching_pairs", spy_matching)
    bulk_ov = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-R3-BULK")], start_date="2026-09-09", end_date="2026-09-09",
                missing_resource_policy="auto_assign"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data["capacity_overview"]
    assert bulk_ov["required_internal_hours"] == 10.0
    assert bulk_ov["recommended_end_date"] == "2026-09-10"
    assert len(probed_keys) == len(set(probed_keys)), f"同请求重复投影了 (day, oid): {probed_keys}"
    # 5 道工序中 _resource_admission_reasons 与 preflight_capacity 共享同一 ProvenAutoPairChecker.resolve，仅筛 1 次。
    assert pair_calls.count(("OT1", None, None)) == 1, pair_calls

    # 断言 4：离岗人员仅报 operator_missing，不叠加技能与设备授权缺口。
    with PreflightFacts.open(pf.conn) as facts:
        checks = facts.checks()
        res_codes = [
            item["code"]
            for item in checks.resources(
                {"source": "internal", "op_type_id": "OT1", "machine_id": "M1", "operator_id": "O_INACT_R3"}
            )
        ]
        assert res_codes == ["operator_missing"]


def test_r3_fixed_successor_preflight_early_stop_and_healthy_isolation(candidate_case, monkeypatch):
    """R3 A1 + A2 端到端回归：前道 12h × 同批已暂停固定后道当日 12:00 开工：
    前检经 bound_violation_code 证伪，sufficient=False、recommended_end_date=None，延至次日仍 sufficient=False，
    串行探测在 F 处早停不扫超 F；与独立健康超窗批次并存时仅按健康链推荐止日。"""
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )

    # 1. 固定后道冲突批次 B_FIXED：op1 需 12h，op2 在 2026-09-09 12:00 已开工并登记暂停。
    case.batch("B_FIXED", quantity=2)
    op_f1 = case.operation("B_FIXED", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=6)
    op_f2 = case.operation("B_FIXED", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=2)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": op_f1, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op_f2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T16:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(1, op_f2),
        case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00",
                    effective_processing_hours=1.0),
    )["result"] == "committed"
    op_f2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_f2),)
    ).fetchone()[0]
    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op_f2_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="r3-fixed-pause-0001")
    assert pause_res["result"] == "committed", pause_res

    # 独立健康超窗批次 B_HLTH（16h，需 2 天到 2026-09-10）。
    case.batch("B_HLTH", quantity=1)
    case.operation("B_HLTH", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=16)
    case.conn.commit()

    pf_svc = PreflightService(case.conn)
    probed_keys = []
    orig_eff = CalendarEngine.effective_day_segments

    def spy_eff(self, day, *, operator_id):
        probed_keys.append((day, operator_id))
        return orig_eff(self, day, operator_id=operator_id)

    with monkeypatch.context() as mp:
        mp.setattr(CalendarEngine, "effective_day_segments", spy_eff)
        mp.setattr(
            CalendarEngine,
            "add_effective_hours",
            lambda *_a, **_kw: pytest.fail("preflight_capacity 不应调无预算 add_effective_hours"),
        )
        for end_day in ("2026-09-09", "2026-09-10"):
            probed_keys.clear()
            pf_fixed = pf_svc.evaluate_input(
                case.settings("B_FIXED", start_date="2026-09-09", end_date=end_day, hold_window=None),
                material_day="2026-09-09",
                evaluated_at=datetime(2026, 9, 9, 13, 10, 0),
            ).data
            assert pf_fixed["ready_to_schedule"] is True
            assert pf_fixed["capacity_overview"]["sufficient"] is False
            assert pf_fixed["capacity_overview"]["recommended_end_date"] is None
            assert len(probed_keys) == len(set(probed_keys)), probed_keys
            assert all(d <= date(2026, 9, 9) for d, _ in probed_keys), probed_keys

        # 与独立健康超窗批 B_HLTH 并存：仍 sufficient=False，但健康批提供有效止日 2026-09-10 且不混入冲突批 12h。
        pf_mixed = pf_svc.evaluate_input(
            case.settings("B_FIXED", "B_HLTH", start_date="2026-09-09", end_date="2026-09-09", hold_window=None),
            material_day="2026-09-09",
            evaluated_at=datetime(2026, 9, 9, 13, 10, 0),
        ).data["capacity_overview"]
        assert pf_mixed["sufficient"] is False
        assert pf_mixed["required_internal_hours"] == 16.0
        assert pf_mixed["recommended_end_date"] == "2026-09-10"


def test_r3_partial_chain_blocking_catalog_narrow_read_and_self_compare(candidate_case, monkeypatch):
    """R3 A1 + B 档端到端回归：
    1. 前道在 exclude 下缺设备跳过、后道晚到料：partial 候选归档 has_window_truncation=False；
       并存独立健康晚齐套批次时 has_window_truncation=True；
    2. 候选详情与原安排对照直接窄读预存 catalog，零重调 candidate_summary；
    3. decision 选自身作对照时不重复二次构建 source.scheduled_refs。"""
    from contextlib import nullcontext

    from flask import Blueprint

    from core.services.workbench.facts import candidate_projection
    from core.services.workbench.run.decision_source import DecisionSource
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_support import api as candidate_api
    from web.routes.workbench.run_candidate_baseline import register_run_candidate_baseline_routes

    case = candidate_case
    # B_BLK seq1 缺设备 + seq2 晚到料（exclude 下整链硬阻断）。
    case.batch("B_BLK", quantity=1)
    case.operation("B_BLK", seq=1, machine_id=None, operator_id="O1", setup_hours=0, unit_hours=1)
    op_late = case.operation("B_BLK", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_R3','钢材','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B_BLK','MAT_R3',1,0,'no',1,0)"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-09-20',1)",
        (req_id,),
    )
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op_late),
    )
    # B_LATE 独立健康晚齐套批次。
    case.batch("B_LATE", quantity=1)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-20' WHERE batch_id='B_LATE'")
    case.operation("B_LATE", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.conn.commit()

    # 2a. 仅选 B1 + B_BLK（exclude）：B_BLK 的 seq2 虽晚到料但前道缺设备跳过 -> has_window_truncation=False。
    acc1 = case.accept(
        key="r3-blk-no-trunc-01",
        settings=case.settings(
            "B1", "B_BLK", start_date="2026-09-09", end_date="2026-09-10",
            missing_resource_policy="exclude", material_strategy="stage",
        ),
    )
    res1 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc1["run_ref"], admit_claim=nullcontext(True)
    )
    assert res1["state"] == "partial", res1
    cand1 = res1["candidates"][0]["candidate_ref"]

    # 3. 候选详情与原安排对照均窄读预存 catalog，零重调 candidate_summary。
    bp_base = Blueprint("r3_baseline", __name__)
    register_run_candidate_baseline_routes(bp_base)
    case.app.register_blueprint(bp_base)
    cand_client, _ = candidate_api(case)
    with monkeypatch.context() as mp:
        mp.setattr(
            candidate_projection,
            "candidate_summary",
            lambda *_a, **_kw: pytest.fail("读侧不得重调 candidate_summary 重算 catalog"),
        )
        ws1 = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand1}").get_json()["data"]
        bl1 = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand1}/baseline").get_json()["data"]
    assert ws1["candidate"]["unplanned_reason_summary"]["has_window_truncation"] is False
    assert bl1["candidate"]["unplanned_reason_summary"] == ws1["candidate"]["unplanned_reason_summary"]
    codes1 = {item["code"]: item["operation_count"] for item in ws1["candidate"]["unplanned_reason_summary"]["items"]}
    assert codes1 == {"machine_missing": 1, "predecessor_excluded": 1}

    # 4. decision 选自身作对照时，不第二次构建 source.scheduled_refs。
    sched_calls = []
    orig_sched_refs = DecisionSource.scheduled_refs

    def spy_sched_refs(self, key):
        sched_calls.append(key)
        return orig_sched_refs(self, key)

    with monkeypatch.context() as mp:
        mp.setattr(DecisionSource, "scheduled_refs", spy_sched_refs)
        dec_resp = cand_client.get(
            f"/api/workbench/v1/scheduling/runs/{acc1['run_ref']}/decision/summary",
            query_string={"comparison_mode": "candidates", "reference_candidate_ref": cand1, "selected_candidate_ref": cand1},
        )
    assert dec_resp.status_code == 200, dec_resp.get_json()
    assert sched_calls == [cand1], f"选自身作对照时 _set_deltas/_compute_deltas 不应再调 scheduled_refs: {sched_calls}"

    # 2b. 再加上独立健康晚齐套批次 B_LATE：硬因只压住 B_BLK 链，B_LATE 提供有效扩窗证据 -> has_window_truncation=True。
    acc2 = case.accept(
        key="r3-blk-plus-healthy-02",
        settings=case.settings(
            "B1", "B_BLK", "B_LATE", start_date="2026-09-09", end_date="2026-09-10",
            missing_resource_policy="exclude", material_strategy="stage",
        ),
    )
    res2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc2["run_ref"], admit_claim=nullcontext(True)
    )
    assert res2["state"] == "partial", res2
    cand2 = res2["candidates"][0]["candidate_ref"]
    ws2 = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand2}").get_json()["data"]
    assert ws2["candidate"]["unplanned_reason_summary"]["has_window_truncation"] is True


def _setup_weekend_only_operator(conn, operator_id: str, machine_id: str = "M1", profile_id: str = "SP_WKND_R4") -> None:
    """配置仅周六/周日排班的人员（全局默认周末休息 -> 3660 天视界内有效班段恒为空）。"""
    conn.execute("INSERT INTO Operators(operator_id, name, status) VALUES (?, ?, 'active')", (operator_id, operator_id))
    conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES (?, ?)", (operator_id, machine_id))
    conn.execute(
        "INSERT OR REPLACE INTO WorkbenchShiftProfiles(profile_id, name, anchor_date, cycle_days, status) "
        "VALUES (?, '仅周末班', '2026-09-07', 7, 'active')",
        (profile_id,),
    )
    for offset in range(7):
        is_rest = 1 if offset < 5 else 0
        periods = "[]" if is_rest else '[{"start":"08:00","end":"16:00","day_offset":0}]'
        conn.execute(
            "INSERT OR REPLACE INTO WorkbenchShiftPatternDays(profile_id, day_offset, is_rest, periods_json) "
            "VALUES (?, ?, ?, ?)",
            (profile_id, offset, is_rest, periods),
        )
    conn.execute(
        "INSERT OR REPLACE INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared) "
        "VALUES (?, ?, 0)",
        (operator_id, profile_id),
    )


def _setup_merged_external_batch(
    case,
    *,
    batch_id: str,
    part_no: str,
    group_id: str,
    ready_date: str,
    total_days: float = 2.0,
    supplier_id: str = "SUP_R4_M",
    op_type_ext: str = "OT_EXT_R4",
) -> tuple:
    """构造含 2 道合并外协组 + 1 道自制后道的批次并返回 ``(op1_id, op2_id, op3_id)``。"""
    case.conn.execute(
        "INSERT OR IGNORE INTO OpTypes(op_type_id, name, category) VALUES (?, '合并热处理', 'external')",
        (op_type_ext,),
    )
    case.conn.execute(
        "INSERT OR IGNORE INTO Suppliers(supplier_id, name, status) VALUES (?, '合并外协厂', 'active')",
        (supplier_id,),
    )
    case.conn.execute(
        "INSERT OR IGNORE INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES (?, ?)",
        (supplier_id, op_type_ext),
    )
    case.conn.execute(
        "INSERT OR IGNORE INTO Parts(part_no, part_name) VALUES (?, ?)",
        (part_no, f"零件{part_no}"),
    )
    existing_grp = case.conn.execute(
        "SELECT group_id FROM ExternalGroups WHERE group_id=?", (group_id,)
    ).fetchone()
    if existing_grp is None:
        case.conn.execute(
            "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_days, supplier_id) "
            "VALUES (?, ?, 1, 2, 'merged', ?, ?)",
            (group_id, part_no, total_days, supplier_id),
        )
    group_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key=? AND active=1",
        (group_id,),
    ).fetchone()[0]
    tpl_ids = {}
    tpl_refs = {}
    for seq in (1, 2):
        row = case.conn.execute(
            "SELECT id FROM PartOperations WHERE part_no=? AND seq=?", (part_no, seq)
        ).fetchone()
        if row is None:
            tid = case.conn.execute(
                "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_group_id, status) "
                "VALUES (?, ?, ?, '合并热处理', 'external', ?, ?, 'active')",
                (part_no, seq, op_type_ext, supplier_id, group_id),
            ).lastrowid
        else:
            tid = row[0]
        tpl_ids[seq] = tid
        tpl_refs[seq] = case.conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
            (str(tid),),
        ).fetchone()[0]
    case.batch(batch_id, part_no=part_no, quantity=2, ready_date=ready_date)
    op_ext_ids = []
    for seq in (1, 2):
        oid = case.conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, supplier_id) "
            "VALUES (?, ?, ?, ?, '合并热处理', 'external', ?)",
            (f"{batch_id}-{seq}", batch_id, seq, op_type_ext, supplier_id),
        ).lastrowid
        case.conn.execute(
            "INSERT INTO BatchExternalContexts(operation_id, part_no, sequence, template_operation_id, template_status, "
            "group_id, start_sequence, end_sequence, merge_mode, total_days, supplier_id, group_ref, "
            "template_operation_ref, origin, captured_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                oid, part_no, seq, tpl_ids[seq], "active", group_id, 1, 2, "merged", total_days, supplier_id,
                group_ref, tpl_refs[seq], "template_copy", "2026-09-09 08:00:00",
            ),
        )
        op_ext_ids.append(oid)
    op3 = case.operation(batch_id, seq=3, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    return op_ext_ids[0], op_ext_ids[1], op3


def test_r4_b_late_material_before_paused_fixed_successor_and_disposition_orthogonality(candidate_case):
    """R4 B1 场景 1：后道暂停已报开工（9月9日 12:00）、前道物料 9月10日 到齐 + 独立可排批次单日排产：
    1. 前检与 partial 候选均识别 fixed_successor_deadline_exceeded、has_window_truncation=False（不出改期重排按钮）；
    2. 受理归档保真 skipped 工序的 material_ready_date，且 disposition_semantics 与前检完全一致，
       窗外微调未入求解跳过工序预计到料日不误拒合法分阶段部分候选采用。"""
    from contextlib import nullcontext

    from core.services.workbench.facts.work_freshness import disposition_semantics
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.batch("B_MAT_FIX", quantity=2)
    op1 = case.operation("B_MAT_FIX", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    op2 = case.operation("B_MAT_FIX", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_R4_1','合金钢','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B_MAT_FIX','MAT_R4_1',2,0,'no',2,0)"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-09-10',2)",
        (req_id,),
    )
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op1),
    )
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": op1, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(1, op2),
        case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00",
                    effective_processing_hours=1.0),
    )["result"] == "committed"
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op2),)
    ).fetchone()[0]
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op2_ref, {"reason": "等待前序补料", "declared_operator": "班长"}, request_key="r4-mat-pause-0001")
    assert pause_res["result"] == "committed", pause_res

    settings = case.settings(
        "B1", "B_MAT_FIX", start_date="2026-09-09", end_date="2026-09-09",
        material_strategy="stage", hold_window=None,
    )
    prepared_pf = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 13, 10, 0)
    )
    pf_data = prepared_pf.data
    assert pf_data["ready_to_schedule"] is True
    assert pf_data["capacity_overview"]["sufficient"] is False
    assert pf_data["capacity_overview"]["recommended_end_date"] is None
    assert any(
        w["code"] == "capacity_window_insufficient" and "固定后道" in w["message"]
        for w in pf_data["warnings"]
    )

    accepted = case.accept(
        key="r4-mat-fix-run-01",
        settings=settings,
    )
    saved_disps = json.loads(
        case.conn.execute(
            "SELECT dispositions_json FROM WorkbenchRunJobs WHERE run_ref=?", (accepted["run_ref"],)
        ).fetchone()[0]
    )
    op1_disp = next(row for row in saved_disps if row["op_id"] == op1)
    assert op1_disp["status"] == "skipped" and op1_disp["material_ready_date"] == "2026-09-10"
    pf_eval_with_exec = [
        {**row, "execution": prepared_pf.execution_projections.by_ref[row["operation_ref"]].to_dict()}
        for row in prepared_pf.evaluation_rows
    ]
    assert disposition_semantics(pf_eval_with_exec) == disposition_semantics(saved_disps)

    res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 13, 10, 0)).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert res["state"] == "partial", res
    cand_ref = res["candidates"][0]["candidate_ref"]
    cand_client, _ = candidate_api(case)
    ws = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand_ref}").get_json()["data"]
    summary = ws["candidate"]["unplanned_reason_summary"]
    assert summary["has_window_truncation"] is False
    codes = {item["code"]: item["operation_count"] for item in summary["items"]}
    assert codes == {FIXED_SUCCESSOR_DEADLINE_EXCEEDED: 1, "predecessor_excluded": 1}


def test_r4_b_serial_two_ops_exceed_fixed_successor_in_preflight_and_worker(candidate_case):
    """R4 B2 场景 2：两道各 3h 串行前序（9月9日 08:00 齐套）赶 12:00 固定后道、止日 9月8日：
    前检与 partial 候选均沿串行前序传播 11:00 完工下界，识别第 2 道为 fixed_successor_deadline_exceeded，不误算晚齐套。"""
    from contextlib import nullcontext

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B_SER_FIX", quantity=2, ready_date="2026-09-09")
    op1 = case.operation("B_SER_FIX", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.5)
    op2 = case.operation("B_SER_FIX", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.5)
    op3 = case.operation("B_SER_FIX", seq=3, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T09:00:00"},
            {"op_id": op1, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op3, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(1, op3),
        case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00",
                    effective_processing_hours=1.0),
    )["result"] == "committed"
    op3_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op3),)
    ).fetchone()[0]
    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op3_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="r4-ser-pause-0001")
    assert pause_res["result"] == "committed", pause_res

    settings = case.settings("B1", "B_SER_FIX", start_date="2026-09-08", end_date="2026-09-08", hold_window=None)
    pf_data = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-08", evaluated_at=datetime(2026, 9, 9, 13, 10, 0)
    ).data
    assert pf_data["capacity_overview"]["sufficient"] is False
    assert any(
        w["code"] == "capacity_window_insufficient" and "固定后道" in w["message"]
        for w in pf_data["warnings"]
    )

    accepted = case.accept(
        key="r4-ser-fix-run-01",
        settings=settings,
    )
    res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 13, 10, 0)).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert res["state"] == "partial", res
    cand_ref = res["candidates"][0]["candidate_ref"]
    cand_client, _ = candidate_api(case)
    ws = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand_ref}").get_json()["data"]
    codes = {item["code"]: item["operation_count"] for item in ws["candidate"]["unplanned_reason_summary"]["items"]}
    # op1 (08:00-11:00) 为 ready_after_window；op2 (11:00-14:00 > 12:00) 必须识别为 fixed_successor_deadline_exceeded。
    assert codes[FIXED_SUCCESSOR_DEADLINE_EXCEEDED] == 1, codes
    assert codes["ready_after_window"] == 1, codes
    assert codes["predecessor_excluded"] == 1, codes


def test_r4_b_skipped_merged_external_group_and_weekend_only_operator_hard_reasons(candidate_case):
    """R4 B2 场景 3：
    1. 整组被窗口跳过的外协合并组（带固定后道超界 vs 正常可扩窗）：Worker 按全量合并组身份单次推进整组周期判定；
    2. 固定给仅周末班人员（全局周末休息）的晚齐套批次：Worker 核验 3660 天视界无可用班段，报 calendar_no_working_time 且不出扩窗按钮。"""
    from contextlib import nullcontext

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )

    # 1a. 整组跳过合并外协组（total_days=2，ready_date=09-07 -> 09-09 00:00）超固定后道（09-08 12:00）。
    e1_bad, e2_bad, op3_bad = _setup_merged_external_batch(
        case, batch_id="B_EXT_BAD", part_no="P_MEXT_BAD", group_id="G_R4_BAD", ready_date="2026-09-07", total_days=2.0
    )
    # 1b. 同款 2 天合并外协组赶 09-09 12:00 固定后道：合并单次推进 09-09 00:00 <= 12:00（若漏组拆成 2+2=4 天会误判硬冲突）。
    e1_ok, e2_ok, op3_ok = _setup_merged_external_batch(
        case, batch_id="B_EXT_OK", part_no="P_MEXT_OK", group_id="G_R4_OK", ready_date="2026-09-07", total_days=2.0
    )
    # 2. 仅周末班人员 + 晚齐套批次。
    _setup_weekend_only_operator(case.conn, "O_WKND_R4", machine_id="M1")
    case.batch("B_WKND_R4", quantity=1, ready_date="2026-09-15")
    case.operation("B_WKND_R4", seq=1, machine_id="M1", operator_id="O_WKND_R4", setup_hours=0, unit_hours=2)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-04' WHERE batch_id='B1'")

    # v1 正式底盘：仅 B1 + B_EXT_BAD（整组合并外协超固定后道 -> has_window_truncation=False）。
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-04T08:00:00", "end_time": "2026-09-04T09:00:00"},
            {"op_id": e1_bad, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-06T08:00:00", "end_time": "2026-09-08T08:00:00"},
            {"op_id": e2_bad, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-06T08:00:00", "end_time": "2026-09-08T08:00:00"},
            {"op_id": op3_bad, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-08T12:00:00", "end_time": "2026-09-08T14:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(1, op3_bad),
        case.values(1, actual_start="2026-09-08T12:00:00", actual_end="2026-09-08T13:00:00", effective_processing_hours=1.0),
    )["result"] == "committed"
    op3_bad_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op3_bad),)
    ).fetchone()[0]
    p_bad = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op3_bad_ref, {"reason": "待外协", "declared_operator": "班长"}, request_key="r4-mext-pause-bad-01")
    assert p_bad["result"] == "committed", p_bad

    cand_client, _ = candidate_api(case)

    def _run_and_read(batch_ids, key):
        settings = case.settings(*batch_ids, start_date="2026-09-04", end_date="2026-09-04", hold_window=None)
        acc = case.accept(key=key, settings=settings)
        res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 13, 10, 0)).execute(
            acc["run_ref"], admit_claim=nullcontext(True)
        )
        assert res["state"] == "partial", (key, res)
        ws = cand_client.get(
            f"/api/workbench/v1/scheduling/candidates/{res['candidates'][0]['candidate_ref']}"
        ).get_json()["data"]
        return ws["candidate"]["unplanned_reason_summary"]

    # 1a. 仅 B1 + B_EXT_BAD：整组 2 道合并外协超固定后道 -> fixed_successor_deadline_exceeded=2 且 has_window_truncation=False。
    bad_only_sum = _run_and_read(("B1", "B_EXT_BAD"), "r4-mext-bad-only-01")
    bad_codes = {item["code"]: item["operation_count"] for item in bad_only_sum["items"]}
    assert bad_only_sum["has_window_truncation"] is False
    assert bad_codes == {FIXED_SUCCESSOR_DEADLINE_EXCEEDED: 2, "predecessor_excluded": 1}

    # 1b. v2 加入 B_EXT_OK（2 天合并组赶 09-09 12:00 固定后道，单次推进 09-09 00:00 <= 12:00）：
    #     B_EXT_BAD 仍报固定后道冲突 2 道，B_EXT_OK 按真实合并组身份识别为可扩窗 -> has_window_truncation=True。
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-04T08:00:00", "end_time": "2026-09-04T09:00:00"},
            {"op_id": e1_bad, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-06T08:00:00", "end_time": "2026-09-08T08:00:00"},
            {"op_id": e2_bad, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-06T08:00:00", "end_time": "2026-09-08T08:00:00"},
            {"op_id": op3_bad, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-08T12:00:00", "end_time": "2026-09-08T14:00:00"},
            {"op_id": e1_ok, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-07T08:00:00", "end_time": "2026-09-09T08:00:00"},
            {"op_id": e2_ok, "source": "external", "supplier_id": "SUP_R4_M",
             "start_time": "2026-09-07T08:00:00", "end_time": "2026-09-09T08:00:00"},
            {"op_id": op3_ok, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(2, op3_ok),
        case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00", effective_processing_hours=1.0),
    )["result"] == "committed"
    op3_ok_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op3_ok),)
    ).fetchone()[0]
    p_ok = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op3_ok_ref, {"reason": "待外协", "declared_operator": "班长"}, request_key="r4-mext-pause-ok-01")
    assert p_ok["result"] == "committed", p_ok

    mixed_sum = _run_and_read(("B1", "B_EXT_BAD", "B_EXT_OK"), "r4-mext-mixed-02")
    mixed_codes = {item["code"]: item["operation_count"] for item in mixed_sum["items"]}
    assert mixed_sum["has_window_truncation"] is True
    assert mixed_codes[FIXED_SUCCESSOR_DEADLINE_EXCEEDED] == 2, mixed_codes
    assert mixed_codes["ready_after_window"] == 3, mixed_codes

    # 2. v3 底盘仅含 B1，选 B1 + B_WKND_R4：仅周末班人员 3660 天无班段 -> calendar_no_working_time 且 has_window_truncation=False。
    publish_official_plan(
        case.conn,
        3,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-04T08:00:00", "end_time": "2026-09-04T09:00:00"},
        ],
    )
    case.conn.commit()
    wknd_sum = _run_and_read(("B1", "B_WKND_R4"), "r4-wknd-only-0003")
    wknd_codes = {item["code"]: item["operation_count"] for item in wknd_sum["items"]}
    assert wknd_sum["has_window_truncation"] is False
    assert wknd_codes == {CALENDAR_NO_WORKING_TIME: 1}


def test_r4_b_unprovable_no_shift_chain_isolation_preserves_healthy_recommended_end_date(pf):
    """R4 B2 场景 4：无有效班段批次与独立健康晚齐套批次混选前检：
    sufficient=False，无班段链退出健康工时与最晚齐套统计，独立健康晚齐套批次的 recommended_end_date 照常给出。"""
    svc = PreflightService(pf.conn)
    pf.conn.execute("DELETE FROM WorkCalendar")
    pf.conn.execute("DELETE FROM OperatorCalendar")
    pf.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    _setup_weekend_only_operator(pf.conn, "O_WKND_PF", machine_id="M1", profile_id="SP_WKND_PF")
    insert_row(
        pf.conn, "Batches",
        dict(batch_id="PF-WKND", part_no="P1", quantity=1, priority="normal", ready_status="yes", ready_date="2026-09-25"),
    )
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-WKND-1", batch_id="PF-WKND", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=6, machine_id="M1", operator_id="O_WKND_PF"),
    )
    insert_row(
        pf.conn, "Batches",
        dict(batch_id="PF-HLTH-LATE", part_no="P1", quantity=1, priority="normal", ready_status="yes", ready_date="2026-09-15"),
    )
    insert_row(
        pf.conn, "BatchOperations",
        dict(op_code="PF-HLTH-LATE-1", batch_id="PF-HLTH-LATE", seq=1, op_type_id="OT1", op_type_name="精加工",
             source="internal", setup_hours=0, unit_hours=2, machine_id="M1", operator_id="O1"),
    )
    pf.conn.commit()

    # 1. 仅选无有效班段批次：sufficient=False、recommended_end_date=None、不污染健康工时。
    alone = svc.evaluate_input(
        payload(pf, batch_refs=[ref_for(pf.conn, "PF-WKND")], start_date="2026-09-09", end_date="2026-09-09"),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data
    assert alone["capacity_overview"]["sufficient"] is False
    assert alone["capacity_overview"]["recommended_end_date"] is None
    assert alone["capacity_overview"]["required_internal_hours"] == 0.0
    assert any(
        w["code"] == "capacity_window_insufficient" and "无可用班段" in w["message"]
        for w in alone["warnings"]
    )

    # 2. 混选无班段批次（ready 09-25, 6h）与健康晚齐套批次（ready 09-15, 2h）：
    #    sufficient=False，健康批次的 recommended_end_date=2026-09-15 照常给出且不被 09-25/6h 污染。
    mixed = svc.evaluate_input(
        payload(
            pf,
            batch_refs=[ref_for(pf.conn, "PF-WKND"), ref_for(pf.conn, "PF-HLTH-LATE")],
            start_date="2026-09-09",
            end_date="2026-09-09",
        ),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data
    ov = mixed["capacity_overview"]
    assert ov["sufficient"] is False
    assert ov["recommended_end_date"] == "2026-09-15"
    assert ov["required_internal_hours"] == 2.0
    assert ov["latest_known_ready_date"] == "2026-09-15"
    assert any(
        w["code"] == "capacity_window_insufficient"
        and "无可用班段" in w["message"]
        and "2026-09-15" in w["message"]
        for w in mixed["warnings"]
    )


def _setup_inactive_shift_operator(conn, operator_id: str, machine_id: str = "M1", profile_id: str = "SP_INACT_R5") -> None:
    """配置关联已停用轮班档的人员（无个人日历覆盖时无有效班段）。"""
    conn.execute("INSERT INTO Operators(operator_id, name, status) VALUES (?, ?, 'active')", (operator_id, operator_id))
    conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES (?, ?)", (operator_id, machine_id))
    conn.execute(
        "INSERT OR REPLACE INTO WorkbenchShiftProfiles(profile_id, name, anchor_date, cycle_days, status) "
        "VALUES (?, ?, '2026-09-07', 1, 'inactive')",
        (profile_id, f"已停用班次_{profile_id}"),
    )
    conn.execute(
        "INSERT OR REPLACE INTO WorkbenchShiftPatternDays(profile_id, day_offset, is_rest, periods_json) "
        "VALUES (?, 0, 0, '[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')",
        (profile_id,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared) "
        "VALUES (?, ?, 0)",
        (operator_id, profile_id),
    )


def test_r5_a1_material_freshness_e2e_across_preflight_candidate_and_trial(candidate_case):
    """R5-A1 端到端：前检续票、候选预览/采用、试调草稿/采用读同一份物料与批次齐套语义。

    1. 经真实公开 materials_update API 在维护日 2026-09-23 把窗外晚到料由 09-22 改为 09-24（排产止日 09-10，触发
       Batches.ready_status 从 yes 翻转为 no）：前检续票、候选重预检与旧票采用、已保存试调方案采用全部放行并推进版本；
    2. 反例：窗外晚到料跨入窗口（09-09）、已排工序到料推迟过计划开工（09-10）、无物料批次手工改 ready_status='no'
       均在对应入口准确拒绝且不推进正式版本。
    """
    from contextlib import nullcontext

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import batch_route_client, detail, post
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
    from tests.workbench.run_jobs_support import service as run_job_service
    from tests.workbench.trial_adoption_support import service as trial_adoption_service
    from tests.workbench.trial_support import create as create_trial
    from tests.workbench.trial_support import read_draft as read_trial_draft
    from tests.workbench.trial_support import service as trial_service
    from web.runtime_host import install_wall_clock

    case = candidate_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_R5','合金钢','件')")
    case.batch("B_LATE_MAT", quantity=2)
    late_op = case.operation("B_LATE_MAT", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.batch("B_PLAIN", quantity=1)
    case.operation("B_PLAIN", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.conn.commit()

    b1_ref = case.ref("batch", "B1")
    late_ref = case.ref("batch", "B_LATE_MAT")
    plain_ref = case.ref("batch", "B_PLAIN")
    mat_ref = case.ref("material", "MAT_R5")
    b1_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(case.op_id),)
    ).fetchone()[0]
    late_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(late_op),)
    ).fetchone()[0]

    batches_client = batch_route_client(case.conn)
    # 将公开批次路由维护日设为 2026-09-23：保存 09-22 到料时 ready_status='yes'，改为 09-24 时翻转为 'no'。
    install_wall_clock(batches_client.application, lambda: datetime(2026, 9, 23, 10, 0, 0))

    def save_materials(batch_ref: str, rows: list, key: str) -> None:
        resp = post(batches_client, "materials_update", {"removed_keys": [], "rows": rows}, key=f"{key}-00000001", ref=batch_ref)
        assert resp.status_code == 200, resp.get_json()

    def latest_version() -> int:
        row = case.conn.execute("SELECT COALESCE(MAX(version), 0) FROM ScheduleHistory").fetchone()
        return int(row[0])

    # B1 绑定 09-08 到料（窗口 09-09..09-10 内齐套），B_LATE_MAT 绑定 09-22 到料（窗外晚到料）。
    save_materials(
        b1_ref,
        [{
            "row_key": None, "material_ref": mat_ref, "required_quantity": 3, "available_quantity": 0,
            "operation_ref": b1_op_ref, "arrivals": [{"arrival_date": "2026-09-08", "quantity": 3}],
        }],
        "r5-a1-init-b1",
    )
    save_materials(
        late_ref,
        [{
            "row_key": None, "material_ref": mat_ref, "required_quantity": 2, "available_quantity": 0,
            "operation_ref": late_op_ref, "arrivals": [{"arrival_date": "2026-09-22", "quantity": 2}],
        }],
        "r5-a1-init-late",
    )
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B_LATE_MAT'").fetchone()[0] == "yes"
    b1_row_key = detail(batches_client, b1_ref)["data"]["materials"]["requirements"][0]["row_key"]
    late_row_key = detail(batches_client, late_ref)["data"]["materials"]["requirements"][0]["row_key"]

    # 先基于 09-22 签发前检票（preflight -> preview 拿 input_ref + write_token），并另跑一轮候选拿到采用旧票。
    run_settings = case.settings(
        "B1", "B_LATE_MAT", "B_PLAIN", start_date="2026-09-09", end_date="2026-09-10",
        material_strategy="stage", hold_window=None,
    )
    run_svc = run_job_service(case.conn)
    pf_ref, pf_token = case.intent(run_settings)
    assert pf_ref is not None and pf_token is not None

    accepted_1 = case.accept(key="r5-a1-run-000001", settings=run_settings)
    exec_1 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        accepted_1["run_ref"], admit_claim=nullcontext(True)
    )
    assert exec_1 is not None and exec_1["state"] == "partial", exec_1
    cand_ref = exec_1["candidates"][0]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    old_cand_preview = adopter.preview(cand_ref)
    assert old_cand_preview["validation"]["can_adopt"] is True
    old_cand_token = old_cand_preview["write_context"]["write_token"]

    # 正例 1：在维护日 2026-09-23 经真实公开 materials_update 将窗外晚到料 09-22 -> 09-24（触发 ready_status yes -> no）。
    save_materials(
        late_ref,
        [{
            "row_key": late_row_key, "material_ref": mat_ref, "required_quantity": 2, "available_quantity": 0,
            "operation_ref": late_op_ref, "arrivals": [{"arrival_date": "2026-09-24", "quantity": 2}],
        }],
        "r5-a1-shift-outside-1",
    )
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B_LATE_MAT'").fetchone()[0] == "no"

    # (1a) 前检续票放行：持旧前检票提交新排产受理成功。
    resumed = run_svc.accept(pf_ref, pf_token, "r5-a1-resume-pf-ticket")
    assert resumed["run_ref"], resumed

    # (1b) 候选重新预览放行，且直接持旧采用票确认采用成功推进至 v1。
    re_preview = adopter.preview(cand_ref)
    assert re_preview["validation"]["can_adopt"] is True, re_preview
    adopted_v1 = adopter.adopt(cand_ref, old_cand_token, "r5-a1-adopt-old-token", INTENT)
    assert adopted_v1["result"] == "committed"
    v1_plan = adopted_v1["data"]["official_plan"]
    assert v1_plan["version"] == 1 and latest_version() == 1

    # (1c) 基于 v1 建试调草稿并保存方案；再将窗外晚到料由 09-24 改到 09-25（仍窗外）-> 试调采用放行并推进至 v2。
    draft = create_trial(case, {"base": {"plan_ref": v1_plan["plan_ref"]}}, key="r5-a1-trial-draft-1")
    saved = trial_service(case.conn).save(
        draft["draft_ref"], {"name": "R5-A1 窗外晚到料微调"},
        draft["write_context"]["write_token"], "r5-a1-trial-save-1",
    )["data"]
    save_materials(
        late_ref,
        [{
            "row_key": late_row_key, "material_ref": mat_ref, "required_quantity": 2, "available_quantity": 0,
            "operation_ref": late_op_ref, "arrivals": [{"arrival_date": "2026-09-25", "quantity": 2}],
        }],
        "r5-a1-shift-outside-2",
    )
    trial_adopter = trial_adoption_service(case.conn)
    trial_prev = trial_adopter.preview(saved["scenario_ref"])
    assert trial_prev["validation"]["can_adopt"] is True, trial_prev
    trial_v2 = trial_adopter.adopt(
        saved["scenario_ref"], trial_prev["write_context"]["write_token"], "r5-a1-trial-adopt-v2", INTENT
    )
    assert trial_v2["result"] == "committed"
    v2_plan = trial_v2["data"]["official_plan"]
    assert v2_plan["version"] == 2 and latest_version() == 2

    # 准备下一轮候选 + 已保存试调方案，用于验证全部反例。
    accepted_2 = case.accept(key="r5-a1-run-000002", settings=run_settings)
    exec_2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 10, 0)).execute(
        accepted_2["run_ref"], admit_claim=nullcontext(True)
    )
    assert exec_2 is not None and exec_2["state"] == "partial", exec_2
    cand_ref_2 = exec_2["candidates"][0]["candidate_ref"]
    cand_prev_2 = adopter.preview(cand_ref_2)
    assert cand_prev_2["validation"]["can_adopt"] is True
    cand_token_2 = cand_prev_2["write_context"]["write_token"]

    draft_2 = create_trial(case, {"base": {"plan_ref": v2_plan["plan_ref"]}}, key="r5-a1-trial-draft-2")
    saved_2 = trial_service(case.conn).save(
        draft_2["draft_ref"], {"name": "R5-A1 反例方案"},
        draft_2["write_context"]["write_token"], "r5-a1-trial-save-2",
    )["data"]
    trial_prev_2 = trial_adopter.preview(saved_2["scenario_ref"])
    assert trial_prev_2["validation"]["can_adopt"] is True
    trial_token_2 = trial_prev_2["write_context"]["write_token"]

    # 反例 1：窗外晚到料跨入窗口（09-25 -> 09-09）-> 候选与试调采用均拒绝，正式版本维持 v2。
    save_materials(
        late_ref,
        [{
            "row_key": late_row_key, "material_ref": mat_ref, "required_quantity": 2, "available_quantity": 0,
            "operation_ref": late_op_ref, "arrivals": [{"arrival_date": "2026-09-09", "quantity": 2}],
        }],
        "r5-a1-cross-into-window",
    )
    assert adopter.preview(cand_ref_2)["validation"]["can_adopt"] is False
    with pytest.raises(WorkbenchCommandRejected) as exc_cand_in:
        adopter.adopt(cand_ref_2, cand_token_2, "r5-a1-reject-cand-in", INTENT)
    assert exc_cand_in.value.code == "candidate_disposition_mismatch"
    with pytest.raises(WorkbenchCommandRejected) as exc_trial_in:
        trial_adopter.adopt(saved_2["scenario_ref"], trial_token_2, "r5-a1-reject-trial-in", INTENT)
    assert exc_trial_in.value.code == "scenario_scope_incomplete"
    assert latest_version() == 2

    # 恢复 B_LATE_MAT 到窗外 09-25。
    save_materials(
        late_ref,
        [{
            "row_key": late_row_key, "material_ref": mat_ref, "required_quantity": 2, "available_quantity": 0,
            "operation_ref": late_op_ref, "arrivals": [{"arrival_date": "2026-09-25", "quantity": 2}],
        }],
        "r5-a1-restore-outside",
    )

    # 反例 2：已排工序 B1 到料推迟到计划开工之后（09-08 -> 09-10）-> 候选与试调均拒绝，版本不变。
    save_materials(
        b1_ref,
        [{
            "row_key": b1_row_key, "material_ref": mat_ref, "required_quantity": 3, "available_quantity": 0,
            "operation_ref": b1_op_ref, "arrivals": [{"arrival_date": "2026-09-10", "quantity": 3}],
        }],
        "r5-a1-delay-scheduled",
    )
    assert adopter.preview(cand_ref_2)["validation"]["can_adopt"] is False
    with pytest.raises(WorkbenchCommandRejected) as exc_cand_delay:
        adopter.adopt(cand_ref_2, cand_token_2, "r5-a1-reject-cand-delay", INTENT)
    assert exc_cand_delay.value.code == "candidate_disposition_mismatch"
    trial_delay_prev = trial_adopter.preview(saved_2["scenario_ref"])
    assert trial_delay_prev["validation"]["can_adopt"] is False
    assert any(item["code"] == "before_material_date" for item in trial_delay_prev["validation"]["issues"])
    with pytest.raises(WorkbenchCommandRejected):
        trial_adopter.adopt(saved_2["scenario_ref"], trial_token_2, "r5-a1-reject-trial-delay", INTENT)
    assert latest_version() == 2

    # 恢复 B1 到料 09-08；反例 3：无物料需求批次 B_PLAIN 经公开批次修改将 ready_status 改为 no ->
    # 试调草稿实时报 batch_not_ready，试调采用拒绝且版本不变。
    save_materials(
        b1_ref,
        [{
            "row_key": b1_row_key, "material_ref": mat_ref, "required_quantity": 3, "available_quantity": 0,
            "operation_ref": b1_op_ref, "arrivals": [{"arrival_date": "2026-09-08", "quantity": 3}],
        }],
        "r5-a1-restore-b1",
    )
    upd_plain = post(
        batches_client, "update", {"fields": {"ready_status": "no"}}, key="r5-a1-plain-unready-0001", ref=plain_ref
    )
    assert upd_plain.status_code == 200, upd_plain.get_json()
    draft_reopen = read_trial_draft(case.conn, draft_2["draft_ref"])
    assert any(item["code"] == "batch_not_ready" for item in draft_reopen["validation"]["issues"]), draft_reopen["validation"]
    trial_plain_prev = trial_adopter.preview(saved_2["scenario_ref"])
    assert trial_plain_prev["validation"]["can_adopt"] is False
    assert any(item["code"] == "batch_not_ready" for item in trial_plain_prev["validation"]["issues"])
    with pytest.raises(WorkbenchCommandRejected):
        trial_adopter.adopt(saved_2["scenario_ref"], trial_token_2, "r5-a1-reject-trial-plain", INTENT)
    assert latest_version() == 2


def test_r5_a2_inactive_shift_isolation_and_worker_pre_exclusion_e2e(candidate_case):
    """R5-A2 端到端（固定人员与停用班次）：
    1. 停用班次人员混选健康晚齐套批次前检：不吞整轮，健康批次照常算出 recommended_end_date；
    2. 停用班次人员在窗口内有个人日历覆盖（前一日无个人日历）：个人日历优先，不炸跨夜前一日且正常排入；
    3. 固定给无个人覆盖停用班次人员的串行双工序批次与健康批次混选 Worker：不炸 6006，产出 partial 候选，
       incomplete_batch_ids 含受隔离批次，unplanned_reason_summary 精准展示 calendar_no_working_time=1 + predecessor_excluded=1；
    4. 仅选停用班次批次（0 可发布行）：走业务拒绝收据（failed、候选为空、code=calendar_no_working_time、中文提示）。
    """
    from contextlib import nullcontext

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    _setup_inactive_shift_operator(case.conn, "O_INACT", machine_id="M1", profile_id="SP_INACT_1")
    _setup_inactive_shift_operator(case.conn, "O_PERS", machine_id="M1", profile_id="SP_INACT_2")
    # O_PERS 仅在 2026-09-09 有个人日历覆盖（2026-09-08 无覆盖，专验跨夜前一日停用班次不炸当天个人日历）。
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_PERS','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','yes')"
    )
    case.batch("B_INACT", quantity=1, ready_date="2026-09-09")
    case.operation("B_INACT", seq=1, machine_id="M1", operator_id="O_INACT", setup_hours=0, unit_hours=2)
    case.operation("B_INACT", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    case.batch("B_PERS", quantity=1, ready_date="2026-09-09")
    case.operation("B_PERS", seq=1, machine_id="M1", operator_id="O_PERS", setup_hours=0, unit_hours=2)
    case.batch("B_HLTH_LATE", quantity=1, ready_date="2026-09-15")
    case.operation("B_HLTH_LATE", seq=1, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=2)
    case.conn.commit()

    # 1. 前检混选停用班次批次 + 健康晚齐套批次：不再 evaluated=False 一锅端，健康批次照常出 recommended_end_date。
    pf_mixed = PreflightService(case.conn).evaluate_input(
        case.settings("B_INACT", "B_HLTH_LATE", start_date="2026-09-09", end_date="2026-09-09", hold_window=None),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 8, 0, 0),
    ).data
    assert pf_mixed["capacity_overview"]["evaluated"] is True
    assert pf_mixed["capacity_overview"]["sufficient"] is False
    assert pf_mixed["capacity_overview"]["recommended_end_date"] == "2026-09-15"
    assert pf_mixed["capacity_overview"]["required_internal_hours"] == 2.0

    # 2. 个人日历优先：O_PERS 在 2026-09-09 有个人日历，Worker 完整排入 B_PERS，且 certified_slot_window 正常。
    acc_pers = case.accept(
        key="r5-a2-personal-override",
        settings=case.settings("B_PERS", start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
    )
    res_pers = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_pers["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_pers is not None and res_pers["state"] == "complete", res_pers

    # 3. 混选健康批次 B1 + 停用班次串行批次 B_INACT：Worker 不炸 6006，产出 partial 候选并准确归因。
    acc_mix = case.accept(
        key="r5-a2-mixed-inactive",
        settings=case.settings("B1", "B_INACT", start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
    )
    res_mix = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_mix["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_mix is not None and res_mix["state"] == "partial", res_mix
    cand_ref = res_mix["candidates"][0]["candidate_ref"]
    cand_client, _ = candidate_api(case)
    ws = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand_ref}").get_json()["data"]
    summary = ws["candidate"]["unplanned_reason_summary"]
    assert summary["has_window_truncation"] is False
    codes = {item["code"]: item["operation_count"] for item in summary["items"]}
    assert codes == {CALENDAR_NO_WORKING_TIME: 1, "predecessor_excluded": 1}
    artifact = json.loads(
        case.conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (cand_ref,)).fetchone()[0]
    )
    assert "B_INACT" in artifact["metrics"]["completion"]["incomplete_batch_ids"]

    # 4. 仅选停用班次批次（全被隔离 0 可发布行）：Worker 走既有业务拒绝收据，不裸抛 6006 崩溃。
    acc_only = case.accept(
        key="r5-a2-only-inactive",
        settings=case.settings("B_INACT", start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
    )
    res_only = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_only["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_only is not None and res_only["state"] == "failed" and res_only["candidates"] == [], res_only
    assert res_only["error"]["code"] == CALENDAR_NO_WORKING_TIME
    assert "工作班段" in res_only["error"]["message"]


def test_r5_a2_auto_assign_per_op_priority_filtering_and_fixed_bounds_reuse(candidate_case, monkeypatch):
    """R5-A2 端到端（自动派工池按工序/优先级精确过滤 + RetentionFixedBounds 单次构建复用）：
    1. 同工种下存在停用班次人员 O_BAD、仅允许普通件人员 O_NORM_ONLY 与全能健康人员 O_BOTH：
       - 急件自动派工批次 B_RUSH 精确剔除 O_BAD 与 O_NORM_ONLY，改走 O_BOTH 不撞 6006；
       - 同请求中绑定 M_NORM（仅 O_NORM_ONLY 可操作）的普通件批次 B_NORM 不被误杀，照常使用 O_NORM_ONLY 完整排入；
    2. 全候选边均无可用班段的自动派工批次与健康批次混选：求解前隔离，产出 partial 候选并报 calendar_no_working_time；
    3. 统计 build_retention_fixed_bounds 调用次数：无底盘单次排产严格只构建 1 次。
    """
    from contextlib import nullcontext

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.scheduler.run import fixed_topology
    from core.services.workbench.run import input as run_input
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    op_type_id = case.conn.execute(
        "SELECT op_type_id FROM BatchOperations WHERE id=?", (case.op_id,)
    ).fetchone()[0]
    # 建 M_NORM（仅 O_NORM_ONLY 可操作）与 M_DEAD（仅 O_INACT_A 可操作），均属当前工种；
    # M1 同时挂 O_INACT_A（排在字典序前位）与 O1（健康全能）。
    case.conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('M_NORM', '普通专用机', 'active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_NORM', ?)", (op_type_id,))
    case.conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('M_DEAD', '停班机', 'active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_DEAD', ?)", (op_type_id,))
    case.conn.execute("INSERT INTO Operators(operator_id, name, status) VALUES ('O_NORM_ONLY', '仅普通件员工', 'active')")
    case.conn.execute(
        "INSERT INTO OperatorMachine(operator_id, machine_id, is_primary, skill_level) "
        "VALUES ('O_NORM_ONLY', 'M_NORM', 'yes', 'expert')"
    )
    case.conn.execute(
        "INSERT INTO OperatorMachine(operator_id, machine_id, is_primary, skill_level) "
        "VALUES ('O_NORM_ONLY', 'M1', 'yes', 'expert')"
    )
    # O_INACT_A 字典序排在 O1 之前，迫使未过滤的自动派工评分循环首先探测它！
    _setup_inactive_shift_operator(case.conn, "O_INACT_A", machine_id="M1", profile_id="SP_INACT_A")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O_INACT_A', 'M_DEAD')")
    # 给 O_NORM_ONLY 配置全局工作日仅允许普通件、禁止急件（通过个人日历在 09-09 放行普通件 + 停用班次屏蔽其余日子，
    # 确保对急件 3660 天内 0 班段，而对普通件在 09-09 有完整 8 小时班段）。
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchShiftProfiles(profile_id, name, anchor_date, cycle_days, status) "
        "VALUES ('SP_NORM_ONLY', '停班基准', '2026-09-07', 1, 'inactive')"
    )
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchShiftPatternDays(profile_id, day_offset, is_rest, periods_json) "
        "VALUES ('SP_NORM_ONLY', 0, 0, '[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared) "
        "VALUES ('O_NORM_ONLY', 'SP_NORM_ONLY', 0)"
    )
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_NORM_ONLY','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','no')"
    )

    case.batch("B_RUSH_AUTO", quantity=1, priority="urgent", ready_date="2026-09-09")
    rush_op = case.operation("B_RUSH_AUTO", seq=1, machine_id="M1", operator_id=None, setup_hours=0, unit_hours=2)
    case.batch("B_NORM_AUTO", quantity=1, priority="normal", ready_date="2026-09-09")
    norm_op = case.operation("B_NORM_AUTO", seq=1, machine_id="M_NORM", operator_id=None, setup_hours=0, unit_hours=2)
    case.batch("B_DEAD_AUTO", quantity=1, priority="normal", ready_date="2026-09-09")
    case.operation("B_DEAD_AUTO", seq=1, machine_id="M_DEAD", operator_id=None, setup_hours=0, unit_hours=2)
    case.conn.commit()

    # 1. 统计 build_retention_fixed_bounds 调用次数：无底盘单次排产严格只构建 1 次。
    build_calls = []
    real_build = fixed_topology.build_retention_fixed_bounds

    def counted_build(*args, **kwargs):
        build_calls.append(1)
        return real_build(*args, **kwargs)

    for mod in (fixed_topology, run_input):
        monkeypatch.setattr(mod, "build_retention_fixed_bounds", counted_build)

    acc_auto = case.accept(
        key="r5-a2-auto-priority-filter",
        settings=case.settings(
            "B_RUSH_AUTO", "B_NORM_AUTO",
            start_date="2026-09-09", end_date="2026-09-10",
            missing_resource_policy="auto_assign", hold_window=None,
        ),
    )
    res_auto = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_auto["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_auto is not None and res_auto["state"] == "complete", res_auto
    assert len(build_calls) == 1, f"无底盘排产 RetentionFixedBounds 应只构建 1 次，实际 {len(build_calls)}"
    cand_auto = res_auto["candidates"][0]["candidate_ref"]
    rows = {
        op_id: (mid, oid)
        for op_id, mid, oid in case.conn.execute(
            "SELECT op_id, machine_id, operator_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (cand_auto,),
        ).fetchall()
    }
    assert rows[rush_op] == ("M1", "O1"), rows
    assert rows[norm_op] == ("M_NORM", "O_NORM_ONLY"), rows

    # 2. 全边不可达的自动派工批次 B_DEAD_AUTO 与健康批次混选 -> partial 候选且报 calendar_no_working_time。
    acc_dead = case.accept(
        key="r5-a2-auto-all-bad-pool",
        settings=case.settings(
            "B1", "B_DEAD_AUTO",
            start_date="2026-09-09", end_date="2026-09-10",
            missing_resource_policy="auto_assign", hold_window=None,
        ),
    )
    res_dead = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_dead["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_dead is not None and res_dead["state"] == "partial", res_dead
    cand_dead = res_dead["candidates"][0]["candidate_ref"]
    cand_client, _ = candidate_api(case)
    ws_dead = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand_dead}").get_json()["data"]
    summary_dead = ws_dead["candidate"]["unplanned_reason_summary"]
    assert summary_dead["has_window_truncation"] is False
    assert {item["code"]: item["operation_count"] for item in summary_dead["items"]} == {CALENDAR_NO_WORKING_TIME: 1}
    assert len(ws_dead["unplanned_operations"]) == 1
    assert ws_dead["unplanned_operations"][0]["reason"]["code"] == CALENDAR_NO_WORKING_TIME


def test_r6_a1_bounded_decode_horizon_exhaustion_downtime_and_empty_suffix_short_circuit(candidate_case, monkeypatch):
    """R6-A1 端到端：
    1. 停用轮班人员仅有单个 8h 个人班段，两道各 5h 工序各自单测可达，解码排完首道后第二道视界耗尽：
       不抛 6006 炸毁整轮，首道与健康兄弟批次正常入 partial 候选，第二道记 calendar_no_working_time 且 has_window_truncation=False；
    2. 唯一 8h 个人班段被整班设备停机占满（自动派工仅此边）：报 calendar_no_working_time 业务拒绝，不误报扩窗建议；
    3. 同一无班段人员挂 40 道不同工时/到料日工序，空班段后缀单调短路使 effective_day_segments 投影总次数 <= MAX_CALENDAR_DATES + 5。
    """
    from contextlib import nullcontext
    from datetime import timedelta

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    op_type_id = case.conn.execute(
        "SELECT op_type_id FROM BatchOperations WHERE id=?", (case.op_id,)
    ).fetchone()[0]
    _setup_inactive_shift_operator(case.conn, "O_ONE_SHIFT", machine_id="M1", profile_id="SP_ONE_SHIFT")
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_ONE_SHIFT','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','yes')"
    )
    case.batch("B_TWO_5H", quantity=1, priority="normal", ready_date="2026-09-09")
    op1_id = case.operation("B_TWO_5H", seq=1, machine_id="M1", operator_id="O_ONE_SHIFT", setup_hours=0, unit_hours=5)
    op2_id = case.operation("B_TWO_5H", seq=2, machine_id="M1", operator_id="O_ONE_SHIFT", setup_hours=0, unit_hours=5)
    case.conn.commit()

    # 1. 同一停用轮班人员单日 8h 班段排两道 5h + 健康批次 B1：batch_order 与 sgs 均产出 partial，绝不炸 6006。
    cand_client, _ = candidate_api(case)
    for mode in ("batch_order", "sgs"):
        case.config(dispatch_mode=mode)
        acc = case.accept(
            key=f"r6-a1-two-5h-{mode}",
            settings=case.settings(
                "B1", "B_TWO_5H",
                start_date="2026-09-09", end_date="2026-09-12",
                hold_window=None,
            ),
        )
        res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
            acc["run_ref"], admit_claim=nullcontext(True)
        )
        assert res is not None and res["state"] == "partial", (mode, res)
        cand_ref = res["candidates"][0]["candidate_ref"]
        scheduled_ids = {
            row[0]
            for row in case.conn.execute(
                "SELECT op_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?", (cand_ref,)
            ).fetchall()
        }
        assert {case.op_id, op1_id} <= scheduled_ids and op2_id not in scheduled_ids
        ws = cand_client.get(f"/api/workbench/v1/scheduling/candidates/{cand_ref}").get_json()["data"]
        assert ws["candidate"]["unplanned_reason_summary"]["has_window_truncation"] is False
        assert {item["code"]: item["operation_count"] for item in ws["candidate"]["unplanned_reason_summary"]["items"]} == {
            CALENDAR_NO_WORKING_TIME: 1
        }
        assert len(ws["unplanned_operations"]) == 1
        assert ws["unplanned_operations"][0]["reason"]["code"] == CALENDAR_NO_WORKING_TIME

    # 2. 唯一 8h 个人班段被整班设备停机占满（自动派工仅 M_DT + O_DT）：零行拒绝报 calendar_no_working_time，不给扩窗建议。
    case.conn.execute("INSERT INTO Machines(machine_id, name, status) VALUES ('M_DT', '停机专机', 'active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_DT', ?)", (op_type_id,))
    _setup_inactive_shift_operator(case.conn, "O_DT", machine_id="M_DT", profile_id="SP_DT")
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_DT','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','yes')"
    )
    from core.shared.local_datetime import datetime_to_us

    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code, status) "
        "VALUES ('M_DT', '2026-09-09T08:00:00', '2026-09-09T16:00:00', ?, ?, 'maintenance', 'active')",
        (datetime_to_us(datetime(2026, 9, 9, 8, 0, 0)), datetime_to_us(datetime(2026, 9, 9, 16, 0, 0))),
    )
    case.batch("B_DT_AUTO", quantity=1, priority="normal", ready_date="2026-09-09")
    case.operation("B_DT_AUTO", seq=1, machine_id="M_DT", operator_id=None, setup_hours=0, unit_hours=2)
    case.conn.commit()
    acc_dt = case.accept(
        key="r6-a1-downtime-full-shift",
        settings=case.settings(
            "B_DT_AUTO",
            start_date="2026-09-09", end_date="2026-09-12",
            missing_resource_policy="auto_assign", hold_window=None,
        ),
    )
    res_dt = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_dt["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_dt is not None and res_dt["state"] == "failed", res_dt
    assert res_dt["error"]["code"] == CALENDAR_NO_WORKING_TIME

    # 3. 空班段后缀单调短路：同一无班段人员挂 40 道不同工时/起点的工序，整次请求最多扫 3660 天一次。
    _setup_inactive_shift_operator(case.conn, "O_EMPTY_40", machine_id="M1", profile_id="SP_EMPTY_40")
    empty_batches = []
    for idx in range(40):
        bid = f"B_EMP_{idx:02d}"
        empty_batches.append(bid)
        ready = (date(2026, 9, 9) + timedelta(days=idx % 5)).isoformat()
        case.batch(bid, quantity=1, priority="normal", ready_date=ready)
        case.operation(bid, seq=1, machine_id="M1", operator_id="O_EMPTY_40", setup_hours=0, unit_hours=1 + (idx % 7))
    case.conn.commit()

    calls_for_empty = [0]
    real_eff = CalendarEngine.effective_day_segments

    def counted_eff(self, day, *, operator_id):
        if operator_id == "O_EMPTY_40":
            calls_for_empty[0] += 1
        return real_eff(self, day, operator_id=operator_id)

    monkeypatch.setattr(CalendarEngine, "effective_day_segments", counted_eff)
    acc_emp = case.accept(
        key="r6-a1-empty-suffix-40",
        settings=case.settings(
            "B1", *empty_batches,
            start_date="2026-09-09", end_date="2026-09-15",
            hold_window=None,
        ),
    )
    calls_for_empty[0] = 0
    res_emp = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_emp["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_emp is not None and res_emp["state"] == "partial", res_emp
    assert calls_for_empty[0] <= MAX_CALENDAR_DATES + 5, f"空班段后缀应单调短路至多扫 1 次视界，实际 {calls_for_empty[0]}"


def test_r6_a3_pre_excluded_merged_before_scoring_and_unplanned_reasons_unified(candidate_case):
    """R6-A3 端到端：
    1. pre_excluded_failures 在 SharedDecodeSession 评分与归档前一次合并：
       候选 artifact 中 failed_ops == 1、total_ops == scheduled_ops + failed_ops、score[0] == 1.0；
    2. 候选工作台未排表、候选 CSV 导出、方案对比工序明细与方案对比 CSV 导出同源展示 calendar_no_working_time 真实原因。
    """
    import csv
    import io
    from contextlib import nullcontext

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_support import api as candidate_api
    from tests.workbench.trial_adoption_support import op_ref

    case = candidate_case
    _setup_inactive_shift_operator(case.conn, "O_PRE_EX", machine_id="M1", profile_id="SP_PRE_EX")
    case.batch("B_PRE_EX", quantity=1, priority="normal", ready_date="2026-09-09")
    dead_op_id = case.operation("B_PRE_EX", seq=1, machine_id="M1", operator_id="O_PRE_EX", setup_hours=0, unit_hours=2)
    case.conn.commit()

    acc = case.accept(
        key="r6-a3-pre-excluded-unified",
        settings=case.settings("B1", "B_PRE_EX", start_date="2026-09-09", end_date="2026-09-12", hold_window=None),
    )
    dead_op_ref = op_ref(case.conn, dead_op_id)
    res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc["run_ref"], admit_claim=nullcontext(True)
    )
    assert res is not None and res["state"] == "partial", res
    run_ref = res["run_ref"]
    cand_ref = res["candidates"][0]["candidate_ref"]

    # 1. 归档评分与摘要同源：failed_ops 与 score 首位一致且 total_ops == scheduled_ops + failed_ops。
    artifact = json.loads(
        case.conn.execute(
            "SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (cand_ref,)
        ).fetchone()[0]
    )
    summ = artifact["summary"]
    assert summ["success"] is False
    assert summ["failed_ops"] == 1
    assert summ["total_ops"] == summ["scheduled_ops"] + summ["failed_ops"]
    assert artifact["metrics"]["completion"]["failure_detail_count"] == 1
    assert artifact["score"][0] == 1.0

    # 2. 候选工作台、候选导出、方案对比明细与方案对比导出四处未排原因完全同源。
    client, _ = candidate_api(case)
    ws_resp = client.get(f"/api/workbench/v1/scheduling/candidates/{cand_ref}").get_json()
    ws = ws_resp["data"]
    ws_token = ws_resp["meta"]["snapshot_ref"]
    [unplanned_row] = ws["unplanned_operations"]
    assert unplanned_row["operation_ref"] == dead_op_ref
    expected_reason = unplanned_row["reason"]
    assert expected_reason["code"] == CALENDAR_NO_WORKING_TIME
    assert "没有可用工作班段" in expected_reason["message"]

    cand_csv_resp = client.get(
        f"/api/workbench/v1/scheduling/candidates/{cand_ref}/export",
        query_string={"format": "csv", "snapshot_ref": ws_token},
    )
    assert cand_csv_resp.status_code == 200
    cand_csv_rows = list(csv.DictReader(io.StringIO(cand_csv_resp.data.decode("utf-8-sig"))))
    dead_cand_csv = next(r for r in cand_csv_rows if r["工序编号"].lstrip("'") == dead_op_ref)
    assert dead_cand_csv["未安排原因"].lstrip("'") == expected_reason["message"]

    dec_resp = client.get(
        f"/api/workbench/v1/scheduling/runs/{run_ref}/decision/operations",
        query_string={"selected_candidate_ref": cand_ref, "reference_candidate_ref": cand_ref},
    ).get_json()
    dec_token = dec_resp["meta"]["snapshot_ref"]
    dead_dec = next(r for r in dec_resp["data"]["items"] if r["operation_ref"] == dead_op_ref)
    assert dead_dec["after_state"]["reason"] == expected_reason
    assert dead_dec["before_state"]["reason"] == expected_reason

    dec_csv_resp = client.get(
        f"/api/workbench/v1/scheduling/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cand_ref,
            "reference_candidate_ref": cand_ref,
            "snapshot_ref": dec_token,
            "section": "operations",
            "format": "csv",
        },
    )
    assert dec_csv_resp.status_code == 200
    dec_csv_rows = list(csv.DictReader(io.StringIO(dec_csv_resp.data.decode("utf-8-sig"))))
    dead_dec_csv = next(r for r in dec_csv_rows if r["工序永久编号"].lstrip("'") == dead_op_ref)
    assert dead_dec_csv["所选未排说明"].lstrip("'") == expected_reason["message"]
    assert dead_dec_csv["基准未排说明"].lstrip("'") == expected_reason["message"]


def test_r6_a2_improve_graph_search_short_and_long_auto_assign_no_capacity_collision(candidate_case):
    """R6-A2 端到端：improve 图优化下，同设备同工种同窗口的短工序（含 4h 短班人员）与长工序（排除 4h 短班人员）
    共享工作台计算与图容量特征，均准确排入且绝不串值或触发 6006。"""
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    _setup_inactive_shift_operator(case.conn, "O_4H_ONLY", machine_id="M1", profile_id="SP_4H_ONLY")
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_4H_ONLY','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"12:00\",\"day_offset\":0}]',1.0,'yes','yes')"
    )
    case.batch("B_SHORT_2H", quantity=1, priority="normal", due_date="2026-09-10", ready_date="2026-09-09")
    short_op = case.operation("B_SHORT_2H", seq=1, machine_id="M1", operator_id=None, setup_hours=0, unit_hours=2)
    case.batch("B_LONG_6H", quantity=1, priority="normal", due_date="2026-09-10", ready_date="2026-09-09")
    long_op = case.operation("B_LONG_6H", seq=1, machine_id="M1", operator_id=None, setup_hours=0, unit_hours=6)
    case.config(algo_mode="improve", time_budget_seconds=5)
    case.conn.commit()

    acc = case.accept(
        key="r6-a2-improve-short-long",
        settings=case.settings(
            "B_SHORT_2H", "B_LONG_6H",
            start_date="2026-09-09", end_date="2026-09-12",
            missing_resource_policy="auto_assign", hold_window=None,
        ),
    )
    res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc["run_ref"], admit_claim=nullcontext(True)
    )
    assert res is not None and res["state"] == "complete", res
    cand_ref = res["candidates"][0]["candidate_ref"]
    by_op = {
        op_id: oid
        for op_id, oid in case.conn.execute(
            "SELECT op_id, operator_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?", (cand_ref,)
        ).fetchall()
    }
    assert by_op[long_op] == "O1"
    assert by_op[short_op] in ("O_4H_ONLY", "O1")


def test_r6_a4_ready_date_freshness_matches_ready_check_across_candidate_and_trial(candidate_case):
    """R6-A4 端到端：
    - ready_check=False 时修改 Batches.ready_date：候选采用与试调采用均正常放行，不报 snapshot_stale / scenario_work_changed；
    - ready_check=True 时修改 Batches.ready_date：候选采用准确报 snapshot_stale，试调采用准确报 scenario_work_changed。
    """
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
    from tests.workbench.trial_adoption_support import INTENT as TRIAL_INTENT
    from tests.workbench.trial_adoption_support import service as trial_adoption_service
    from tests.workbench.trial_support import create as create_trial
    from tests.workbench.trial_support import service as trial_draft_service

    case = candidate_case

    def run_once(key: str, *, ready_check: bool) -> str:
        acc = case.accept(
            key=key,
            settings=case.settings(
                "B1",
                start_date="2026-09-09", end_date="2026-09-12",
                ready_check=ready_check, hold_window=None,
            ),
        )
        res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
            acc["run_ref"], admit_claim=nullcontext(True)
        )
        assert res is not None and res["state"] == "complete", res
        return res["candidates"][0]["candidate_ref"]

    # 1. ready_check=False：改 ready_date 后候选采用与试调采用均放行。
    cand_off = run_once("r6-a4-off-candidate-01", ready_check=False)
    draft_off = create_trial(case, {"base": {"candidate_ref": cand_off}}, key="r6-a4-off-trial-01")
    scen_off = trial_draft_service(case.conn).save(
        draft_off["draft_ref"],
        {"name": "R6-A4-OFF"},
        draft_off["write_context"]["write_token"],
        "r6-a4-off-save-01",
    )["data"]
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-12' WHERE batch_id='B1'")
    case.conn.commit()

    adopter = candidate_adoption_service(case.conn)
    cand_off_preview = adopter.preview(cand_off)
    assert cand_off_preview["validation"]["can_adopt"] is True, cand_off_preview

    trial_adopter = trial_adoption_service(case.conn)
    trial_off_preview = trial_adopter.preview(scen_off["scenario_ref"])
    assert trial_off_preview["validation"]["can_adopt"] is True, trial_off_preview
    adopted_trial = trial_adopter.adopt(
        scen_off["scenario_ref"],
        trial_off_preview["write_context"]["write_token"],
        "r6-a4-off-trial-adopt-01",
        TRIAL_INTENT,
    )
    assert adopted_trial["result"] == "committed", adopted_trial

    # 2. ready_check=True：改 ready_date 后候选采用拦在 snapshot_stale，试调采用拦在 scenario_work_changed。
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.commit()
    cand_on = run_once("r6-a4-on-candidate-01", ready_check=True)
    draft_on = create_trial(case, {"base": {"candidate_ref": cand_on}}, key="r6-a4-on-trial-01")
    scen_on = trial_draft_service(case.conn).save(
        draft_on["draft_ref"],
        {"name": "R6-A4-ON"},
        draft_on["write_context"]["write_token"],
        "r6-a4-on-save-01",
    )["data"]
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-12' WHERE batch_id='B1'")
    case.conn.commit()

    from core.models.workbench_command import WorkbenchCommandRejected

    with pytest.raises(WorkbenchCommandRejected) as cand_on_exc:
        adopter.preview(cand_on)
    assert cand_on_exc.value.code == "snapshot_stale"

    trial_on_preview = trial_adopter.preview(scen_on["scenario_ref"])
    assert trial_on_preview["validation"]["can_adopt"] is False
    assert any(
        item["code"] == "scenario_work_changed" for item in trial_on_preview["validation"]["issues"]
    ), trial_on_preview

    # 3. ready_check=False 候选取回后再采用也放行（确认非试调路径的候选采用提交链路同样正常）。
    cand_off2 = run_once("r6-a4-off-candidate-02", ready_check=False)
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-14' WHERE batch_id='B1'")
    case.conn.commit()
    cand_off2_preview = adopter.preview(cand_off2)
    assert cand_off2_preview["validation"]["can_adopt"] is True, cand_off2_preview
    adopted_cand = adopter.adopt(
        cand_off2,
        cand_off2_preview["write_context"]["write_token"],
        "r6-a4-off-cand-adopt-02",
        CAND_INTENT,
    )
    assert adopted_cand["result"] == "committed", adopted_cand


def test_r7_a1_empty_span_memo_native_decode_fixed_successor_narrow_read_and_tristate(candidate_case, monkeypatch):
    """R7-A1 端到端回归：
    1. CalendarEngine 实例级空区间记忆：起始日仅因游标晚于早班未命中时绝不误标全天为空；后续原生解码 O(1) 短路；
       with_global_rows 派生隔离且 discard_operator_policy 准确失效；
    2. 停用轮班人员带固定后道 finish_by：前检与 Worker 100% 同源归因 calendar_no_working_time（不误报固定后道冲突、
       无扩窗建议），且排查提示覆盖设备停机与设备和人员占用；
    3. 方案对比分页与 CSV 导出未排主因走定点窄读（零触发 DecisionSource.saved_run / CandidateStore.candidate；
       全排无普通未排时 0 额外 SQL；已退役 active=0 的 WorkbenchPlanSourceRefs 仍可解析）；
    4. 三态 calendar_duration_verdict：候选采用与试调遇到全休班次分别归入 candidate_constraint_unproven / calendar_unproven。
    """
    import csv
    import io
    from contextlib import nullcontext

    from core.errors import BusinessError, ErrorCode
    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
    from core.services.scheduler.calendar.engine import CalendarEngine, CalendarInputs
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision_source import DecisionSource
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
    from tests.workbench.run_candidate_support import api as candidate_api
    from tests.workbench.trial_support import create as create_trial
    from tests.workbench.trial_support import read_draft

    # 1. CalendarEngine 实例级空区间记忆、起始日非空保护、with_global_rows 隔离与 discard_operator_policy 失效。
    engine = CalendarEngine(
        CalendarInputs(
            defaults=(),
            public_days=(),
            personal_days=[
                {
                    "operator_id": "O_PART",
                    "date": "2026-09-09",
                    "day_type": "workday",
                    "periods_json": '[{"start":"08:00","end":"12:00","day_offset":0}]',
                    "efficiency": 1.0,
                    "allow_normal": "yes",
                    "allow_urgent": "yes",
                    "remark": "",
                }
            ],
            operator_profiles=[{"operator_id": "O_PART", "shift_profile_id": "SP_REST"}],
            shift_profiles=[{"profile_id": "SP_REST", "name": "全休", "anchor_date": "2026-09-01", "cycle_days": 1, "status": "active"}],
            shift_patterns=[{"profile_id": "SP_REST", "day_offset": 0, "is_rest": 1, "periods_json": "[]"}],
        )
    )
    seg_calls = [0]
    orig_allowed = CalendarEngine._allowed_segments

    def counted_allowed(self, day, *, priority, operator_id):
        if operator_id == "O_PART":
            seg_calls[0] += 1
        return orig_allowed(self, day, priority=priority, operator_id=operator_id)

    with monkeypatch.context() as mp:
        mp.setattr(CalendarEngine, "_allowed_segments", counted_allowed)
        with pytest.raises(BusinessError) as exc_first:
            engine.adjust_to_working_time(datetime(2026, 9, 9, 14, 0), priority="normal", operator_id="O_PART")
        assert exc_first.value.code == ErrorCode.CALENDAR_ERROR
        first_calls = seg_calls[0]
        assert first_calls == MAX_CALENDAR_DATES

        # 2026-09-09 当日有 08:00-12:00 班段，绝未被误记入空区间。
        assert engine.adjust_to_working_time(datetime(2026, 9, 9, 9, 0), priority="normal", operator_id="O_PART") == datetime(
            2026, 9, 9, 9, 0
        )

        # 后续游标越过早班或从次日起扫，直接命中空区间 O(1) 短路（仅多查少量右移新日）。
        seg_calls[0] = 0
        for day_offset in range(10):
            with pytest.raises(BusinessError):
                engine.adjust_to_working_time(
                    datetime(2026, 9, 9 + day_offset, 15, 0), priority="normal", operator_id="O_PART"
                )
        assert seg_calls[0] <= 20, seg_calls[0]

        # with_global_rows 派生实例必须隔离空区间缓存；discard_operator_policy 必须失效原实例缓存。
        derived = engine.with_global_rows(engine.global_rows)
        assert derived.empty_span_end(date(2026, 9, 10), op_key="O_PART", priority_bit=1) is None
        assert engine.empty_span_end(date(2026, 9, 10), op_key="O_PART", priority_bit=1) is not None
        engine.discard_operator_policy("O_PART")
        assert engine.empty_span_end(date(2026, 9, 10), op_key="O_PART", priority_bit=1) is None

    # 2. 全排无普通未排：0 额外查询（不触碰 operation_ids_by_refs 与 candidate_failure_details_json）；
    #    随后切 O1 到全休班次验证候选采用与试调三态 unproven 映射，完成后恢复 O1 继续测后续场景。
    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.commit()
    dec_client, _ = candidate_api(case)

    acc_full = case.accept(
        key="r7-a1-narrow-full",
        settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-12", hold_window=None),
    )
    res_full = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_full["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_full is not None and res_full["state"] == "complete", res_full
    full_cand_ref = res_full["candidates"][0]["candidate_ref"]
    with monkeypatch.context() as mp:
        mp.setattr(
            WorkbenchPlanIdentityRepository,
            "operation_ids_by_refs",
            lambda *_a, **_kw: pytest.fail("全排无普通未排不应查询 WorkbenchPlanSourceRefs"),
        )
        mp.setattr(
            WorkbenchRunRepository,
            "candidate_failure_details_json",
            lambda *_a, **_kw: pytest.fail("全排无普通未排不应查询 WorkbenchRunCandidates"),
        )
        full_resp = dec_client.get(
            f"/api/workbench/v1/scheduling/runs/{acc_full['run_ref']}/decision/operations",
            query_string={
                "comparison_mode": "candidates",
                "reference_candidate_ref": full_cand_ref,
                "selected_candidate_ref": full_cand_ref,
            },
        )
        assert full_resp.status_code == 200

    # 3. 三态 calendar_duration_verdict：候选采用与试调在 O1 切到全休班次后归入 unproven 而非 duration_conflict。
    trial_draft = create_trial(case, {"base": {"candidate_ref": full_cand_ref}}, key="r7-a1-tristate-trial-01")
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) "
        "VALUES ('SP_R7_REST','全休','2026-09-01',1)"
    )
    case.conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('SP_R7_REST',0,1,'[]')"
    )
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('O1','SP_R7_REST')")
    case.conn.commit()

    adopt_preview = candidate_adoption_service(case.conn).preview(full_cand_ref)
    assert adopt_preview["validation"]["can_adopt"] is False
    assert [item["code"] for item in adopt_preview["validation"]["issues"]] == ["candidate_constraint_unproven"]

    trial_reread = read_draft(case.conn, trial_draft["draft_ref"])
    assert trial_reread["validation"]["constraints_status"] == "blocked"
    assert "calendar_unproven" in {item["code"] for item in trial_reread["validation"]["issues"]}
    assert "calendar_duration_conflict" not in {item["code"] for item in trial_reread["validation"]["issues"]}

    case.conn.execute("DELETE FROM WorkbenchOperatorProfiles WHERE operator_id='O1'")
    case.conn.commit()

    # 4. 停用轮班人员带固定后道 finish_by：前检与 Worker 同源归因 calendar_no_working_time（无扩窗建议、不误报固定后道），
    #    且方案对比分页/导出未排主因走定点窄读（零加载 saved_run / CandidateStore.candidate，退役 ref 仍可解析）。
    _setup_inactive_shift_operator(case.conn, "O_OFF_FIX", machine_id="M1", profile_id="SP_OFF_FIX")
    case.batch("B_OFF_FIX", quantity=2)
    op_off1 = case.operation("B_OFF_FIX", seq=1, machine_id="M1", operator_id="O_OFF_FIX", setup_hours=0, unit_hours=2)
    op_off2 = case.operation("B_OFF_FIX", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": op_off1, "machine_id": "M1", "operator_id": "O_OFF_FIX",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op_off2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    assert case.command(
        "create",
        case.task(1, op_off2),
        case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00", effective_processing_hours=1.0),
    )["result"] == "committed"
    op_off2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_off2),)
    ).fetchone()[0]
    pause_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5)
    ).register_pause(op_off2_ref, {"reason": "待检", "declared_operator": "班长"}, request_key="r7-off-fix-pause-01")
    assert pause_res["result"] == "committed", pause_res

    pf_off = PreflightService(case.conn).evaluate_input(
        case.settings("B_OFF_FIX", start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 13, 10, 0),
    ).data
    assert pf_off["capacity_overview"]["sufficient"] is False
    assert pf_off["capacity_overview"]["recommended_end_date"] is None
    warn_msgs = [w["message"] for w in pf_off["warnings"]]
    assert any("无可用班段" in msg and "固定后道" not in msg for msg in warn_msgs), warn_msgs

    # 仅排 B_OFF_ONLY：零行拒绝报 calendar_no_working_time，文案覆盖停机与占用。
    case.batch("B_OFF_ONLY", quantity=1)
    op_only_dead = case.operation("B_OFF_ONLY", seq=1, machine_id="M1", operator_id="O_OFF_FIX", setup_hours=0, unit_hours=2)
    case.conn.commit()
    acc_zero = case.accept(
        key="r7-a1-zero-row-off",
        settings=case.settings("B_OFF_ONLY", start_date="2026-09-09", end_date="2026-09-12", hold_window=None),
    )
    res_zero = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_zero["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_zero is not None and res_zero["state"] == "failed", res_zero
    assert res_zero["error"]["code"] == CALENDAR_NO_WORKING_TIME
    assert "设备停机" in res_zero["error"]["message"] and "设备和人员占用" in res_zero["error"]["message"]

    # 含普通未排工序的方案对比分页与 CSV 导出：走定点窄读且涵盖 active=0 退役记录。
    acc_partial = case.accept(
        key="r7-a1-narrow-partial",
        settings=case.settings("B1", "B_OFF_ONLY", start_date="2026-09-09", end_date="2026-09-12", hold_window=None),
    )
    res_partial = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 8, 0, 0)).execute(
        acc_partial["run_ref"], admit_claim=nullcontext(True)
    )
    assert res_partial is not None and res_partial["state"] == "partial", res_partial
    partial_run_ref = acc_partial["run_ref"]
    partial_cand_ref = res_partial["candidates"][0]["candidate_ref"]
    from tests.workbench.batch_support import delete_batch

    dead_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_only_dead),)
    ).fetchone()[0]
    delete_batch(case.conn, "B_OFF_ONLY")
    assert case.conn.execute(
        "SELECT active FROM WorkbenchPlanSourceRefs WHERE ref=?", (dead_ref,)
    ).fetchone()[0] == 0

    with monkeypatch.context() as mp:
        mp.setattr(
            DecisionSource,
            "saved_run",
            property(lambda _self: pytest.fail("方案对比未排分页/导出不应加载 source.saved_run/facts")),
        )
        mp.setattr(
            CandidateStore,
            "candidate",
            lambda *_a, **_kw: pytest.fail("方案对比未排分页/导出不应整工件读取 CandidateStore.candidate"),
        )
        page_resp = dec_client.get(
            f"/api/workbench/v1/scheduling/runs/{partial_run_ref}/decision/operations",
            query_string={
                "comparison_mode": "candidates",
                "reference_candidate_ref": partial_cand_ref,
                "selected_candidate_ref": partial_cand_ref,
            },
        )
        assert page_resp.status_code == 200, page_resp.get_json()
        page_payload = page_resp.get_json()
        page_items = page_payload["data"]["items"]
        dead_item = next(item for item in page_items if item["operation_ref"] == dead_ref)
        assert dead_item["after_state"]["reason"]["code"] == CALENDAR_NO_WORKING_TIME
        assert dead_item["before_state"]["reason"]["code"] == CALENDAR_NO_WORKING_TIME
        assert "设备停机" in dead_item["after_state"]["reason"]["message"]

        export_resp = dec_client.get(
            f"/api/workbench/v1/scheduling/runs/{partial_run_ref}/decision/export",
            query_string={
                "section": "operations",
                "format": "csv",
                "snapshot_ref": page_payload["meta"]["snapshot_ref"],
                "comparison_mode": "candidates",
                "reference_candidate_ref": partial_cand_ref,
                "selected_candidate_ref": partial_cand_ref,
            },
        )
        assert export_resp.status_code == 200
        csv_rows = list(csv.DictReader(io.StringIO(export_resp.data.decode("utf-8-sig"))))
        dead_csv = next(r for r in csv_rows if r["工序永久编号"].lstrip("'") == dead_ref)
        assert dead_csv["所选未排说明"].lstrip("'") == dead_item["after_state"]["reason"]["message"]


def test_r8_a1_single_shift_and_downtime_fixed_successor_deadline_all_cards(candidate_case):
    """R8-A1 端到端（A/B/C 全候选卡同源）：
    1. 单班 08:00-16:00 下 10h 前道赶 12:00 固定后道：前检、Worker 与 A/B/C 全候选卡均报
       fixed_successor_deadline_exceeded + 后序 predecessor_excluded，不误报 calendar_no_working_time，
       has_window_truncation=False，公开文案输出自然中文且绝无“预计完工 -”；
    2. 单班 08:00-16:00 下 3h 前道遇 08:00-14:00 设备停机避让越过 12:00 固定后道：A/B/C 全候选卡均报
       fixed_successor_deadline_exceeded；对比停机 08:00-16:00 吃掉唯一整班时准确报 calendar_no_working_time。
    """
    from contextlib import nullcontext

    from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.shared.local_datetime import datetime_to_us
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.run_candidate_support import api as candidate_api

    case = candidate_case
    case.conn.execute("DELETE FROM WorkCalendar")
    case.conn.execute("DELETE FROM OperatorCalendar")
    case.conn.execute(
        "INSERT OR REPLACE INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    # 构造仅 2026-09-09 08:00-16:00 一班（其余 3660 天全休）的专属操作员 O_ONE_SHIFT，以及独立设备 M_LONG / M_DT。
    op_type_id = case.conn.execute("SELECT op_type_id FROM BatchOperations WHERE id=?", (case.op_id,)).fetchone()[0]
    for mid, mname in (("M_LONG", "长工时测试机"), ("M_DT", "停机测试机")):
        case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')", (mid, mname))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)", (mid, op_type_id))
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O_ONE_SHIFT','单班人员','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O_ONE_SHIFT','M_LONG')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O_ONE_SHIFT','M_DT')")
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) "
        "VALUES ('SP_R8_REST','全休底盘','2026-09-01',1)"
    )
    case.conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('SP_R8_REST',0,1,'[]')"
    )
    case.conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id,skills_declared) "
        "VALUES ('O_ONE_SHIFT','SP_R8_REST',0)"
    )
    case.conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,periods_json,efficiency,allow_normal,allow_urgent) "
        "VALUES ('O_ONE_SHIFT','2026-09-09','workday','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]',1.0,'yes','yes')"
    )

    # 场景 1：10h 前道赶 12:00 固定后道（单班 08:00-16:00 跨过 12:00 后无后续班段）。
    case.batch("B_LONG_FIX", quantity=2)
    op_long1 = case.operation("B_LONG_FIX", seq=1, machine_id="M_LONG", operator_id="O_ONE_SHIFT", setup_hours=0, unit_hours=5)
    op_long2 = case.operation("B_LONG_FIX", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)

    # 场景 2：3h 前道遇停机避让赶 12:00 固定后道（无停机 08:00-11:00 可行，进求解器原生 _walk）。
    case.batch("B_DT_FIX", quantity=2)
    op_dt1 = case.operation("B_DT_FIX", seq=1, machine_id="M_DT", operator_id="O_ONE_SHIFT", setup_hours=0, unit_hours=1.5)
    op_dt2 = case.operation("B_DT_FIX", seq=2, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1)

    # 让 B1 拥有合法的 v1 底盘安排（45 分钟工时 09:00-09:45），op_long2/op_dt2 登记暂停（从 A 卡底盘释放），
    # op_long1/op_dt1 待新排 -> 确保 A/B/C 三张策略卡全部产出且全部覆盖同一前道失败路径。
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T09:45:00"},
            {"op_id": op_long2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
            {"op_id": op_dt2, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T14:00:00", "end_time": "2026-09-09T16:00:00"},
        ],
    )
    case.conn.commit()

    # 为 op_long2 和 op_dt2 登记 12:00 开工并暂停，确立 op_long1 / op_dt1 的 fixed_finish_by = 2026-09-09 12:00。
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 13, 5))
    for idx, succ_op in enumerate((op_long2, op_dt2), start=1):
        assert case.command(
            "create",
            case.task(1, succ_op),
            case.values(1, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00",
                        effective_processing_hours=1.0),
        )["result"] == "committed"
        succ_ref = case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(succ_op),)
        ).fetchone()[0]
        res_pause = progress.register_pause(
            succ_ref, {"reason": "待前序", "declared_operator": "班长"}, request_key=f"r8-a1-pause-00{idx:02d}"
        )
        assert res_pause["result"] == "committed", res_pause

    op_long1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_long1),)
    ).fetchone()[0]
    op_dt1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_dt1),)
    ).fetchone()[0]

    # 1a. 前检：B_LONG_FIX 识别固定后道冲突而非无可用班段。
    pf_long = PreflightService(case.conn).evaluate_input(
        case.settings("B_LONG_FIX", start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
        material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 9, 13, 10, 0),
    ).data
    assert pf_long["capacity_overview"]["sufficient"] is False
    assert pf_long["capacity_overview"]["recommended_end_date"] is None
    long_warns = [w["message"] for w in pf_long["warnings"]]
    assert any("固定后道" in msg for msg in long_warns), long_warns
    assert not any("无可用班段" in msg for msg in long_warns), long_warns

    cand_client, _ = candidate_api(case)

    def _run_all_cards(batch_ids, key):
        acc = case.accept(
            key=key,
            settings=case.settings(*batch_ids, start_date="2026-09-09", end_date="2026-09-10", hold_window=None),
        )
        res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 9, 13, 10, 0)).execute(
            acc["run_ref"], admit_claim=nullcontext(True)
        )
        assert res is not None and res["state"] == "partial", (key, res)
        assert len(res["candidates"]) == 3, (key, [c["label"] for c in res["candidates"]])
        cards = []
        for cand in res["candidates"]:
            ws = cand_client.get(
                f"/api/workbench/v1/scheduling/candidates/{cand['candidate_ref']}"
            ).get_json()["data"]
            cards.append((cand["label"], ws))
        return cards

    # 1b. Worker A/B/C 全候选卡：10h 前道赶 12:00 固定后道。
    for label, ws in _run_all_cards(("B1", "B_LONG_FIX"), "r8-a1-long-10h-0001"):
        summary = ws["candidate"]["unplanned_reason_summary"]
        assert summary["has_window_truncation"] is False, (label, summary)
        counts = {item["code"]: item["operation_count"] for item in summary["items"]}
        assert counts == {FIXED_SUCCESSOR_DEADLINE_EXCEEDED: 1, "predecessor_excluded": 1}, (label, counts)
        assert CALENDAR_NO_WORKING_TIME not in counts, (label, counts)
        row = next(item for item in ws["unplanned_operations"] if item["operation_ref"] == op_long1_ref)
        assert row["reason"]["code"] == FIXED_SUCCESSOR_DEADLINE_EXCEEDED, (label, row)
        assert "无法在后道开工前完成" in row["reason"]["message"], (label, row)
        assert "预计完工 -" not in row["reason"]["message"], (label, row)

    # 2a. 3h 前道 + 08:00-14:00 停机避让越过 12:00 固定后道 -> A/B/C 全候选卡均对 op_dt1 报 fixed_successor_deadline_exceeded
    #     （同底盘的 B_LONG_FIX 同步保持 fixed_successor_deadline_exceeded，合计 2 道、零误报 calendar_no_working_time）。
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M_DT','2026-09-09T08:00:00','2026-09-09T14:00:00',?,?,'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 8, 0, 0)), datetime_to_us(datetime(2026, 9, 9, 14, 0, 0))),
    )
    case.conn.commit()
    for label, ws in _run_all_cards(("B1", "B_DT_FIX"), "r8-a1-dt-partial-08-14"):
        summary = ws["candidate"]["unplanned_reason_summary"]
        assert summary["has_window_truncation"] is False, (label, summary)
        counts = {item["code"]: item["operation_count"] for item in summary["items"]}
        assert counts.get(FIXED_SUCCESSOR_DEADLINE_EXCEEDED) == 2, (label, counts)
        assert CALENDAR_NO_WORKING_TIME not in counts, (label, counts)
        row = next(item for item in ws["unplanned_operations"] if item["operation_ref"] == op_dt1_ref)
        assert row["reason"]["code"] == FIXED_SUCCESSOR_DEADLINE_EXCEEDED, (label, row)
        assert "无法在后道开工前完成" in row["reason"]["message"], (label, row)
        assert "预计完工 -" not in row["reason"]["message"], (label, row)

    # 2b. 对照组：停机 08:00-16:00 吃掉唯一整班 -> A/B/C 全候选卡对 op_dt1 准确报 calendar_no_working_time，
    #     同底盘 op_long1 仍独立保持 fixed_successor_deadline_exceeded（两类归因互不串扰）。
    case.conn.execute(
        "UPDATE MachineDowntimes SET end_time='2026-09-09T16:00:00', end_us=? WHERE machine_id='M_DT'",
        (datetime_to_us(datetime(2026, 9, 9, 16, 0, 0)),),
    )
    case.conn.commit()
    for label, ws in _run_all_cards(("B1", "B_DT_FIX"), "r8-a1-dt-full-08-16"):
        summary = ws["candidate"]["unplanned_reason_summary"]
        assert summary["has_window_truncation"] is False, (label, summary)
        counts = {item["code"]: item["operation_count"] for item in summary["items"]}
        assert counts.get(CALENDAR_NO_WORKING_TIME) == 1, (label, counts)
        assert counts.get(FIXED_SUCCESSOR_DEADLINE_EXCEEDED) == 1, (label, counts)
        dt_row = next(item for item in ws["unplanned_operations"] if item["operation_ref"] == op_dt1_ref)
        long_row = next(item for item in ws["unplanned_operations"] if item["operation_ref"] == op_long1_ref)
        assert dt_row["reason"]["code"] == CALENDAR_NO_WORKING_TIME, (label, dt_row)
        assert long_row["reason"]["code"] == FIXED_SUCCESSOR_DEADLINE_EXCEEDED, (label, long_row)


def test_r8_a2_ready_check_on_trial_delivery_material_review_and_wip_continuation(candidate_case):
    """R8-A2 端到端（ready_check=True，含 save_and_adopt、WorkbenchPlanImpacts 与在制续占）：
    1. 候选根与正式计划根：09-10 登记 09-11 到货、09-14 开工，建试调草稿后推进时钟至 09-11 经公开
       materials_update 原样复核（Batches.ready_status no->yes），草稿交付保持 complete 且校验 valid，
       经公开 /save-and-adopt-preview + /save-and-adopt 一步保存并采用后，方案回读与 WorkbenchPlanImpacts 均为 complete；
    2. 未复核在制续占批次（ready_check=True）改 ready_status='no' 后校验 valid 且当前侧交付保持 complete，
       未复核普通计划批次改 ready_status='no' 仍报 batch_not_ready 且当前侧交付为 unknown。
    """
    import json
    from contextlib import nullcontext

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import batch_route_client, detail, post
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
    from tests.workbench.trial_adoption_support import api as trial_api
    from tests.workbench.trial_support import create as create_trial
    from tests.workbench.trial_support import read_draft, read_scenario
    from web.runtime_host import install_wall_clock

    case = candidate_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_R8','钛合金','件')")
    case.conn.commit()

    b1_ref = case.ref("batch", "B1")
    mat_ref = case.ref("material", "MAT_R8")
    b1_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(case.op_id),)
    ).fetchone()[0]

    batches_client = batch_route_client(case.conn)
    batch_clock = [datetime(2026, 9, 10, 9, 0, 0)]
    install_wall_clock(batches_client.application, lambda: batch_clock[0])

    # 1. 09-10 登记 09-11 到货（此时 Batches.ready_status='no'），在 09-14 开工排产。
    init_resp = post(
        batches_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": mat_ref,
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": b1_op_ref,
                "arrivals": [{"arrival_date": "2026-09-11", "quantity": 2}],
            }],
        },
        key="r8-a2-init-mat-0001",
        ref=b1_ref,
    )
    assert init_resp.status_code == 200, init_resp.get_json()
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B1'").fetchone()[0] == "no"
    row_key = detail(batches_client, b1_ref)["data"]["materials"]["requirements"][0]["row_key"]

    acc = case.accept(
        key="r8-a2-run-000001",
        settings=case.settings("B1", start_date="2026-09-14", end_date="2026-09-16", ready_check=True, hold_window=None),
    )
    run_res = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 5, 0)).execute(
        acc["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_res is not None and run_res["state"] == "complete", run_res
    cand_ref = run_res["candidates"][0]["candidate_ref"]

    # 候选根先建草稿（此时无官方基线，与采用前一致），再将候选采用为 v1 正式计划并建正式计划根草稿。
    cand_draft = create_trial(case, {"base": {"candidate_ref": cand_ref}}, key="r8-a2-cand-draft-01")
    adopter = candidate_adoption_service(case.conn)
    adopt_prev = adopter.preview(cand_ref)
    assert adopt_prev["validation"]["can_adopt"] is True, adopt_prev
    v1_plan = adopter.adopt(cand_ref, adopt_prev["write_context"]["write_token"], "r8-a2-adopt-v1-01", INTENT)[
        "data"
    ]["official_plan"]
    plan_draft = create_trial(case, {"base": {"plan_ref": v1_plan["plan_ref"]}}, key="r8-a2-plan-draft-01")

    # 推进时钟至 09-11 并经公开 materials_update 原样复核 -> 触发 Batches.ready_status 从 no 翻转为 yes。
    batch_clock[0] = datetime(2026, 9, 11, 9, 0, 0)
    review_resp = post(
        batches_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row_key,
                "material_ref": mat_ref,
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": b1_op_ref,
                "arrivals": [{"arrival_date": "2026-09-11", "quantity": 2}],
            }],
        },
        key="r8-a2-review-mat-0001",
        ref=b1_ref,
    )
    assert review_resp.status_code == 200, review_resp.get_json()
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B1'").fetchone()[0] == "yes"

    # 候选根草稿在基线版本变动后只读核验交付与约束保持 complete / valid；再新建基于当前正式版的候选根草稿验证一步保存并采用。
    cand_reread = read_draft(case.conn, cand_draft["draft_ref"])
    assert cand_reread["impacts"][0]["after"]["completion_state"] == "complete", cand_reread["impacts"]
    assert cand_reread["validation"]["constraints_status"] == "valid", cand_reread["validation"]

    # 正式计划根草稿经公开 /save-and-adopt-preview + /save-and-adopt 一步保存并采用。
    plan_reread = read_draft(case.conn, plan_draft["draft_ref"])
    assert plan_reread["impacts"][0]["after"]["completion_state"] == "complete", plan_reread["impacts"]
    assert plan_reread["validation"]["constraints_status"] == "valid", plan_reread["validation"]

    t_client = trial_api(case)
    path = f"/api/workbench/v1/trial/drafts/{plan_reread['draft_ref']}"
    sa_prev = t_client.post(path + "/save-and-adopt-preview", json={"expected_revision": plan_reread["revision"]})
    assert sa_prev.status_code == 200, sa_prev.get_json()
    sa_prev_data = sa_prev.get_json()["data"]
    assert sa_prev_data["validation"]["can_adopt"] is True, sa_prev_data
    sa_commit = t_client.post(
        path + "/save-and-adopt",
        json={
            "write_token": sa_prev_data["write_context"]["write_token"],
            "request_key": "r8-a2-save-and-adopt-plan-01",
            "input": {"name": "R8-A2正式计划根一步采用", "reason": "复核到料保持完整", "declared_operator": "计划员"},
        },
    )
    assert sa_commit.status_code == 200, sa_commit.get_json()
    scenario_ref = sa_commit.get_json()["data"]["scenario_ref"]
    reopened = read_scenario(case.conn, scenario_ref)
    assert reopened["impacts"][0]["after"]["completion_state"] == "complete", reopened["impacts"]
    persisted_row = case.conn.execute(
        "SELECT details_json FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario' AND target_ref=?",
        (scenario_ref,),
    ).fetchone()
    assert persisted_row is not None
    assert json.loads(persisted_row["details_json"])["after"]["completion_state"] == "complete"

    # 候选根（以最新正式计划 v2 为基线重跑候选）再走一遍 09-10 建稿 -> 09-11 复核 -> 一步 save-and-adopt。
    batch_clock[0] = datetime(2026, 9, 10, 9, 30, 0)
    reset_resp = post(
        batches_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row_key,
                "material_ref": mat_ref,
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": b1_op_ref,
                "arrivals": [{"arrival_date": "2026-09-11", "quantity": 2}],
            }],
        },
        key="r8-a2-reset-mat-0001",
        ref=b1_ref,
    )
    assert reset_resp.status_code == 200, reset_resp.get_json()
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B1'").fetchone()[0] == "no"
    acc2 = case.accept(
        key="r8-a2-run-000002",
        settings=case.settings("B1", start_date="2026-09-14", end_date="2026-09-16", ready_check=True, hold_window=None),
    )
    run_res2 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 35, 0)).execute(
        acc2["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_res2 is not None and run_res2["state"] == "complete", run_res2
    cand_ref2 = run_res2["candidates"][0]["candidate_ref"]
    cand_draft2 = create_trial(case, {"base": {"candidate_ref": cand_ref2}}, key="r8-a2-cand-draft-02")

    batch_clock[0] = datetime(2026, 9, 11, 9, 30, 0)
    review_resp2 = post(
        batches_client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row_key,
                "material_ref": mat_ref,
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": b1_op_ref,
                "arrivals": [{"arrival_date": "2026-09-11", "quantity": 2}],
            }],
        },
        key="r8-a2-review-mat-0002",
        ref=b1_ref,
    )
    assert review_resp2.status_code == 200, review_resp2.get_json()
    assert case.conn.execute("SELECT ready_status FROM Batches WHERE batch_id='B1'").fetchone()[0] == "yes"

    cand_reread2 = read_draft(case.conn, cand_draft2["draft_ref"])
    assert cand_reread2["impacts"][0]["after"]["completion_state"] == "complete", cand_reread2["impacts"]
    assert cand_reread2["validation"]["constraints_status"] == "valid", cand_reread2["validation"]
    c_path = f"/api/workbench/v1/trial/drafts/{cand_reread2['draft_ref']}"
    c_prev = t_client.post(c_path + "/save-and-adopt-preview", json={"expected_revision": cand_reread2["revision"]})
    assert c_prev.status_code == 200, c_prev.get_json()
    c_prev_data = c_prev.get_json()["data"]
    assert c_prev_data["validation"]["can_adopt"] is True, c_prev_data
    c_commit = t_client.post(
        c_path + "/save-and-adopt",
        json={
            "write_token": c_prev_data["write_context"]["write_token"],
            "request_key": "r8-a2-save-and-adopt-cand-01",
            "input": {"name": "R8-A2候选根一步采用", "reason": "候选根复核到料保持完整", "declared_operator": "计划员"},
        },
    )
    assert c_commit.status_code == 200, c_commit.get_json()
    c_scenario_ref = c_commit.get_json()["data"]["scenario_ref"]
    c_reopened = read_scenario(case.conn, c_scenario_ref)
    assert c_reopened["impacts"][0]["after"]["completion_state"] == "complete", c_reopened["impacts"]
    c_persisted = case.conn.execute(
        "SELECT details_json FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario' AND target_ref=?",
        (c_scenario_ref,),
    ).fetchone()
    assert c_persisted is not None
    assert json.loads(c_persisted["details_json"])["after"]["completion_state"] == "complete"

    # 2. 未复核在制续占批次 vs 未复核普通计划批次（ready_check=True）。
    op_type_id = case.conn.execute("SELECT op_type_id FROM BatchOperations WHERE id=?", (case.op_id,)).fetchone()[0]
    for mid, mname, oid, oname in (
        ("M_WIP", "在制机", "O_WIP", "在制人"),
        ("M_PLAIN", "普通机", "O_PLAIN", "普通人"),
    ):
        case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')", (mid, mname))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)", (mid, op_type_id))
        case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')", (oid, oname))
        case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (oid, mid))
    case.batch("B_WIP", quantity=2)
    op_wip = case.operation("B_WIP", seq=1, machine_id="M_WIP", operator_id="O_WIP", setup_hours=0, unit_hours=2)
    case.batch("B_PLAIN", quantity=1)
    case.operation("B_PLAIN", seq=1, machine_id="M_PLAIN", operator_id="O_PLAIN", setup_hours=0, unit_hours=1)
    case.conn.commit()

    acc3 = case.accept(
        key="r8-a2-wip-setup-run-01",
        settings=case.settings("B_WIP", "B_PLAIN", start_date="2026-09-14", end_date="2026-09-16",
                               ready_check=True, hold_window=None),
    )
    run_res3 = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 14, 8, 0, 0)).execute(
        acc3["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_res3 is not None and run_res3["state"] == "complete", run_res3
    cand_ref3 = run_res3["candidates"][0]["candidate_ref"]
    prev3 = adopter.preview(cand_ref3)
    v4_plan = adopter.adopt(cand_ref3, prev3["write_context"]["write_token"], "r8-a2-adopt-v4-01", INTENT)[
        "data"
    ]["official_plan"]

    # 为 B_WIP 登记部分开工 + 有效预计完工（确立在制续占角色），再建草稿。
    case.writer.clock = lambda: datetime(2026, 9, 14, 10, 5, 0)
    assert case.command(
        "create",
        case.task(v4_plan["version"], op_wip),
        case.values(
            1,
            actual_start="2026-09-14T08:00:00",
            actual_end="2026-09-14T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M_WIP"),
            actual_operator_ref=case.ref("operator", "O_WIP"),
        ),
    )["result"] == "committed"
    op_wip_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_wip),)
    ).fetchone()[0]
    eta_res = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 14, 10, 5, 0)
    ).set_finish_estimate(
        op_wip_ref,
        {"estimated_finish_at": "2026-09-14T14:00:00", "declared_operator": "班长"},
        request_key="r8-a2-wip-eta-01",
    )
    assert eta_res["result"] == "committed", eta_res

    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.trial.facts import trial_source_state
    from core.services.workbench.trial.service import WorkbenchTrialService
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    wip_trial_svc = WorkbenchTrialService(
        case.conn,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: datetime(2026, 9, 14, 10, 10, 0),
        actor_provider=lambda: "trial-local-user",
    )
    wip_intent = {"base": {"plan_ref": v4_plan["plan_ref"]}}
    wip_prev = wip_trial_svc.preview_create(wip_intent)
    wip_draft = wip_trial_svc.create(
        wip_intent,
        wip_prev["write_context"]["write_token"],
        "r8-a2-wip-draft-01",
    )["data"]

    def _read_wip_draft(draft_ref: str):
        with candidate_read_snapshot(case.conn):
            header = wip_trial_svc.require_draft_header(draft_ref)
            return wip_trial_svc.get(draft_ref, header=header, source_state=trial_source_state(case.conn))

    # 先改未复核在制续占批次 B_WIP 的 ready_status='no'：校验 valid 且 B_WIP 当前侧交付保持 complete。
    wip_batch_ref = case.ref("batch", "B_WIP")
    wip_upd = post(
        batches_client,
        "update",
        {"fields": {"ready_status": "no"}},
        key="r8-a2-wip-ready-no-01",
        ref=wip_batch_ref,
    )
    assert wip_upd.status_code == 200, wip_upd.get_json()
    wip_reread = _read_wip_draft(wip_draft["draft_ref"])
    assert wip_reread["validation"]["constraints_status"] == "valid", wip_reread["validation"]
    impacts_by_id = {row["batch_id"]: row for row in wip_reread["impacts"]}
    assert impacts_by_id["B_WIP"]["after"]["completion_state"] == "complete", impacts_by_id["B_WIP"]
    assert impacts_by_id["B_PLAIN"]["after"]["completion_state"] == "complete", impacts_by_id["B_PLAIN"]

    # 再改未复核普通计划批次 B_PLAIN 的 ready_status='no'：报 batch_not_ready 且 B_PLAIN 当前侧交付为 unknown。
    plain_batch_ref = case.ref("batch", "B_PLAIN")
    plain_upd = post(
        batches_client,
        "update",
        {"fields": {"ready_status": "no"}},
        key="r8-a2-plain-ready-no-01",
        ref=plain_batch_ref,
    )
    assert plain_upd.status_code == 200, plain_upd.get_json()
    plain_reread = _read_wip_draft(wip_draft["draft_ref"])
    assert plain_reread["validation"]["constraints_status"] == "blocked", plain_reread["validation"]
    assert "batch_not_ready" in {item["code"] for item in plain_reread["validation"]["issues"]}, plain_reread["validation"]
    impacts_after = {row["batch_id"]: row for row in plain_reread["impacts"]}
    assert impacts_after["B_PLAIN"]["after"]["completion_state"] == "unknown", impacts_after["B_PLAIN"]
    assert impacts_after["B_WIP"]["after"]["completion_state"] == "complete", impacts_after["B_WIP"]
