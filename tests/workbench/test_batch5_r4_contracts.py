"""Batch 5 R4 集成回归：A7 决策尾段钻取、A8 跨版冻结命名与零读图导出、A12 暂停禁钉后端投影、A13 候选采用慢路 WIP 明细。"""

from __future__ import annotations

import csv
import io
import json
from contextlib import nullcontext
from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.plan.queries import PlanReadContext
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_database
from tests.workbench.batch_support import (
    detail as batch_detail,
)
from tests.workbench.batch_support import (
    list_data as batch_list,
)
from tests.workbench.batch_support import (
    post as batch_post,
)
from tests.workbench.batch_support import (
    ref_for as batch_ref_for,
)
from tests.workbench.point_downstream_support import ACTUAL, app_for, read_body
from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
from tests.workbench.run_candidate_support import BASE as RUN_BASE
from tests.workbench.run_candidate_support import api as run_api
from tests.workbench.run_decision_support import snapshot_source
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.trial_support import batch_command
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.write_context import admit_write_context, issue_write_context

_batch_fixture = batch_database


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


def _set_shift(conn, start: str, end: str) -> None:
    conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": start, "end": end, "day_offset": 0}]),),
    )
    conn.commit()


def _run_public(case, settings, *, now: datetime, run_key: str):
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=now.date().isoformat(), evaluated_at=now)
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], run_key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None and result["state"] in ("complete", "partial") and result["candidates"], result
    return accepted["run_ref"], result["candidates"]


def _adopter(conn, *, clock):
    return WorkbenchRunCandidateAdoptionService(
        conn, integration_enabled=True, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=clock,
    )


def _adopt_public(case, cand_ref: str, *, now: datetime, adopt_key: str):
    adopter = _adopter(case.conn, clock=lambda: now)
    prev = adopter.preview(cand_ref)
    assert prev["validation"]["can_adopt"] is True, prev
    res = adopter.adopt(cand_ref, prev["write_context"]["write_token"], adopt_key, CAND_INTENT)
    assert res["result"] == "committed", res
    return res["data"]["official_plan"]


def test_a7_decision_continuation_tail_drills_to_tail_segment_preserving_keys(trial_case):
    """A7（决策侧）：同机 08:00 历史 + 13:00 续占尾段在候选侧/候选参考侧/正式参考侧换型与资源时段钻取均定位到尾段序号 1，
    同时保持 changeover_event_ref 与 (row_ref, None) 负荷键原契约不变。"""
    case = trial_case
    _set_shift(case.conn, "07:00", "18:00")
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2');
        INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES ('O1', 'T1'), ('O1', 'T2');
    """)
    batch_command(case, "B1", quantity=4)
    case.batch("B_RUSH", quantity=2, priority="critical", due_date="2026-09-10")
    op_rush = case.operation("B_RUSH", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_us=3_600_000_000)
    case.batch("B_EXTRA", quantity=2, due_date="2026-09-12")
    case.operation("B_EXTRA", op_type_id="T1", op_type_name="Turning", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()

    now = [datetime(2026, 9, 10, 7, 0)]
    clock = lambda: now[0]  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")
    _, v1_cands = _run_public(case, case.settings("B1", "B_RUSH", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a7-v1-run-0001")
    v1 = _adopt_public(case, v1_cands[0]["candidate_ref"], now=now[0], adopt_key="b5r4-a7-v1-adopt-01")

    now[0] = datetime(2026, 9, 10, 10, 5)
    assert case.command("create", case.task(v1["version"], case.op_id), case.values(
        2, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T10:00:00", effective_processing_hours=2.0
    ))["result"] == "committed"
    now[0] = datetime(2026, 9, 10, 12, 5)
    assert case.command("create", case.task(v1["version"], op_rush), case.values(
        2, actual_start="2026-09-10T10:00:00", actual_end="2026-09-10T12:00:00", effective_processing_hours=2.0
    ))["result"] == "committed"
    now[0] = datetime(2026, 9, 10, 13, 5)
    assert case.command("create", case.task(v1["version"], case.op_id), {
        "actual_start": "2026-09-10T13:00:00",
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    now[0] = datetime(2026, 9, 10, 13, 10)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        _op_ref(case.conn, case.op_id),
        {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"},
        request_key="b5r4-a7-eta-1500-01",
    )["result"] == "committed"

    _, v2_cands = _run_public(case, case.settings("B1", "B_RUSH", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a7-v2-run-0001")
    _adopt_public(case, v2_cands[0]["candidate_ref"], now=now[0], adopt_key="b5r4-a7-v2-adopt-01")
    run_ref, v3_cands = _run_public(case, case.settings("B_EXTRA", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a7-v3-run-0001")
    cand_a, cand_other = v3_cands[0]["candidate_ref"], v3_cands[-1]["candidate_ref"]
    m1_ref, b1_op_ref = case.ref("machine", "M1"), _op_ref(case.conn, case.op_id)

    # 校验 (row_ref, None) 负荷键保持原契约。
    with snapshot_source(case.conn, run_ref, admitted_query=admit_decision_query(selected_candidate_ref=cand_a)) as source:
        _, intervals, _ = source.occupancy(cand_a)
        b1_row_ref = next(t["row_ref"] for t in source.analysis_tasks(cand_a) if t["operation_ref"] == b1_op_ref)
        assert (b1_row_ref, None) in intervals

    client = run_api(case)
    modes = (
        ("candidates", {"selected_candidate_ref": cand_a, "reference_candidate_ref": cand_other, "comparison_mode": "candidates"}),
        ("admission_official", {"selected_candidate_ref": cand_a, "comparison_mode": "admission_official"}),
    )
    for label, params in modes:
        ev_resp = client.get(f"{RUN_BASE}/runs/{run_ref}/decision/changeovers", query_string={**params, "event_side": "all"})
        assert ev_resp.status_code == 200, (label, ev_resp.get_json())
        events = [ev for ev in ev_resp.get_json()["data"]["items"] if ev["next"]["operation_ref"] == b1_op_ref]
        assert {ev["event_side"] for ev in events} == {"selected", "reference"}, (label, events)
        for ev in events:
            assert ev["next_start"] == "2026-09-10T13:00:00"
            assert ev["drill"]["next"]["selected_segment_index"] == 1
            assert ev["event_ref"].endswith(":")

        days_resp = client.get(
            f"{RUN_BASE}/runs/{run_ref}/decision/resource-days",
            query_string={**params, "resource_kind": "machine", "resource_ref": m1_ref,
                          "range_start": "2026-09-10T07:00:00", "range_end": "2026-09-10T18:00:00"},
        )
        assert days_resp.status_code == 200, (label, days_resp.get_json())
        day = days_resp.get_json()["data"]["items"][0]
        for side in ("before", "after"):
            by_start = {t["start"]: t["drill"]["selected_segment_index"] for t in day[side]["tasks"] if t["operation_ref"] == b1_op_ref}
            assert (by_start["2026-09-10T08:00:00"], by_start["2026-09-10T13:00:00"]) == (0, 1), (label, side, by_start)


def test_a8_actual_gantt_v2_frozen_labels_across_five_filters_and_zero_graph_decode_on_csv(trial_case, monkeypatch):
    """A8：V1 计划 B1(M1/O1) 与 B2(M2/O2)，改名后 B1 改用 M2/O2 报工采用 V2 再改活表名；
    页面与 CSV 逐行核验四列（M1/O1 显示当前现名、M2/O2 显示 V2 冻结名、未报工行实际列为空），
    窄 CSV 命中 Schedule 时零读冻结图、零额外现场查询，仅原计划 p 缺号时合并补查一次。"""
    case = trial_case
    batch_command(case, "B1", quantity=4)
    case.batch("B2", quantity=2, ready_date="2026-09-11", due_date="2026-09-12")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    now = [datetime(2026, 9, 10, 7, 0)]
    clock = lambda: now[0]  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")

    _, v1_cands = _run_public(case, case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a8-v1-run-0001")
    v1 = _adopt_public(case, v1_cands[0]["candidate_ref"], now=now[0], adopt_key="b5r4-a8-v1-adopt-01")

    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")
    case.conn.executescript("""
        UPDATE Machines SET name='V2时M1' WHERE machine_id='M1';
        UPDATE Operators SET name='V2时O1' WHERE operator_id='O1';
        UPDATE Machines SET name='V2冻结M2' WHERE machine_id='M2';
        UPDATE Operators SET name='V2冻结O2' WHERE operator_id='O2';
    """)
    now[0] = datetime(2026, 9, 10, 9, 5)
    assert case.command("create", case.task(v1["version"], case.op_id), case.values(
        1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T09:00:00",
        effective_processing_hours=1.0, actual_machine_ref=m2_ref, actual_operator_ref=o2_ref,
    ))["result"] == "committed"
    now[0] = datetime(2026, 9, 10, 9, 10)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        _op_ref(case.conn, case.op_id),
        {"estimated_finish_at": "2026-09-10T12:00:00", "declared_operator": "班长"},
        request_key="b5r4-a8-eta-1200-01",
    )["result"] == "committed"

    _, v2_cands = _run_public(case, case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a8-v2-run-0001")
    v2 = _adopt_public(case, v2_cands[0]["candidate_ref"], now=now[0], adopt_key="b5r4-a8-v2-adopt-01")
    case.conn.executescript("""
        UPDATE Machines SET name='现名M1' WHERE machine_id='M1';
        UPDATE Operators SET name='现名O1' WHERE operator_id='O1';
        UPDATE Machines SET name='活表改名M2' WHERE machine_id='M2';
        UPDATE Operators SET name='活表改名O2' WHERE operator_id='O2';
    """)

    client = app_for(case).test_client()
    v1_res = {(r["kind"], r["ref"]): r["label"] for r in read_body(client, ACTUAL, plan_ref=v1["plan_ref"])["data"]["resources"]}
    assert (v1_res[("machine", m1_ref)], v1_res[("operator", o1_ref)]) == ("Lathe 1", "Operator 1")

    def page_four_cols(page_data):
        names = {r["ref"]: r["label"] for r in page_data["resources"]}
        out = {}
        for item in page_data["items"]:
            task, reports = item["task"], item["execution"]["reports"]
            rep = reports[0] if reports else None
            out[task["batch_id"]] = (
                names[task["machine_ref"]],
                names[task["operator_ref"]],
                names[rep["actual_machine_ref"]] if rep else "",
                names[rep["actual_operator_ref"]] if rep else "",
            )
        return out

    b1_cols = ("现名M1", "现名O1", "V2冻结M2", "V2冻结O2")
    b2_cols = ("V2冻结M2", "V2冻结O2", "", "")
    filters = (
        ("full", {}, {"B1": b1_cols, "B2": b2_cols}, False, [{m2_ref, o2_ref}, {m1_ref, o1_ref}]),
        ("b1", {"batch_ids": ["B1"]}, {"B1": b1_cols}, False, [{m2_ref, o2_ref}, {m1_ref, o1_ref}]),
        ("b2", {"batch_ids": ["B2"]}, {"B2": b2_cols}, True, []),
        ("m1", {"resource_type": "machine", "resource_ref": m1_ref}, {"B1": b1_cols}, False, [{m2_ref, o2_ref}, {m1_ref, o1_ref}]),
        ("narrow", {"plan_finish_date_from": "2026-09-11", "plan_finish_date_to": "2026-09-11"}, {"B2": b2_cols}, True, []),
    )
    orig_repo_resources = WorkbenchExecutionRepository.resources
    for tag, q, expected_rows, forbid_graph, expected_live_calls in filters:
        page = read_body(client, ACTUAL, plan_ref=v2["plan_ref"], **q)
        assert page_four_cols(page["data"]) == expected_rows, (tag, page["data"])
        payload = {"plan_ref": v2["plan_ref"], "snapshot_ref": page["meta"]["snapshot_ref"], "format": "csv", **q}
        live_calls = []
        with monkeypatch.context() as patch:
            if forbid_graph:
                patch.setattr(PlanReadContext, "history_documents", lambda *_: pytest.fail(f"{tag} CSV must not read graph"))

            def spy_resources(self, refs):
                live_calls.append(set(refs))
                return orig_repo_resources(self, refs)

            patch.setattr(WorkbenchExecutionRepository, "resources", spy_resources)
            resp = client.post(ACTUAL + "/export", json=payload)
        assert resp.status_code == 200, (tag, resp.get_data(as_text=True))
        assert live_calls == expected_live_calls, (tag, live_calls)
        csv_rows = list(csv.DictReader(io.StringIO(resp.data.decode("utf-8-sig"))))
        actual_csv = {
            r["批次"]: (r["计划设备"], r["计划人员"], r["实际设备"], r["实际人员"])
            for r in csv_rows
        }
        assert actual_csv == expected_rows, (tag, csv_rows)


def test_a12_batch_list_and_detail_pin_action_follows_open_pause_and_withdrawn_unpin(batch_client):
    """A12（后端）：正式批登记开放暂停后列表与详情均返回不可钉死及暂停原因；取消暂停或复工后恢复可钉；已撤出已钉批仍可解钉。"""
    client, conn = batch_client, batch_client.batch_conn
    b1_ref = batch_ref_for(client, key="B1")
    op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' ORDER BY seq LIMIT 1").fetchone()[0]
    op_ref = _op_ref(conn, op_id)
    task_ref = conn.execute("SELECT task_ref FROM Schedule WHERE version=7 AND op_id=?", (op_id,)).fetchone()[0]

    def pin_action_pair():
        listed = next(row for row in batch_list(client)["data"]["entities"] if row["ref"] == b1_ref)["pin_action"]
        detailed = batch_detail(client, b1_ref)["data"]["pin_action"]
        assert listed == detailed
        return detailed

    allowed = {"allowed": True, "reason_code": None, "reason": ""}
    assert pin_action_pair() == allowed

    now = [datetime(2026, 9, 10, 9, 5)]
    clock = lambda: now[0]  # noqa: E731
    reporter = WorkbenchProductionReportService(conn, clock=clock, actor_provider=lambda: "local-os-user")
    noop = type("_Noop", (), {"confirm": lambda *_: None, "confirm_live": lambda *_: None})()
    m1_ref = batch_ref_for(client, "machine", "M1")
    o1_ref = batch_ref_for(client, "operator", "O1")
    assert reporter.execute(
        "create", task_ref,
        {"actual_start": "2026-09-10T08:00:00", "actual_end": "2026-09-10T09:00:00", "completed_quantity": 1,
         "effective_processing_hours": 1.0, "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref},
        request_key="b5r4-a12-start-0001", admit_context=lambda *_: noop,
    )["result"] == "committed"

    now[0] = datetime(2026, 9, 10, 10, 0)
    progress = WorkbenchExecutionProgressService(conn, clock=clock)
    pause_res = progress.register_pause(op_ref, {"reason": "待换刀", "declared_operator": "班长"}, request_key="b5r4-a12-pause-0001")
    assert pause_res["result"] == "committed"
    blocked = pin_action_pair()
    assert blocked["allowed"] is False and blocked["reason_code"] == "operation_paused" and "暂停" in blocked["reason"]
    pin_svc = WorkbenchBatchPinService(conn)
    with pytest.raises(WorkbenchCommandRejected) as pin_exc:
        pin_svc.set_pin(b1_ref, {"pinned": True}, request_key="b5r4-a12-pin-blk-01")
    assert (pin_exc.value.code, pin_exc.value.status) == ("constraint_conflict", 409)
    assert any(c.get("code") == "operation_paused" for c in pin_exc.value.conflicts)

    now[0] = datetime(2026, 9, 10, 10, 15)
    assert progress.cancel_pause(
        op_ref, {"pause_ref": pause_res["data"]["pause_ref"]}, request_key="b5r4-a12-cancel-001"
    )["result"] == "committed"
    assert pin_action_pair() == allowed

    now[0] = datetime(2026, 9, 10, 10, 30)
    assert progress.register_pause(op_ref, {"reason": "短停", "declared_operator": "班长"}, request_key="b5r4-a12-pause-0002")["result"] == "committed"
    assert pin_action_pair()["reason_code"] == "operation_paused"
    now[0] = datetime(2026, 9, 10, 11, 5)
    assert reporter.execute(
        "create", task_ref,
        {"actual_start": "2026-09-10T11:00:00", "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref},
        request_key="b5r4-a12-resume-001", admit_context=lambda *_: noop,
    )["result"] == "committed"
    assert pin_action_pair() == allowed
    free_ref = batch_ref_for(client, key="FREE-001")
    assert batch_detail(client, free_ref)["data"]["pin_action"]["reason_code"] == "not_in_plan"


def test_a12_withdrawn_pinned_batch_still_allows_unpin(batch_client):
    """A12（后端）：已钉死的正式批撤出后，列表与详情仍返回允许解钉且可公开解钉。"""
    client, conn = batch_client, batch_client.batch_conn
    b1_ref = batch_ref_for(client, key="B1")
    pin_svc = WorkbenchBatchPinService(conn)
    allowed = {"allowed": True, "reason_code": None, "reason": ""}

    assert pin_svc.set_pin(b1_ref, {"pinned": True}, request_key="b5r4-a12-pin-b1-wd1")["result"] == "committed"
    b1_before = batch_detail(client, b1_ref)["data"]
    assert batch_post(
        client, "withdraw", {"declared_operator": "调度员", "reason": "撤出测试"},
        key="b5r4-a12-wd-b1-0001", ref=b1_ref, context=b1_before["write_context"],
    ).status_code == 200
    listed = next(row for row in batch_list(client)["data"]["entities"] if row["ref"] == b1_ref)
    detailed = batch_detail(client, b1_ref)["data"]
    assert detailed["plan_membership"]["state"] == "withdrawn" and detailed["pinned"] is True
    assert listed["pin_action"] == detailed["pin_action"] == allowed

    assert pin_svc.set_pin(b1_ref, {"pinned": False}, request_key="b5r4-a12-unpin-b1-1")["result"] == "committed"
    unpinned_listed = next(row for row in batch_list(client)["data"]["entities"] if row["ref"] == b1_ref)
    unpinned_detailed = batch_detail(client, b1_ref)["data"]
    assert unpinned_listed["pinned"] is False and unpinned_detailed["pinned"] is False
    assert unpinned_listed["pin_action"] == unpinned_detailed["pin_action"]
    assert unpinned_detailed["pin_action"]["allowed"] is False
    assert unpinned_detailed["pin_action"]["reason_code"] == "not_in_plan"


def test_a13_candidate_adoption_slow_path_preserves_top_codes_and_wip_details(trial_case):
    """A13（候选采用侧）：预览与持原真票确认保留规定顶码（wip_eta_expired / candidate_constraint_unproven）
    并附带具体 WIP 工序明细，每入口只读 1 次业务时钟。"""
    case = trial_case
    now = [datetime(2026, 9, 10, 7, 0)]
    clock = lambda: now[0]  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")

    _, v1_cands = _run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a13-ca-v1-run1")
    v1 = _adopt_public(case, v1_cands[0]["candidate_ref"], now=now[0], adopt_key="b5r4-a13-ca-v1-ad01")
    _, v2_cands = _run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-12"), now=now[0], run_key="b5r4-a13-ca-v2-run1")
    cand_ref = v2_cands[0]["candidate_ref"]
    valid_token = _adopter(case.conn, clock=clock).preview(cand_ref)["write_context"]["write_token"]
    assert valid_token is not None

    op_ref = _op_ref(case.conn, case.op_id)
    op_code = case.conn.execute("SELECT op_code FROM BatchOperations WHERE id=?", (case.op_id,)).fetchone()[0]
    now[0] = datetime(2026, 9, 10, 9, 5)
    assert case.command("create", case.task(v1["version"], case.op_id), {
        "actual_start": "2026-09-10T09:00:00",
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    now[0] = datetime(2026, 9, 10, 9, 10)
    progress = WorkbenchExecutionProgressService(case.conn, clock=clock)
    assert progress.set_finish_estimate(
        op_ref, {"estimated_finish_at": "2026-09-10T11:00:00", "declared_operator": "班长"},
        request_key="b5r4-a13-ca-eta-001",
    )["result"] == "committed"

    reads = []

    def counted_clock():
        reads.append(now[0])
        return now[0]

    adopter = _adopter(case.conn, clock=counted_clock)

    def assert_blocked(top_code: str, detail_code: str, key: str):
        reads.clear()
        prev = adopter.preview(cand_ref)
        assert len(reads) == 1 and prev["validation"]["can_adopt"] is False and prev["write_context"]["write_token"] is None
        assert prev["validation"]["issues"] == prev["write_context"]["blocked_reasons"]
        assert prev["validation"]["issues"][0]["code"] == top_code
        assert any(
            item["code"] == detail_code and item.get("batch_id") == "B1" and item.get("operation_code") == op_code
            for item in prev["validation"]["issues"]
        )
        reads.clear()
        with pytest.raises(WorkbenchCommandRejected) as exc:
            adopter.adopt(cand_ref, valid_token, key, CAND_INTENT)
        assert len(reads) == 1 and (exc.value.code, exc.value.status) == (top_code, 409)
        assert any(
            item["code"] == detail_code and item.get("batch_id") == "B1" and item.get("operation_code") == op_code
            for item in exc.value.conflicts
        )

    now[0] = datetime(2026, 9, 10, 12, 0)
    assert_blocked("wip_eta_expired", "wip_eta_expired", "b5r4-a13-ca-ad-eta1")

    now[0] = datetime(2026, 9, 10, 12, 5)
    assert progress.register_pause(op_ref, {"reason": "待核对数量", "declared_operator": "班长"}, request_key="b5r4-a13-ca-pau-001")["result"] == "committed"
    assert_blocked("candidate_constraint_unproven", "paused_remaining_quantity_unknown", "b5r4-a13-ca-ad-pau1")
    assert case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0] == 1
