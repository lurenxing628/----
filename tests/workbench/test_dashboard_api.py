"""Isolated route registration and real HTTP command/read snapshots."""

import csv
import json
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest

from core.shared.local_datetime import datetime_to_us
from tests._support.node_runtime_support import run_node
from tests.workbench.dashboard_external_handling_support import (
    external_handling_case as external_handling_fixture,  # noqa: F401
)
from tests.workbench.dashboard_external_support import external_case as external_fixture  # noqa: F401
from tests.workbench.dashboard_support import api, follow  # noqa: F401
from tests.workbench.dashboard_support import dashboard_case as dashboard_fixture  # noqa: F401
from tests.workbench.plan_catalog_support import insert_schedule_row, update_schedule_rows
from tests.workbench.point_downstream_support import ACTUAL, app_for, read, read_body
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401

ROOT = "/api/workbench/v1/dashboard"


def list_item(client):
    response = client.get(ROOT)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    return next(row for row in body["data"]["items"] if row["category"] == "delivery"), body["meta"]["snapshot_ref"]


def test_routes_list_detail_transition_history_and_stale_snapshot(dashboard_case):
    from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository

    client = api(dashboard_case)
    item, snapshot = list_item(client)
    url = ROOT + "/items/" + item["item_ref"]
    assert client.get(url).status_code == 400
    assert client.get(url, query_string={"snapshot_ref": snapshot}).status_code == 200
    body = {"request_key": "dashboard-http-command-01", "write_token": item["write_context"]["write_token"], "input": follow()}
    response = client.post(url + "/transition", json=body)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["result"] == "committed"
    assert set(response.get_json()["data"]) == {"item_ref", "handling", "history_ref"}
    assert client.post(url + "/transition", json=body).get_json()["replayed"]
    stale = client.get(url, query_string={"snapshot_ref": snapshot})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    _, fresh = list_item(client)
    history = client.get(url + "/history", query_string={"snapshot_ref": fresh}).get_json()
    assert history["data"]["history"]["page"]["total"] == 1
    assert history["data"]["history"]["items"][0]["receipt_ref"] == response.get_json()["receipt_ref"]
    row = WorkbenchDashboardRepository(dashboard_case.conn).history_rows(item["item_ref"], 1, 0)[0]
    saved = json.loads(row["source_json"])
    assert saved["item_ref"] == item["item_ref"] and saved["category"] == "delivery"



def test_transition_reason_is_optional_forward_and_required_backward(dashboard_case):
    """向前推进/同态实质更新/关闭说明选填且缺省由系统生成并供回执与历史共用；退回与重开必须填本次原因；无变动保持 unchanged。"""
    client = api(dashboard_case)

    def post(action, payload, key):
        item, _ = list_item(client)
        return client.post(ROOT + "/items/" + item["item_ref"] + "/" + action, json={
            "request_key": key, "write_token": item["write_context"]["write_token"], "input": payload})

    def read_history():
        item, snap = list_item(client)
        res = client.get(ROOT + "/items/" + item["item_ref"] + "/history", query_string={"snapshot_ref": snap})
        assert res.status_code == 200, res.get_json()
        return res.get_json()["data"]["history"]["items"]

    def rejected(response, field):
        assert response.status_code == 422, response.get_json()
        assert [entry["path"] for entry in response.get_json()["error"]["fields"]] == [field]

    # 1. 首次向前推进不填说明：由唯一生成处给缺省说明，回执与历史共用。
    forward = post("transition", follow(remark=None), "dashboard-reason-forward-01")
    assert forward.status_code == 200, forward.get_json()
    f1_remark = forward.get_json()["data"]["handling"]["remark"]
    assert f1_remark == "推进处置为跟进中"
    assert read_history()[0]["reason"] == f1_remark

    # 2. 推进到待验证填写本次原因；随后退回只交 target_status（省略 remark）必须被拒，不能借用上次原因。
    with_note = post("transition", follow(target_status="awaiting_verification", remark="采购确认交货，可送检"),
                     "dashboard-reason-forward-02")
    assert with_note.status_code == 200, with_note.get_json()
    assert with_note.get_json()["data"]["handling"]["remark"] == "采购确认交货，可送检"
    assert read_history()[0]["reason"] == "采购确认交货，可送检"
    rejected(post("transition", {"target_status": "following"}, "dashboard-reason-back-omit"), "remark")
    rejected(post("transition", follow(remark=None), "dashboard-reason-back-01"), "remark")
    rejected(post("transition", follow(target_status="new", remark="   "), "dashboard-reason-back-02"), "remark")

    # 3. 退回填写本次原因通过，回执与历史记录本次原因。
    back = post("transition", follow(remark="Supplier asked to recheck"), "dashboard-reason-back-03")
    assert back.status_code == 200 and back.get_json()["data"]["handling"]["status"] == "following"
    assert back.get_json()["data"]["handling"]["remark"] == "Supplier asked to recheck"
    assert read_history()[0]["reason"] == "Supplier asked to recheck"

    # 4. 同状态无实际变动且未填新说明：保持 unchanged，保留原备注，不凭空造历史。
    count_before = len(read_history())
    same_noop = post("transition", follow(remark=None), "dashboard-reason-same-noop")
    assert same_noop.status_code == 200, same_noop.get_json()
    assert same_noop.get_json()["result"] == "unchanged"
    assert same_noop.get_json()["data"]["history_ref"] is None
    assert same_noop.get_json()["data"]["handling"]["remark"] == "Supplier asked to recheck"
    assert len(read_history()) == count_before

    # 5. 同状态实质更新（只改责任人、省略说明）：生成缺省说明，不串用上次原因。
    same_update = post("transition", {"target_status": "following", "owner": "李四"}, "dashboard-reason-same-update")
    assert same_update.status_code == 200, same_update.get_json()
    assert same_update.get_json()["result"] == "committed"
    assert same_update.get_json()["data"]["handling"]["remark"] == "更新处置内容"
    assert read_history()[0]["reason"] == "更新处置内容"

    # 6. 同状态只补充新说明：记录本次新说明。
    note_only = post("transition", {"target_status": "following", "remark": "补充催料跟进"}, "dashboard-reason-note-only")
    assert note_only.status_code == 200, note_only.get_json()
    assert note_only.get_json()["result"] == "committed"
    assert note_only.get_json()["data"]["handling"]["remark"] == "补充催料跟进"
    assert read_history()[0]["reason"] == "补充催料跟进"

    # 7. 关闭仍须三项凭据；不填说明时给缺省关闭说明，不串用上次备注。
    rejected(post("transition", follow(target_status="closed", completed_at="2026-09-10T08:00:00",
                                       completion_evidence="Replaced bearing and rechecked"),
                  "dashboard-reason-close-01"), "evidence_reference_text")
    closed = post("transition", follow(target_status="closed", remark=None, completed_at="2026-09-10T08:00:00",
                                       completion_evidence="Replaced bearing and rechecked",
                                       evidence_reference_text="WO-20260910-01"), "dashboard-reason-close-02")
    assert closed.status_code == 200, closed.get_json()
    assert closed.get_json()["data"]["handling"]["remark"] == "关闭处置"
    assert read_history()[0]["reason"] == "关闭处置"

    # 8. 重开原因必填；重开后再向前推进不填说明，不串用重开原因。
    rejected(post("reopen", {"reason": "  "}, "dashboard-reason-reopen-01"), "reason")
    reopened = post("reopen", {"reason": "复查发现异常"}, "dashboard-reason-reopen-02")
    assert reopened.status_code == 200, reopened.get_json()
    assert reopened.get_json()["data"]["handling"]["remark"] == "复查发现异常"
    assert read_history()[0]["reason"] == "复查发现异常"

    after_reopen = post("transition", {"target_status": "awaiting_verification"}, "dashboard-reason-after-reopen")
    assert after_reopen.status_code == 200, after_reopen.get_json()
    assert after_reopen.get_json()["data"]["handling"]["remark"] == "推进处置为待验证"
    assert read_history()[0]["reason"] == "推进处置为待验证"

    # 9. 前端 DashboardHandling（新动作从空原因起草）与 DashboardHistory（统一读 h.reason）契约验证。
    run_node([Path(__file__).with_name("dashboard_reason_contract.cjs")])


def test_first_screen_list_and_analysis_share_one_fact_read(dashboard_case, monkeypatch, record_property):
    from core.services.workbench.dashboard.facts import DashboardFacts

    case = dashboard_case
    update_schedule_rows(case.conn, 1, end_time="2026-09-09T10:09:59.940000")
    case.conn.commit()
    case.report()
    client = api(dashboard_case)
    original, calls = DashboardFacts.load, []

    def load(facts, **kwargs):
        calls.append(facts)
        return original(facts, **kwargs)

    monkeypatch.setattr(DashboardFacts, "load", load)
    restored = client.get(ROOT, query_string={"page": 2, "size": 1})
    assert restored.status_code == 200, restored.get_json()
    direct = restored.get_json()
    assert len(calls) == 1 and direct["data"]["page"]["number"] == 2
    assert len(direct["data"]["items"]) == 1
    record_property("direct_page", 2)
    record_property("fact_query_calls", len(calls))
    record_property("data_fields", sorted(direct["data"]))
    repeated = client.get(ROOT, query_string={"page": 2, "size": 1, "snapshot_ref": direct["meta"]["snapshot_ref"]}).get_json()
    assert repeated["data"] == direct["data"] and repeated["meta"].keys() == direct["meta"].keys()
    assert repeated["meta"]["request_ref"] != direct["meta"]["request_ref"]
    assert all(repeated["meta"][key] == value for key, value in direct["meta"].items() if key != "request_ref")
    calls.clear()
    response = client.get(ROOT)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert len(calls) == 0
    assert body["data"]["analysis_error"] is None
    assert body["data"]["analysis"]["plan"] == body["data"]["plan"]
    assert body["data"]["analysis"]["as_of"] == body["meta"]["as_of"]
    execution_client = app_for(case).test_client()
    plan_ref = body["data"]["plan"]["plan_ref"]
    boundary = read_body(execution_client, ACTUAL, plan_ref=plan_ref)
    deviation = boundary["data"]["items"][0]["deviation"]
    review = read(execution_client, "/api/workbench/v1/analytics", plan_ref=plan_ref)
    assert deviation["as_of"] == boundary["meta"]["as_of"]
    assert (deviation["finish_deviation_minutes"], deviation["finish_late"]) == (10, False)
    assert (review["data"]["rows"][0]["finish_deviation_minutes"], review["data"]["rows"][0]["finish_late"]) == (10, False)
    assert boundary["data"]["execution_summary"] == {"complete": 1, "reported": 0, "pending": 0,
        "average_finish_deviation_minutes": 10, "known_finish_count": 1, "scope": "full_response_cohort"}
    exported = execution_client.post(ACTUAL + "/export", json={"plan_ref": plan_ref, "format": "csv",
        "snapshot_ref": boundary["meta"]["snapshot_ref"], "late_filter": "finishLate"})
    assert exported.status_code == 200
    assert list(csv.DictReader(StringIO(exported.data.decode("utf-8-sig")))) == []
    update_schedule_rows(case.conn, 1, end_time="2026-09-09T10:09:59")
    case.conn.commit()
    item = next(row for row in body["data"]["items"] if row["category"] == "delivery")
    stale = client.get(ROOT + "/items/" + item["item_ref"], query_string={"snapshot_ref": body["meta"]["snapshot_ref"]})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    late = read_body(execution_client, ACTUAL, plan_ref=plan_ref)
    review = read(execution_client, "/api/workbench/v1/analytics", plan_ref=plan_ref)
    assert (late["data"]["items"][0]["deviation"]["finish_deviation_minutes"],
            late["data"]["items"][0]["deviation"]["finish_late"]) == (10.02, True)
    assert (review["data"]["rows"][0]["finish_deviation_minutes"], review["data"]["rows"][0]["finish_late"]) == (10.02, True)


def test_first_screen_projects_delivery_and_pressure_only_after_its_read_snapshot(dashboard_case, monkeypatch):
    """值班台首屏：读快照里只读事实；逐批交付投影与资源压力（日历工厂）投影都在快照结束后才跑，期间没有任何 SQLite 事务。"""
    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.dashboard import calendar_capture
    from core.services.workbench.plan.delivery import PlanDeliveryAdmission

    projected = []

    def recorded(name, original):
        def call(*args, **kwargs):
            projected.append((name, has_active_transaction_on_current_thread()))
            return original(*args, **kwargs)

        return call

    monkeypatch.setattr(calendar_capture, "calendar_from_sources", recorded("calendar", calendar_capture.calendar_from_sources))
    monkeypatch.setattr(PlanDeliveryAdmission, "project", recorded("delivery", PlanDeliveryAdmission.project))
    response = api(dashboard_case).get(ROOT)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["analysis_error"] is None and any(item["category"] == "delivery" for item in data["items"])
    assert {name for name, _active in projected} == {"calendar", "delivery"}
    assert not any(active for _name, active in projected), projected


def test_analysis_failure_does_not_hide_the_readable_list(dashboard_case, monkeypatch):
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.dashboard import chassis as chassis_module

    def unavailable(*args, **kwargs):
        raise WorkbenchCommandRejected("query_too_large", "分析超过读取上限。", 413)

    monkeypatch.setattr(chassis_module, "project_dashboard_analysis_from_chassis", unavailable)
    response = api(dashboard_case).get(ROOT)
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["items"] and data["analysis"] is None
    assert data["analysis_error"] == "分析超过读取上限。"


def test_merged_response_budget_keeps_the_complete_readable_list(dashboard_case):
    from core.models.workbench_dashboard import MAX_BYTES

    case = dashboard_case
    case.conn.execute("UPDATE MachineDowntimes SET reason_detail=?, created_at=?", ("x" * (3 * 1024 * 1024), "2026-09-09 00:30:00"))
    case.conn.commit()
    client = api(case)

    standalone = client.get(ROOT + "/analysis", query_string={"section": "downtime"})
    assert standalone.status_code == 200 and len(standalone.data) <= MAX_BYTES
    standalone_data = standalone.get_json()["data"]
    assert standalone_data["overlaps"]
    assert standalone_data["downtimes"][0]["recorded_at"] == "2026-09-09T08:30:00"
    assert standalone_data["overlaps"][0]["source"]["downtimes"][0]["recorded_at"] == "2026-09-09T08:30:00"
    response = client.get(ROOT)
    assert response.status_code == 200 and len(response.data) <= MAX_BYTES
    body = response.get_json()
    assert body["data"]["analysis"]["pagination"]["section"] == "overview"
    assert body["data"]["analysis_error"] is None
    assert body["data"]["page"]["total"] == len(body["data"]["items"]) == 4
    downtime = next(row for row in body["data"]["items"] if row["category"] == "downtime")
    assert len(downtime["source"]["downtimes"][0]["reason"]) == 3 * 1024 * 1024
    detail = client.get(ROOT + "/items/" + downtime["item_ref"], query_string={"snapshot_ref": body["meta"]["snapshot_ref"]})
    assert detail.status_code == 200 and len(detail.data) <= MAX_BYTES


def test_unavailable_plan_keeps_handling_readable_and_analysis_consistent(dashboard_case):
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = dashboard_case
    item = case.item()
    case.command(item, follow())
    client = api(case)
    healthy = client.get(ROOT).get_json()
    plan_ref = healthy["data"]["plan"]["plan_ref"]
    # 真实生产流程：新批次 DB2 排入新版正式计划 v2，DB1 退出当前正式计划，其已处理项按 not_currently_evaluated 保留。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part 2',2,'2026-09-12','yes')"
    )
    db2_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP-DB2-V2','DB2',1,'DT1','Turning','internal',3600000000,0)"
    ).lastrowid
    assert db2_op is not None
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": db2_op,
                "machine_id": "DM1",
                "operator_id": "DO1",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T10:00:00",
            }
        ],
        adopted_at="2026-09-08T18:00:00",
    )
    case.conn.commit()

    response = client.get(ROOT)
    assert response.status_code == 200
    after_v2 = response.get_json()
    data = after_v2["data"]
    assert data["plan"]["plan_ref"] != plan_ref
    assert data["analysis"]["plan"] == data["plan"]
    assert data["analysis"]["state"] == "available" and data["analysis_error"] is None
    retained = next(row for row in data["items"] if row["item_ref"] == item["item_ref"])
    assert retained["source_state"] == "not_currently_evaluated"
    assert retained["handling"]["status"] == "following"
    detail = client.get(ROOT + "/items/" + item["item_ref"], query_string={"snapshot_ref": after_v2["meta"]["snapshot_ref"]})
    assert detail.status_code == 200
    stale = client.get(ROOT + "/analysis", query_string={"plan_ref": plan_ref})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    run_node(
        [Path(__file__).with_name("dashboard_list_probe.cjs")],
        input=json.dumps({"healthy": healthy, "unavailable": after_v2}),
    )


def test_standalone_analysis_over_budget_preserves_complete_list(dashboard_case):
    from core.models.workbench_dashboard import MAX_BYTES

    case = dashboard_case
    reason = "x" * (MAX_BYTES * 9 // 16)
    case.conn.execute("UPDATE MachineDowntimes SET reason_detail=?", (reason,))
    case.conn.commit()
    client = api(case)
    analysis = client.get(ROOT + "/analysis", query_string={"section": "downtime"})
    assert analysis.status_code == 413
    assert analysis.get_json()["error"]["code"] == "query_too_large"
    merged = client.get(ROOT)
    assert merged.status_code == 200
    body = merged.get_json()
    assert len(merged.data) <= MAX_BYTES
    assert body["data"]["analysis"]["pagination"]["section"] == "overview"
    assert body["data"]["analysis_error"] is None
    assert body["data"]["page"]["total"] == len(body["data"]["items"]) == 4
    downtime = next(row for row in body["data"]["items"] if row["category"] == "downtime")
    assert downtime["source"]["downtimes"][0]["reason"] == reason


def test_candidate_comparison_uses_dashboard_envelope_budget(candidate_case):
    from core.models.workbench_dashboard import MAX_BYTES
    from tests.workbench.run_candidate_support import compute

    case = candidate_case
    case.conn.execute("UPDATE Batches SET part_name=?", ("x" * (MAX_BYTES * 9 // 16),))
    case.conn.commit()
    _, candidates = compute(case)
    response = api(case).get(ROOT + "/candidates/" + candidates[0] + "/comparison", query_string={
        "range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"})
    assert response.status_code == 413, response.get_json()
    assert response.get_json()["error"]["code"] == "query_too_large"


def test_candidate_comparison_rejects_invalid_snapshot_before_read_admission(dashboard_case, monkeypatch):
    from contextlib import contextmanager

    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    admitted = []

    @contextmanager
    def slot():
        admitted.append(True)
        yield

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", slot)
    response = api(dashboard_case).get(ROOT + "/candidates/" + "a" * 48 + "/comparison", query_string={
        "range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00", "snapshot_ref": "invalid"})
    assert response.status_code == 409 and response.get_json()["error"]["code"] == "snapshot_stale"
    assert admitted == []


def test_trial_detail_tokens_sent_to_candidate_comparison_are_stale_not_storage_failures(trial_case):
    """B2：真实试调草稿与已保存方案的详情读票各带自己的种类，送到真实候选的比较接口一律 409 snapshot_stale，不再 500。"""
    from flask import Blueprint

    from tests.workbench.trial_support import api as trial_api
    from tests.workbench.trial_support import candidate, create, service
    from web.routes.workbench.dashboard import register_dashboard_routes
    from web.routes.workbench.read_context import resolve_read_snapshot

    case = trial_case
    base = candidate(case)
    draft = create(case, base)
    saved = service(case.conn).save(
        draft["draft_ref"], {"name": "Cross-domain scenario"}, draft["write_context"]["write_token"], "trial-save-cross-domain-01"
    )["data"]
    client = trial_api(case)
    bp = Blueprint("dashboard_cross_domain_tests", __name__)
    register_dashboard_routes(bp)
    case.app.register_blueprint(bp)
    comparison = ROOT + "/candidates/" + base["base"]["candidate_ref"] + "/comparison"
    assert client.get(comparison).status_code == 200
    for path, kind in (
        ("/api/workbench/v1/trial/drafts/" + draft["draft_ref"], "trial_draft"),
        ("/api/workbench/v1/trial/scenarios/" + saved["scenario_ref"], "trial_scenario"),
    ):
        detail = client.get(path)
        assert detail.status_code == 200, detail.get_json()
        token = detail.get_json()["meta"]["snapshot_ref"]
        assert json.loads(resolve_read_snapshot(token).scope)["kind"] == kind
        crossed = client.get(comparison, query_string={"snapshot_ref": token})
        assert crossed.status_code == 409, crossed.get_json()
        assert crossed.get_json()["error"]["code"] == "snapshot_stale"


def test_read_budget_replaces_only_queued_requests_from_the_same_nonempty_lane():
    import threading
    import time

    from core.models.workbench_command import WorkbenchCommandRejected
    from web.routes.workbench.read_budget import ReadBudget

    budget, acquired = ReadBudget(1), []
    errors = {}

    def read(name, lane):
        try:
            with budget.slot(lane=lane):
                acquired.append(name)
        except BaseException as exc:
            errors[name] = exc

    def start_worker(name, lane):
        t = threading.Thread(target=read, args=(name, lane), daemon=True)
        t.start()
        return t

    def queued(lanes):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with budget._lock:
                if [waiter.lane for waiter in budget._waiting] == lanes:
                    return
            time.sleep(0.005)
        with budget._lock:
            assert [waiter.lane for waiter in budget._waiting] == lanes

    with budget.slot(lane="page-a"):
        old = start_worker("old", "page-a")
        queued(["page-a"])
        other = start_worker("other", "page-b")
        queued(["page-a", "page-b"])
        untagged = start_worker("untagged", None)
        queued(["page-a", "page-b", None])
        empty = start_worker("empty", "")
        queued(["page-a", "page-b", None, ""])
        latest = start_worker("latest", "page-a")
        queued(["page-b", None, "", "page-a"])
        old.join(timeout=5)
        assert not old.is_alive()
        rejected = errors.get("old")
        assert isinstance(rejected, WorkbenchCommandRejected)
        assert rejected.code == "request_superseded" and rejected.status == 499
        assert acquired == [] and budget._available == 0
    for worker in (other, untagged, empty, latest):
        worker.join(timeout=5)
        assert not worker.is_alive()
    assert set(errors) == {"old"}
    assert acquired == ["other", "untagged", "empty", "latest"]
    assert budget._available == 1 and not budget._waiting


def test_dashboard_read_lane_is_used_only_for_list_admission(dashboard_case, monkeypatch):
    from contextlib import contextmanager

    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    original, lanes, seqs = PLAN_READ_SLOTS.slot, [], []

    @contextmanager
    def slot(lane=None, *, lane_seq=None):
        lanes.append(lane)
        seqs.append(lane_seq)
        with original(lane=lane, lane_seq=lane_seq):
            yield

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", slot)
    client = api(dashboard_case)
    listed = client.get(ROOT, headers={"X-Workbench-Read-Lane": "dashboard-page-a"})
    assert listed.status_code == 200
    body = listed.get_json()
    list_slots = len(lanes)
    assert list_slots == 2 and all(lane == "dashboard-page-a" for lane in lanes)
    assert seqs[0] is not None and seqs[0] == seqs[1]
    item = body["data"]["items"][0]
    path = ROOT + "/items/" + item["item_ref"]
    detail = client.get(path, query_string={"snapshot_ref": body["meta"]["snapshot_ref"]},
                        headers={"X-Workbench-Read-Lane": "dashboard-page-a"})
    assert detail.status_code == 200 and lanes[list_slots:] == [None]
    response = client.post(path + "/transition", json={"request_key": "dashboard-lane-command-01",
        "write_token": item["write_context"]["write_token"], "input": follow()},
        headers={"X-Workbench-Read-Lane": "dashboard-page-a"})
    assert response.status_code == 200, response.get_json()
    assert len(lanes) > list_slots + 1 and all(lane is None for lane in lanes[list_slots + 1:])


def test_dashboard_materializes_only_page_and_detail_facts_without_changing_snapshot(dashboard_case):
    from core.models.workbench_dashboard import DashboardQuery
    from core.services.workbench.dashboard import service
    from tests.workbench.dashboard_support import NOW

    context_calls = []

    def context_factory(item_ref, actions, guard):
        context_calls.append((item_ref, tuple(actions), guard))
        return {"write_token": "tok-" + item_ref}

    reader = service.WorkbenchDashboardService(dashboard_case.conn, context_factory=context_factory)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    data = reader.project(sources)
    assert len(data["items"]) > 1 and all("_facts" not in item for item in data["items"])
    for item in data["items"]:
        assert set(item["_guard"]["identity"]) == {"item_ref", "category", "batch_ref", "task_ref", "outsourcing_ref"}
        expected = {
            "source_state": item["source_state"],
            "source_revision": item["_guard"]["source_revision"],
            "identity": item["_guard"]["identity"],
            "revision": item["_guard"]["revision"],
            "source": item["source"],
            "risk": item["risk"],
            "handling": item["_handling"],
        }
        assert item["_guard"] == expected
    public = reader.prepare_workspace(data, DashboardQuery(size=1))[0]
    assert len(public["items"]) == 1 and len(context_calls) == 1
    shown_ref = public["items"][0]["item_ref"]
    shown = next(item for item in data["items"] if item["item_ref"] == shown_ref)
    assert context_calls[0][0] == shown_ref and context_calls[0][2] is shown["_guard"]
    untouched = next(item for item in data["items"] if item["item_ref"] != shown_ref)
    with reader.read_snapshot():
        captured_detail = reader.load_detail_item(untouched["item_ref"], NOW, DashboardQuery())
    detail = reader.project_detail_item(captured_detail, DashboardQuery())
    assert detail["item_ref"] == untouched["item_ref"] and detail["_guard"] == untouched["_guard"]
    # 公开列表接口与写命令闭环：仅物化当页条目且签出的 5 列身份写票可直接提交处置。
    client = api(dashboard_case)
    listed = client.get(ROOT, query_string={"size": 1})
    assert listed.status_code == 200, listed.get_json()
    first = listed.get_json()["data"]["items"][0]
    transition = client.post(
        ROOT + "/items/" + first["item_ref"] + "/transition",
        json={
            "request_key": "page-materialized-write-closure-01",
            "write_token": first["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert transition.status_code == 200, transition.get_json()


def test_dashboard_analysis_reuses_streamed_pressure_without_retaining_calendar_geometry(dashboard_case, monkeypatch):
    from collections import Counter

    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.models.workbench_load_limits import MAX_OCCUPANCY_FRAME_CELLS
    from core.services.workbench.dashboard import calendar_capture
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    case.conn.execute("UPDATE SchemaVersion SET version=33 WHERE id=1")
    case.conn.commit()
    original, calls = calendar_capture.calendar_from_sources, Counter()
    index_type, indexes = calendar_capture.ResourceTaskIndex, []

    def resource_task_index(*args, **kwargs):
        index = index_type(*args, **kwargs)
        indexes.append(index)
        return index

    def calendar_factory(*args, **kwargs):
        factory = original(*args, **kwargs)
        assert factory is not None
        project = factory.project

        def tracked(resources, start, end, **options):
            for resource in resources:
                calls[resource["kind"], resource["ref"]] += 1
            return project(resources, start, end, **options)

        monkeypatch.setattr(factory, "project", tracked)
        return factory

    monkeypatch.setattr(calendar_capture, "calendar_from_sources", calendar_factory)
    # Capture and analysis share one metrics object; the only index constructor is in calendar_capture.
    monkeypatch.setattr(calendar_capture, "ResourceTaskIndex", resource_task_index)
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    facts = sources.facts
    metrics = facts.pressure_metrics
    assert metrics is not None
    assert len(calls) == len(metrics.summaries) == 2 and set(calls.values()) == {1}
    assert len(indexes) == 1 and indexes[0] is metrics.index
    index = indexes[0]
    # 一批装得下的单元格留在索引上供后续读取复用，驻留不超过一帧预算；汇总本身不带日历几何。
    assert set(index.measured) == set(metrics.summaries) and 0 < index.resident_cells() <= MAX_OCCUPANCY_FRAME_CELLS
    assert "resource_pressure" not in facts.raw
    assert "resources" not in facts.pressure
    assert facts.pressure["calendar_state"] == "available"
    assert isinstance(metrics.calendar, ArchivedCalendar) and metrics.calendar.source["schema_version"] == 33

    def no_geometry(value):
        if isinstance(value, dict):
            assert not value.get("days") and "windows" not in value
            for nested in value.values():
                no_geometry(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                no_geometry(nested)

    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    no_geometry(metrics.summaries)
    overview = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))
    assert set(calls.values()) == {1}
    # 单资源逐日明细与概览同一窗口口径。
    assert {row["resource_ref"] for row in overview["resources"]} == {ref for _kind, ref in metrics.summaries}
    resource = overview["resources"][0]
    detailed = project_dashboard_analysis(
        sources.facts, query=DashboardAnalysisQuery("resource_days", resource_ref=resource["resource_ref"], size=100))
    assert detailed["resources"][0]["window_metrics"] == resource["window_metrics"]
    assert detailed["resources"][0]["days"]
    assert len(indexes) == 1 and indexes[0] is metrics.index
    assert set(index.measured) == set(metrics.summaries) and index.resident_cells() <= MAX_OCCUPANCY_FRAME_CELLS
    no_geometry(metrics.summaries)


@pytest.mark.parametrize("early_source", ["external", "internal"])
def test_plan_without_resource_cohort_beyond_calendar_window_keeps_analysis_readable(dashboard_case, early_source):
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.facts.resource_frames import UnreadCalendar
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    case.conn.execute("UPDATE BatchOperations SET source='external', op_type_id=NULL, op_type_name='Plating' WHERE id=?", (case.op,))
    early = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,unit_us,setup_us) "
                              "VALUES ('DOP0','DB1',2,'Plating',?,0,0)", (early_source,)).lastrowid
    case.conn.execute(
        "UPDATE Schedule SET source='external', op_type_ref=NULL, op_type_label='Plating', op_type_name='Plating' "
        "WHERE version=1 AND op_id=?",
        (case.op,),
    )
    update_schedule_rows(
        case.conn, 1, machine_id=None, operator_id=None,
        start_time="2026-09-09T08:00:00", end_time="2026-09-11T08:00:00", sync_history=False,
    )
    insert_schedule_row(
        case.conn, 1, early, "2010-01-04T08:00:00", "2010-01-06T08:00:00",
        machine_id=None, operator_id=None,
    )
    case.conn.commit()
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    assert sources.facts.pressure["calendar_state"] == "unavailable"
    assert sources.facts.pressure_metrics is not None
    assert isinstance(sources.facts.pressure_metrics.calendar, UnreadCalendar)
    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    first = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("overview"))
    # The over-wide window only bounds per-resource calendar geometry. Without a resource
    # cohort nothing is projected, yet an internal task missing both identities still counts.
    assert first["state"] == "available" and first["resource_common"]["cohort"] == []
    assert sources.facts.pressure_metrics is not None and sources.facts.pressure_metrics._index is None
    gaps = 1 if early_source == "internal" else 0
    for kind in ("machine", "operator"):
        assert first["resource_common"][kind]["unknown_workload_count"] == gaps
    assert project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("overview")) == first


def test_reviewed_batch_quantity_change_and_partial_review_keep_reviewed_row_status(dashboard_case):
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import material_row_key, normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.batch.service import WorkbenchBatchService

    case = dashboard_case
    conn = case.conn
    conn.execute("INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES ('DMAT2','Copper','kg',500)")
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part',2,'2026-09-12','no')"
    )
    conn.commit()
    batch_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='DB2' AND active=1"
    ).fetchone()[0]
    mat1_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='material' AND entity_key='DMAT' AND active=1"
    ).fetchone()[0]
    mat2_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='material' AND entity_key='DMAT2' AND active=1"
    ).fetchone()[0]

    def _scope():
        return BatchFactScope(
            BatchFacts(conn, material_day="2026-09-10"),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )

    # 1. 正常维护 2 项物料需求并核对完成（批量 2，含缺口以便值班台建跟进处置，随后再改量）。
    with TransactionManager(conn).transaction(begin_immediate=True):
        WorkbenchBatchMaterialService(conn).apply_normalized(
            _scope(),
            batch_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {"row_key": None, "material_ref": mat1_ref, "required_quantity": 2, "available_quantity": 1, "operation_ref": None},
                        {"row_key": None, "material_ref": mat2_ref, "required_quantity": 2, "available_quantity": 1, "operation_ref": None},
                    ],
                }
            ),
        )
    db2_initial = next(
        row for row in case.read()[0]["items"] if row["category"] == "material" and row["source"]["batch_id"] == "DB2"
    )
    case.command(db2_initial, follow())
    # 2. 经正式批次服务把批量由 2 改为 5，触发全部物料待复核 (NULL, 1)。
    with TransactionManager(conn).transaction(begin_immediate=True):
        svc = WorkbenchBatchService(conn)
        prep = svc.preparation(_scope())
        svc.apply_prepared(prep.prepare("update", {"fields": {"quantity": 5}}, ref=batch_ref))

    item_all_pending = next(
        row for row in case.read()[0]["items"] if row["category"] == "material" and row["source"]["batch_id"] == "DB2"
    )
    assert item_all_pending["source"]["ready_status"] is None
    assert [row["code"] for row in item_all_pending["source"]["readiness_issues"]] == ["material_review_required"]
    assert all(
        row["ready_status"] is None and row["available_quantity"] is None
        for row in item_all_pending["source"]["requirements"]
    )

    # 3. 仅复核第 1 项物料（5/5）后，第 1 项行状态为 "yes"，第 2 项仍为 None，批次状态为 None。
    dmat_req_id = conn.execute(
        "SELECT id FROM BatchMaterials WHERE batch_id='DB2' AND material_id='DMAT'"
    ).fetchone()[0]
    with TransactionManager(conn).transaction(begin_immediate=True):
        WorkbenchBatchMaterialService(conn).apply_normalized(
            _scope(),
            batch_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": material_row_key(batch_ref, dmat_req_id),
                            "material_ref": mat1_ref,
                            "required_quantity": 5,
                            "available_quantity": 5,
                            "operation_ref": None,
                        },
                    ],
                }
            ),
        )
    item_partial = next(
        row for row in case.read()[0]["items"] if row["category"] == "material" and row["source"]["batch_id"] == "DB2"
    )
    assert item_partial["source"]["ready_status"] is None
    assert [row["code"] for row in item_partial["source"]["readiness_issues"]] == ["material_review_required"]
    by_code = {row["business_code"]: row for row in item_partial["source"]["requirements"]}
    assert (by_code["DMAT"]["ready_status"], by_code["DMAT"]["available_quantity"]) == ("yes", 5.0)
    assert (by_code["DMAT2"]["ready_status"], by_code["DMAT2"]["available_quantity"]) == (None, None)


def test_per_item_source_revision_guards_remark_review_and_downtime_mutations(dashboard_case):
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    created = case.report()["data"]["rows"][0]
    items = {row["category"]: row for row in case.read()[0]["items"]}

    # 1. Modifying only a production report's remark invalidates the actual item's write_token,
    #    while unrelated categories (e.g. material) stay unaffected.
    from types import SimpleNamespace

    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    WorkbenchProductionReportService(case.conn, clock=lambda: NOW).execute(
        "correct",
        created["report_ref"],
        {
            "remark": "remark-only update",
            "original_revision_ref": created["revision_ref"],
            "reason": "Clarify operator note",
            "declared_operator": "Foreman",
        },
        request_key="dashboard-report-remark-only-01",
        admit_context=lambda *_: noop,
    )
    with pytest.raises(WorkbenchCommandRejected) as stale_actual:
        case.command(items["actual"], follow(), key="dashboard-stale-actual-remark-01")
    assert stale_actual.value.code == "stale_write"
    assert case.command(items["material"], follow(), key="dashboard-material-unaffected-01")["result"] == "committed"

    # 2. Adjusting a material review state (including quantity_review_required) invalidates the material item's write_token.
    material_item = case.item("material")
    req_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='DB1'").fetchone()[0]
    case.conn.execute("UPDATE BatchMaterials SET reviewed_batch_quantity=NULL, quantity_review_required=1 WHERE id=?", (req_id,))
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as stale_material:
        case.command(material_item, follow(remark="After review tweak"), key="dashboard-stale-material-review-01")
    assert stale_material.value.code == "stale_write"

    # 3. Updating a non-overlapping downtime on the same machine invalidates the downtime item's write_token.
    afternoon = (datetime_to_us(datetime(2026, 9, 9, 15)), datetime_to_us(datetime(2026, 9, 9, 16)))
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail) "
        "VALUES ('DM1','2026-09-09 15:00:00','2026-09-09 16:00:00',?,?,'maintenance','Initial note')",
        afternoon,
    )
    case.conn.commit()
    downtime_item = case.item("downtime")
    case.conn.execute("UPDATE MachineDowntimes SET reason_detail='Updated note' WHERE start_us=?", (afternoon[0],))
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as stale_downtime:
        case.command(downtime_item, follow(), key="dashboard-stale-downtime-update-01")
    assert stale_downtime.value.code == "stale_write"


def test_transition_reads_only_single_item_closure_across_all_five_categories(external_handling_case, monkeypatch):
    from core.services.workbench.dashboard import facts as facts_module
    from core.services.workbench.execution.ledger import ExecutionLedgerService

    case = external_handling_case
    # Add an unrelated scheduled internal operation so any whole-plan execution load would read >1 operations.
    extra_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP2','DB1',2,'DT1','Turning','internal',3600000000,0)"
    ).lastrowid
    assert extra_op is not None
    insert_schedule_row(
        case.conn,
        1,
        extra_op,
        "2026-09-09T13:00:00",
        "2026-09-09T14:00:00",
        machine_id="DM1",
        operator_id="DO1",
    )
    case.conn.commit()
    case.register(index=1)

    client = api(case)
    listed = client.get(ROOT)
    assert listed.status_code == 200, listed.get_json()
    by_category = {}
    for row in listed.get_json()["data"]["items"]:
        by_category.setdefault(row["category"], row)
    assert set(by_category) == {"delivery", "material", "actual", "downtime", "external"}

    loaded_op_counts = []
    orig_ledger_load = ExecutionLedgerService.load

    def tracked_ledger_load(self, scope, operation_refs, **kwargs):
        loaded_op_counts.append(len(list(operation_refs)))
        return orig_ledger_load(self, scope, operation_refs, **kwargs)

    def patch_command_only(mp):
        mp.setattr(
            facts_module,
            "capture_resource_calendar",
            lambda *args, **kwargs: pytest.fail("Command unexpectedly captured the resource calendar"),
        )
        mp.setattr(
            facts_module,
            "candidate_catalog",
            lambda *args, **kwargs: pytest.fail("Command unexpectedly loaded candidate catalog"),
        )
        mp.setattr(
            facts_module.DashboardFacts,
            "_load_sources",
            lambda *args, **kwargs: pytest.fail("Command unexpectedly loaded the full dashboard sources"),
        )
        mp.setattr(ExecutionLedgerService, "load", tracked_ledger_load)

    with monkeypatch.context() as cmd_patch:
        patch_command_only(cmd_patch)
        for idx, category_name in enumerate(("delivery", "material", "actual", "downtime", "external"), start=1):
            item = by_category[category_name]
            resp = client.post(
                ROOT + "/items/" + item["item_ref"] + "/transition",
                json={
                    "request_key": f"dashboard-scoped-transition-{category_name}-{idx:02d}",
                    "write_token": item["write_context"]["write_token"],
                    "input": follow(),
                },
            )
            assert resp.status_code == 200, (category_name, resp.get_json())
            assert resp.get_json()["result"] == "committed"

    assert loaded_op_counts == [1]

    # Retained items after real production transitions (DB1 exits v2 and its material becomes ready)
    # also commit cleanly with 0 stale_write false positives.
    from tests.workbench.execution_ledger_support import publish_official_plan

    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part 2',2,'2026-09-12','yes')"
    )
    db2_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP-DB2-RET','DB2',1,'DT1','Turning','internal',3600000000,0)"
    ).lastrowid
    assert db2_op is not None
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": db2_op,
                "machine_id": "DM1",
                "operator_id": "DO1",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T10:00:00",
            }
        ],
        adopted_at="2026-09-08T18:00:00",
    )
    case.conn.execute("UPDATE BatchMaterials SET available_qty=required_qty, ready_status='yes' WHERE batch_id='DB1'")
    case.conn.execute("UPDATE Batches SET ready_status='yes' WHERE batch_id='DB1'")
    case.conn.commit()
    degraded = client.get(ROOT)
    assert degraded.status_code == 200, degraded.get_json()
    degraded_items = {row["item_ref"]: row for row in degraded.get_json()["data"]["items"]}
    with monkeypatch.context() as cmd_patch:
        patch_command_only(cmd_patch)
        for category_name in ("delivery", "material", "actual", "downtime"):
            retained = degraded_items[by_category[category_name]["item_ref"]]
            if category_name == "material":
                assert retained["source_state"] == "current" and retained["risk"]["code"] == "ready"
            else:
                assert retained["source_state"] == "not_currently_evaluated"
            resp = client.post(
                ROOT + "/items/" + retained["item_ref"] + "/transition",
                json={
                    "request_key": f"dashboard-degraded-transition-{category_name}",
                    "write_token": retained["write_context"]["write_token"],
                    "input": follow(remark="Retained after v2 adoption and material ready"),
                },
            )
            assert resp.status_code == 200, (category_name, resp.get_json())
            assert resp.get_json()["result"] == "committed"


def _retained_delivery_transition_selects(case, unrelated):
    """DB1 四类条目先登记处置，再发布只含 ``unrelated`` 个无关批次（各一道排程、一道待料）的正式计划 v2，DB1 的交付项
    留在当前正式计划之外；返回这条保留交付项单条处置期间发出的 SELECT。"""
    from tests.workbench.dashboard_support import connect
    from tests.workbench.execution_ledger_support import publish_official_plan

    v2_rows, deferred_ops = [], []
    for index in range(unrelated):
        batch = "DB" + str(index + 2)
        case.conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
            "VALUES (?,'DP1','Part 2',2,'2026-09-08','no')",
            (batch,),
        )
        scheduled_op = case.conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES (?,?,1,'DT1','Turning','internal',3600000000,0)",
            ("DOP-" + batch + "-1", batch),
        ).lastrowid
        deferred_op = case.conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES (?,?,2,'DT1','Turning','internal',3600000000,0)",
            ("DOP-" + batch + "-2", batch),
        ).lastrowid
        assert scheduled_op is not None and deferred_op is not None
        case.conn.execute(
            "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
            "VALUES (?,'DMAT',5,1,'no')",
            (batch,),
        )
        start = datetime(2026, 9, 9, 13) + timedelta(hours=2 * index)
        start_time, end_time = start.isoformat(), (start + timedelta(hours=2)).isoformat()
        insert_schedule_row(case.conn, 1, scheduled_op, start_time, end_time, machine_id="DM1", operator_id="DO1")
        v2_rows.append({"op_id": scheduled_op, "machine_id": "DM1", "operator_id": "DO1",
                        "start_time": start_time, "end_time": end_time})
        deferred_ops.append(deferred_op)
    case.conn.commit()

    sql_log = []

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(sql_log.append)
        return conn

    client = api(case, connect_factory=traced_connect)
    initial = client.get(ROOT)
    assert initial.status_code == 200, initial.get_json()
    db1_items = {
        row["category"]: row
        for row in initial.get_json()["data"]["items"]
        if row["subject"].startswith("DB1 · ")
    }
    assert set(db1_items) == {"delivery", "material", "actual", "downtime"}

    for idx, category_name in enumerate(("delivery", "material", "actual", "downtime"), start=1):
        item = db1_items[category_name]
        resp = client.post(
            ROOT + "/items/" + item["item_ref"] + "/transition",
            json={
                "request_key": f"dashboard-db1-initial-{category_name}-{idx:02d}",
                "write_token": item["write_context"]["write_token"],
                "input": follow(),
            },
        )
        assert resp.status_code == 200, (category_name, resp.get_json())
        assert resp.get_json()["result"] == "committed"

    publish_official_plan(case.conn, 2, v2_rows, adopted_at="2026-09-08T18:00:00", deferred_op_ids=deferred_ops)
    case.conn.commit()

    after_v2 = client.get(ROOT)
    assert after_v2.status_code == 200, after_v2.get_json()
    retained_delivery = next(
        row
        for row in after_v2.get_json()["data"]["items"]
        if row["item_ref"] == db1_items["delivery"]["item_ref"]
    )
    assert retained_delivery["source_state"] == "not_currently_evaluated"

    sql_log.clear()
    resp = client.post(
        ROOT + "/items/" + retained_delivery["item_ref"] + "/transition",
        json={
            "request_key": "dashboard-db1-retained-delivery-01",
            "write_token": retained_delivery["write_context"]["write_token"],
            "input": follow(remark="Retained delivery outside v2"),
        },
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["result"] == "committed"
    return [stmt for stmt in sql_log if stmt.lstrip().upper().startswith("SELECT")]


def test_retained_delivery_after_new_official_plan_avoids_other_batches(dashboard_case, tmp_path):
    """当前正式计划之外的保留交付项单条处置，SELECT 条数不随新计划里无关批次的数量（1 → 8）增长。"""
    one = _retained_delivery_transition_selects(dashboard_case, 1)
    (tmp_path / "eight").mkdir()
    cases = dashboard_fixture.__wrapped__(tmp_path / "eight")
    try:
        eight = _retained_delivery_transition_selects(next(cases), 8)
    finally:
        next(cases, None)
    assert one and eight
    assert len(eight) - len(one) == 0, (one, eight)


def test_downtime_without_detail_exposes_reason_code_and_preserves_null_reason(dashboard_case):
    case = dashboard_case
    case.conn.execute("UPDATE MachineDowntimes SET reason_code='maintenance', reason_detail=NULL")
    case.conn.commit()
    client = api(case)

    listed = client.get(ROOT)
    assert listed.status_code == 200, listed.get_json()
    downtime_item = next(row for row in listed.get_json()["data"]["items"] if row["category"] == "downtime")
    overlap_stop = downtime_item["source"]["downtimes"][0]
    assert overlap_stop["reason_code"] == "maintenance"
    assert overlap_stop["reason"] is None

    analysis = client.get(ROOT + "/analysis", query_string={"section": "downtime"})
    assert analysis.status_code == 200, analysis.get_json()
    data = analysis.get_json()["data"]
    assert data["downtimes"][0]["reason_code"] == "maintenance"
    assert data["downtimes"][0]["reason"] is None
    assert data["overlaps"][0]["source"]["downtimes"][0]["reason_code"] == "maintenance"
    assert data["overlaps"][0]["source"]["downtimes"][0]["reason"] is None


def test_later_registered_earlier_start_overlapping_downtime_preserves_id_order(dashboard_case):
    from datetime import datetime

    from core.shared.local_datetime import datetime_to_us
    from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

    case = dashboard_case
    # id=1 已登记为 09:00..11:00；后登记 id=2 开始更早（08:15..09:30），时间复合索引扫描会先命中 id=2。
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail) "
        "VALUES ('DM1','2026-09-09 08:15:00','2026-09-09 09:30:00',?,?,'tooling','Later registered earlier start')",
        (datetime_to_us(datetime(2026, 9, 9, 8, 15)), datetime_to_us(datetime(2026, 9, 9, 9, 30))),
    )
    case.conn.commit()
    expected_refs = [
        row[0]
        for row in case.conn.execute(
            "SELECT r.ref FROM MachineDowntimes d "
            "JOIN WorkbenchDashboardDowntimeRefs r ON r.source_id = d.id AND r.active = 1 "
            "WHERE d.machine_id = 'DM1' ORDER BY d.id ASC"
        )
    ]
    assert len(expected_refs) == 2
    window_rows = DashboardSourceRepository(case.conn).window_downtimes(
        ["DM1"],
        start_us=datetime_to_us(datetime(2026, 9, 9, 8)),
        end_us=datetime_to_us(datetime(2026, 9, 9, 10)),
    )
    assert len(window_rows) == 2 and {row["ref"] for row in window_rows} == set(expected_refs)

    client = api(case)
    listed = client.get(ROOT)
    assert listed.status_code == 200, listed.get_json()
    body = listed.get_json()
    downtime_item = next(row for row in body["data"]["items"] if row["category"] == "downtime")
    assert [row["downtime_ref"] for row in downtime_item["source"]["downtimes"]] == expected_refs

    detail = client.get(
        ROOT + "/items/" + downtime_item["item_ref"],
        query_string={"snapshot_ref": body["meta"]["snapshot_ref"]},
    )
    assert detail.status_code == 200, detail.get_json()
    assert [row["downtime_ref"] for row in detail.get_json()["data"]["item"]["source"]["downtimes"]] == expected_refs

    analysis = client.get(ROOT + "/analysis", query_string={"section": "downtime"})
    assert analysis.status_code == 200, analysis.get_json()
    analysis_data = analysis.get_json()["data"]
    assert [row["downtime_ref"] for row in analysis_data["downtimes"]] == expected_refs
    assert [row["downtime_ref"] for row in analysis_data["overlaps"][0]["source"]["downtimes"]] == expected_refs


def test_detail_and_history_routes_read_single_item_without_full_list_sort(dashboard_case, monkeypatch):
    from core.services.workbench.dashboard import facts as facts_module
    from core.services.workbench.dashboard.service import WorkbenchDashboardService

    case = dashboard_case
    item = case.item("delivery")
    case.command(item, follow())
    client = api(case)
    listed = client.get(ROOT).get_json()
    snapshot_ref = listed["meta"]["snapshot_ref"]
    filtered_listing = client.get(ROOT, query_string={"status": "closed"}).get_json()
    filtered_token = filtered_listing["meta"]["snapshot_ref"]
    target_ref = item["item_ref"]

    with monkeypatch.context() as patch:
        patch.setattr(
            facts_module.DashboardFacts,
            "_load_sources",
            lambda *args, **kwargs: pytest.fail("单条详情或历史不该全表加载 DashboardFacts._load_sources"),
        )
        patch.setattr(
            WorkbenchDashboardService,
            "selected",
            staticmethod(lambda *args, **kwargs: pytest.fail("单条详情或历史不该重排全列表 selected()")),
        )
        for suffix in ("", "/history"):
            resp = client.get(ROOT + "/items/" + target_ref + suffix, query_string={"snapshot_ref": snapshot_ref})
            assert resp.status_code == 200, resp.get_json()

        out_of_scope = client.get(
            ROOT + "/items/" + target_ref + "/history",
            query_string={"status": "closed", "history_page": "99", "snapshot_ref": filtered_token},
        )
        assert out_of_scope.status_code == 404 and out_of_scope.get_json()["error"]["code"] == "entity_not_found"


def test_dashboard_list_check_item_ref_reports_scope_membership_without_affecting_snapshot(dashboard_case):
    case = dashboard_case
    delivery = case.item("delivery")
    case.command(delivery, follow(owner="Straße"))
    client = api(case)

    base = client.get(ROOT, query_string={"page": 1, "size": 1})
    assert base.status_code == 200, base.get_json()
    base_body = base.get_json()
    assert "checked_item" not in base_body["data"]
    token = base_body["meta"]["snapshot_ref"]

    # 跨页条目仍在当前筛选范围内：checked_item.in_scope=True，且不进入 scope、复用原 snapshot_ref。
    all_items = client.get(ROOT, query_string={"size": 100}).get_json()["data"]["items"]
    second_page_ref = all_items[1]["item_ref"]
    checked_in = client.get(
        ROOT,
        query_string={"page": 1, "size": 1, "snapshot_ref": token, "check_item_ref": second_page_ref},
    )
    assert checked_in.status_code == 200, checked_in.get_json()
    checked_in_body = checked_in.get_json()
    assert checked_in_body["meta"]["snapshot_ref"] == token
    assert "check_item_ref" not in checked_in_body["data"]["scope"]
    assert checked_in_body["data"]["checked_item"] == {"item_ref": second_page_ref, "in_scope": True}

    # Python 权威 .casefold() 语义："STRASSE" 命中 "Straße"（in_scope=True），不匹配状态则 in_scope=False。
    casefold_hit = client.get(
        ROOT,
        query_string={"query": "STRASSE", "check_item_ref": delivery["item_ref"]},
    )
    assert casefold_hit.status_code == 200, casefold_hit.get_json()
    assert casefold_hit.get_json()["data"]["checked_item"] == {
        "item_ref": delivery["item_ref"],
        "in_scope": True,
    }
    filtered_out = client.get(
        ROOT,
        query_string={"status": "closed", "check_item_ref": delivery["item_ref"]},
    )
    assert filtered_out.status_code == 200, filtered_out.get_json()
    assert filtered_out.get_json()["data"]["checked_item"] == {
        "item_ref": delivery["item_ref"],
        "in_scope": False,
    }

    # 未知 48 位 ref 不报 404，返回 in_scope=False；格式不合法返 400；详情/历史接口不接受 check_item_ref。
    unknown_ref = "f" * 48
    missing_res = client.get(ROOT, query_string={"check_item_ref": unknown_ref})
    assert missing_res.status_code == 200
    assert missing_res.get_json()["data"]["checked_item"] == {"item_ref": unknown_ref, "in_scope": False}
    for bad in ("", "not-a-ref", "A" * 48):
        invalid = client.get(ROOT, query_string={"check_item_ref": bad})
        assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == "invalid_input"
    detail_reject = client.get(
        ROOT + "/items/" + delivery["item_ref"],
        query_string={"snapshot_ref": token, "check_item_ref": delivery["item_ref"]},
    )
    assert detail_reject.status_code == 400


def test_dashboard_list_check_batch_ref_reports_plan_membership_without_affecting_snapshot(dashboard_case):
    """MINOR 8：GET /dashboard 支持 check_batch_ref 返回 checked_batch，不计入 snapshot_ref scope。"""
    case = dashboard_case
    client = api(case)
    in_plan_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='DB1' AND active=1"
    ).fetchone()[0]
    unknown_ref = "e" * 48

    base = client.get(ROOT, query_string={"page": 1, "size": 1})
    assert base.status_code == 200
    base_body = base.get_json()
    assert "checked_batch" not in base_body["data"]
    token = base_body["meta"]["snapshot_ref"]

    checked_in = client.get(
        ROOT,
        query_string={"page": 1, "size": 1, "snapshot_ref": token, "check_batch_ref": in_plan_ref},
    )
    assert checked_in.status_code == 200, checked_in.get_json()
    checked_in_body = checked_in.get_json()
    assert checked_in_body["meta"]["snapshot_ref"] == token
    assert "check_batch_ref" not in checked_in_body["data"]["scope"]
    assert checked_in_body["data"]["checked_batch"] == {"batch_ref": in_plan_ref, "in_plan": True}

    checked_out = client.get(
        ROOT,
        query_string={"page": 1, "size": 1, "snapshot_ref": token, "check_batch_ref": unknown_ref},
    )
    assert checked_out.status_code == 200, checked_out.get_json()
    assert checked_out.get_json()["data"]["checked_batch"] == {"batch_ref": unknown_ref, "in_plan": False}

    for bad in ("", "not-a-ref", "B" * 48):
        invalid = client.get(ROOT, query_string={"check_batch_ref": bad})
        assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == "invalid_input"

    delivery = case.item("delivery")
    detail_reject = client.get(
        ROOT + "/items/" + delivery["item_ref"],
        query_string={"snapshot_ref": token, "check_batch_ref": in_plan_ref},
    )
    assert detail_reject.status_code == 400


def test_dashboard_and_candidate_comparison_bind_only_after_rulings_and_account_exact_32_byte_tokens(
    candidate_case, monkeypatch
):
    """R5-MIN-4 + R5-MIN-5：候选对比外批 404/超限 413、看板列表超页 400/超限 413 首读零签票，持有效票换外批保 409；
    看板分析临界精确字节预算下首读与续读均为 200。"""
    from tests.workbench.run_candidate_support import compute
    from web.public_token_registry import _EXTENSION_KEY, PUBLIC_TOKEN_LENGTH
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as analysis_route

    assert PUBLIC_TOKEN_LENGTH == 32
    case = candidate_case
    _, candidates = compute(case)
    cand_ref = candidates[0]
    case.batch("FOREIGN-B")
    case.conn.commit()
    foreign_batch_ref = case.ref("batch", "FOREIGN-B")

    client = api(case)
    ok_cmp = client.get(
        ROOT + "/candidates/" + cand_ref + "/comparison",
        query_string={"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"},
    )
    assert ok_cmp.status_code == 200, ok_cmp.get_json()
    cmp_token = ok_cmp.get_json()["meta"]["snapshot_ref"]
    assert len(cmp_token) == PUBLIC_TOKEN_LENGTH

    # 持有效票切换为候选外批次，先触发 409 snapshot_stale 而非 404。
    stale_cmp = client.get(
        ROOT + "/candidates/" + cand_ref + "/comparison",
        query_string={
            "range_start": "2026-09-09T00:00:00",
            "range_end": "2026-09-26T00:00:00",
            "batch_ref": foreign_batch_ref,
            "snapshot_ref": cmp_token,
        },
    )
    assert stale_cmp.status_code == 409 and stale_cmp.get_json()["error"]["code"] == "snapshot_stale"

    client.application.extensions.pop(_EXTENSION_KEY, None)
    foreign_cmp = client.get(
        ROOT + "/candidates/" + cand_ref + "/comparison",
        query_string={
            "range_start": "2026-09-09T00:00:00",
            "range_end": "2026-09-26T00:00:00",
            "batch_ref": foreign_batch_ref,
        },
    )
    assert foreign_cmp.status_code == 404
    over_page = client.get(ROOT, query_string={"page": 99, "size": 20})
    assert over_page.status_code == 400
    with monkeypatch.context() as mp_cap:
        mp_cap.setattr(dashboard_route, "MAX_BYTES", 64)
        mp_cap.setattr(analysis_route, "MAX_BYTES", 64)
        list_413 = client.get(ROOT)
        cmp_413 = client.get(
            ROOT + "/candidates/" + cand_ref + "/comparison",
            query_string={"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"},
        )
    assert list_413.status_code == 413 and cmp_413.status_code == 413
    assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {})

    # 看板分析临界精确字节预算：首读与续读均返回 200。
    baseline_an = client.get(ROOT + "/analysis", query_string={"section": "overview"})
    assert baseline_an.status_code == 200
    exact_len = len(baseline_an.data)
    client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_exact:
        mp_exact.setattr(analysis_route, "MAX_BYTES", exact_len)
        first_an = client.get(ROOT + "/analysis", query_string={"section": "overview"})
        assert first_an.status_code == 200 and len(first_an.data) == exact_len
        follow_an = client.get(
            ROOT + "/analysis",
            query_string={"section": "overview", "snapshot_ref": first_an.get_json()["meta"]["snapshot_ref"]},
        )
        assert follow_an.status_code == 200 and len(follow_an.data) == exact_len


def test_dashboard_413_leaves_zero_write_or_read_tokens_and_comparison_rejects_sort_and_stale_scope_early(
    candidate_case, dashboard_case, monkeypatch
):
    """R6-MIN-1a + R6-OD-1 + R6-OD-2 + R6-OD-3 + R6-OD-23：值班台列表与详情 413 零签写票零签读票，临界字节 200 写票可正常处置；
    候选比对移除无消费方 sort/order，持票切换批次在读运行头/归档前即返 409 snapshot_stale。"""
    from tests.workbench.dashboard_support import connect, follow
    from tests.workbench.run_candidate_support import compute
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import dashboard as dashboard_route

    dash_client = api(dashboard_case)
    baseline_list = dash_client.get(ROOT, query_string={"size": 100})
    assert baseline_list.status_code == 200
    exact_list_len = len(baseline_list.data)
    baseline_snap = baseline_list.get_json()["meta"]["snapshot_ref"]
    first_item_ref = baseline_list.get_json()["data"]["items"][0]["item_ref"]
    baseline_item = dash_client.get(
        ROOT + "/items/" + first_item_ref, query_string={"size": 100, "snapshot_ref": baseline_snap}
    )
    assert baseline_item.status_code == 200
    exact_item_len = len(baseline_item.data)

    dash_client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_413:
        mp_413.setattr(dashboard_route, "MAX_BYTES", exact_list_len - 1)
        over_list = dash_client.get(ROOT, query_string={"size": 100})
    assert over_list.status_code == 413
    ext = dash_client.application.extensions.get(_EXTENSION_KEY, {})
    assert "workbench-write-v1" not in ext and "workbench-read-v1" not in ext

    with monkeypatch.context() as mp_exact:
        mp_exact.setattr(dashboard_route, "MAX_BYTES", exact_list_len)
        ok_list = dash_client.get(ROOT, query_string={"size": 100})
    assert ok_list.status_code == 200 and len(ok_list.data) == exact_list_len
    ok_snap = ok_list.get_json()["meta"]["snapshot_ref"]
    write_tokens = dash_client.application.extensions[_EXTENSION_KEY]["workbench-write-v1"]["tokens"]
    before_write_tokens = set(write_tokens)
    with monkeypatch.context() as mp_item_413:
        mp_item_413.setattr(dashboard_route, "MAX_BYTES", exact_item_len - 1)
        over_item = dash_client.get(
            ROOT + "/items/" + first_item_ref, query_string={"size": 100, "snapshot_ref": ok_snap}
        )
    assert over_item.status_code == 413
    assert set(write_tokens) == before_write_tokens
    ok_item = ok_list.get_json()["data"]["items"][0]
    tran_resp = dash_client.post(
        ROOT + "/items/" + ok_item["item_ref"] + "/transition",
        json={
            "request_key": "r6-min-1a-exact-write-token",
            "write_token": ok_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert tran_resp.status_code == 200, tran_resp.get_json()

    case = candidate_case
    _, candidates = compute(case)
    cand_ref = candidates[0]
    b1_ref = case.ref("batch", "B1")
    sql_log = []

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(sql_log.append)
        return conn

    cmp_client = api(case, connect_factory=traced_connect)
    for bad_q in ({"sort": "delay"}, {"order": "desc"}, {"sort": "delay", "order": "asc"}):
        rejected = cmp_client.get(ROOT + "/candidates/" + cand_ref + "/comparison", query_string=bad_q)
        assert rejected.status_code == 400 and rejected.get_json()["error"]["code"] == "invalid_input"

    ok_cmp = cmp_client.get(ROOT + "/candidates/" + cand_ref + "/comparison")
    assert ok_cmp.status_code == 200, ok_cmp.get_json()
    cmp_snap = ok_cmp.get_json()["meta"]["snapshot_ref"]

    sql_log.clear()
    stale_scope = cmp_client.get(
        ROOT + "/candidates/" + cand_ref + "/comparison",
        query_string={"batch_ref": b1_ref, "snapshot_ref": cmp_snap},
    )
    assert stale_scope.status_code == 409 and stale_scope.get_json()["error"]["code"] == "snapshot_stale"
    assert not any(
        table in s for s in sql_log for table in ("WorkbenchRunJobs", "WorkbenchRunDecisionReadModels")
    ), sql_log

    # 请求带了窗口时，窗口也在读运行头/归档前判域。
    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    windowed = cmp_client.get(ROOT + "/candidates/" + cand_ref + "/comparison", query_string=window)
    assert windowed.status_code == 200, windowed.get_json()
    sql_log.clear()
    moved_window = cmp_client.get(
        ROOT + "/candidates/" + cand_ref + "/comparison",
        query_string={**window, "range_start": "2026-09-10T00:00:00",
                      "snapshot_ref": windowed.get_json()["meta"]["snapshot_ref"]},
    )
    assert moved_window.status_code == 409 and moved_window.get_json()["error"]["code"] == "snapshot_stale"
    assert not any(
        table in s for s in sql_log for table in ("WorkbenchRunJobs", "WorkbenchRunDecisionReadModels")
    ), sql_log


def test_unplanned_machines_50001_downtimes_keep_dashboard_200_through_planned_and_no_plan_states(dashboard_case):
    """R7-MAJ-2 + R7-OD-2 + R7-OD-3 + R8-MAJ-1 + R8-OD-5：200 台设备累计 50,001 条历史非重叠停机在非计划与全部排入正式计划两态下
    均保持值班台首屏、交期、待排物料、停机分析分页与单条停机处置返回 200，window_downtimes 命中 idx_wb_dashboard_downtime_active；
    删掉全部正式计划后首屏仍返回 200；物料按 ID 读取无冗余临时排序树。"""
    from data.repositories.workbench_dashboard_source_repo import (
        _MATERIALS_IN_WITH_REFS_SQL,
        _WINDOW_DOWNTIMES_SQL,
    )
    from tests.workbench.execution_ledger_support import publish_official_plan


    case = dashboard_case
    conn = case.conn
    conn.executemany(
        "INSERT INTO Machines(machine_id, name, status) VALUES (?, ?, 'active')",
        [(f"UNPLAN-M{idx:03d}", f"非计划设备{idx:03d}") for idx in range(200)],
    )
    base_us = datetime_to_us(datetime(2019, 1, 1, 8, 0, 0))
    downtime_rows = [
        (
            f"UNPLAN-M{idx // 250 if idx < 50000 else 0:03d}",
            "2019-01-01 08:00:00",
            "2019-01-01 08:30:00",
            base_us + idx * 3600_000_000,
            base_us + idx * 3600_000_000 + 1800_000_000,
            "maintenance",
            "active",
        )
        for idx in range(50001)
    ]
    conn.executemany(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        downtime_rows,
    )
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM MachineDowntimes").fetchone()[0] > 50001

    eqp = [
        row[3]
        for row in conn.execute("EXPLAIN QUERY PLAN " + _MATERIALS_IN_WITH_REFS_SQL, ('["DMAT1"]', 50001))
    ]
    assert not any("TEMP B-TREE" in step.upper() for step in eqp), eqp

    win_eqp = [
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + _WINDOW_DOWNTIMES_SQL,
            (
                json.dumps([f"UNPLAN-M{idx:03d}" for idx in range(200)]),
                datetime_to_us(datetime(2026, 9, 10, 0, 0, 0)),
                datetime_to_us(datetime(2026, 9, 9, 0, 0, 0)),
                50001,
            ),
        )
    ]
    assert any("idx_machine_downtimes_machine_time" in step for step in win_eqp), win_eqp
    assert any("idx_wb_dashboard_downtime_active" in step for step in win_eqp), win_eqp
    assert not any("SCAN d" in step or "SCAN r" in step or "SCAN MachineDowntimes" in step or "SCAN WorkbenchDashboardDowntimeRefs" in step for step in win_eqp), win_eqp
    assert not any("TEMP B-TREE" in step.upper() for step in win_eqp), win_eqp

    client = api(case)
    for path, qs in (
        (ROOT, {}),
        (ROOT, {"category": "delivery"}),
        (ROOT + "/analysis", {"section": "material"}),
        (ROOT + "/analysis", {"section": "downtime"}),
    ):
        resp = client.get(path, query_string=qs)
        assert resp.status_code == 200, (path, qs, resp.get_json())
        if path.endswith("/analysis") and qs.get("section") == "downtime":
            data = resp.get_json()["data"]
            assert len(data["downtimes"]) >= 1 and len(data["overlaps"]) >= 1

    # 将这 200 台拥有 50,001 条历史非重叠停机的设备全部排入正式计划 v2，并给 UNPLAN-M000 增加 1 条窗口内重叠停机。
    conn.executemany(
        "INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES (?, 'DT1')",
        [(f"UNPLAN-M{idx:03d}",) for idx in range(200)],
    )
    conn.executemany(
        "INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('DO1', ?)",
        [(f"UNPLAN-M{idx:03d}",) for idx in range(200)],
    )
    planned_ops = []
    for idx in range(200):
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, unit_us, setup_us) "
            "VALUES (?, 'DB1', ?, 'DT1', 'Turning', 'internal', 1800000000, 0)",
            (f"DOP-PLAN-{idx:03d}", idx + 2),
        ).lastrowid
        assert op_id is not None
        planned_ops.append(op_id)
    conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code, reason_detail, status) "
        "VALUES ('UNPLAN-M000', '2026-09-09 10:15:00', '2026-09-09 10:45:00', ?, ?, 'maintenance', 'In-window maintenance', 'active')",
        (datetime_to_us(datetime(2026, 9, 9, 10, 15, 0)), datetime_to_us(datetime(2026, 9, 9, 10, 45, 0))),
    )
    publish_official_plan(
        conn,
        2,
        [
            {
                "op_id": case.op,
                "machine_id": "DM1",
                "operator_id": "DO1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            *[
                {
                    "op_id": op_id,
                    "machine_id": f"UNPLAN-M{idx:03d}",
                    "operator_id": "DO1",
                    "start_time": "2026-09-09T10:00:00",
                    "end_time": "2026-09-09T11:00:00",
                }
                for idx, op_id in enumerate(planned_ops)
            ],
        ],
        adopted_at="2026-09-08T18:00:00",
    )
    conn.commit()

    planned_home = client.get(ROOT)
    assert planned_home.status_code == 200, planned_home.get_json()
    for qs in (
        {"section": "delivery"},
        {"section": "material"},
        {"section": "downtime"},
    ):
        an_resp = client.get(ROOT + "/analysis", query_string=qs)
        assert an_resp.status_code == 200, (qs, an_resp.get_json())
        if qs["section"] == "downtime":
            an_data = an_resp.get_json()["data"]
            assert an_data["pagination"]["totals"]["downtimes"] >= 50001
            assert len(an_data["downtimes"]) == 20
            assert len(an_data["overlaps"]) == 2
            snap_ref = an_resp.get_json()["meta"]["snapshot_ref"]
            page2_resp = client.get(
                ROOT + "/analysis",
                query_string={"section": "downtime", "page": 2, "size": 20, "snapshot_ref": snap_ref},
            )
            assert page2_resp.status_code == 200, page2_resp.get_json()
            page2_data = page2_resp.get_json()["data"]
            assert len(page2_data["downtimes"]) == 20
            assert {r["downtime_ref"] for r in an_data["downtimes"]}.isdisjoint(
                {r["downtime_ref"] for r in page2_data["downtimes"]}
            )

    downtime_list = client.get(ROOT, query_string={"category": "downtime"})
    assert downtime_list.status_code == 200, downtime_list.get_json()
    m000_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='UNPLAN-M000' AND active=1"
    ).fetchone()[0]
    m000_downtime_item = next(
        row
        for row in downtime_list.get_json()["data"]["items"]
        if row["source"]["machine_ref"] == m000_ref
    )
    tran_resp = client.post(
        ROOT + "/items/" + m000_downtime_item["item_ref"] + "/transition",
        json={
            "request_key": "r8-maj-1-planned-50001-transition",
            "write_token": m000_downtime_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert tran_resp.status_code == 200, tran_resp.get_json()
    assert tran_resp.get_json()["result"] == "committed"

    # 删掉全部正式计划后，值班台首屏仍返回 200。
    for table in ("ScheduleFrozenSegments", "ScheduleVersionRelations", "ScheduleCriticalChain",
                  "Schedule", "ScheduleDeferredOperations", "ScheduleVersionBatches", "ScheduleHistory"):
        conn.execute(f'DELETE FROM "{table}"')
    conn.commit()
    no_plan_resp = client.get(ROOT)
    assert no_plan_resp.status_code == 200, no_plan_resp.get_json()


def test_partially_returned_receipt_still_counts_as_awaiting_return(external_case):
    case = external_case
    ref = case.register(index=1)

    def arrive(quantity, at):
        case.shipments.confirm(case.shipments.preview({
            "outsourcing_ref": ref, "declared_operator": "Receiving clerk", "arrival_quantity": quantity,
            "arrival_at": at, "sync_production_report": False}))
        external = api(case).get(ROOT).get_json()["data"]["categories"]["external"]
        return external["awaiting_return_count"], external["returned_count"]

    assert arrive(4, "2026-09-08T10:00:00") == (1, 0)
    assert arrive(6, "2026-09-09T10:00:00") == (0, 1)


def test_dashboard_board_skips_ledger_load_for_future_unreported_unhandled_operations(
    dashboard_case, monkeypatch
):
    """S52-3: capture_dashboard_board loads ExecutionLedgerService ONLY for operations that have started
    (start_us <= as_of), have active reports (voided = 0), or have stored handling records — skipping
    unreported future unhandled operations (and skipping ledger.load completely when none qualify)."""
    from datetime import datetime
    from types import SimpleNamespace

    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.execution_ledger_support import publish_official_plan
    from web.read_cache import get_read_cache
    from web.runtime_host import install_wall_clock

    conn = dashboard_case.conn
    extra_ops = []
    for seq, code in ((2, "DOP2"), (3, "DOP3"), (4, "DOP4")):
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES (?,'DB1',?,'DT1','Turning','internal',1800000000,0)",
            (code, seq),
        ).lastrowid
        assert op_id is not None
        extra_ops.append(op_id)
    op_past, op_future_rep, op_future_handled, op_future_idle = (
        dashboard_case.op,
        extra_ops[0],
        extra_ops[1],
        extra_ops[2],
    )
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": op_past, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op_future_rep, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-12T08:00:00", "end_time": "2026-09-12T10:00:00"},
            {"op_id": op_future_handled, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-12T10:00:00", "end_time": "2026-09-12T12:00:00"},
            {"op_id": op_future_idle, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-12T12:00:00", "end_time": "2026-09-12T14:00:00"},
        ],
        adopted_at="2026-09-08T18:00:00",
    )
    conn.commit()
    rows_v2 = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT op_id, operation_ref, task_ref FROM Schedule WHERE version = 2")
    }
    op_past_ref, _ = rows_v2[op_past]
    op_future_rep_ref, task_future_rep = rows_v2[op_future_rep]
    op_future_handled_ref, task_future_handled = rows_v2[op_future_handled]
    op_future_idle_ref, _ = rows_v2[op_future_idle]

    client = api(dashboard_case)
    app = client.application
    current_clock = [datetime(2026, 9, 8, 20, 0, 0)]
    install_wall_clock(app, lambda: current_clock[0])

    loaded_batches = []
    orig_load = ExecutionLedgerService.load

    def tracked_load(self, scope, operation_refs, **kwargs):
        loaded_batches.append(list(operation_refs))
        return orig_load(self, scope, operation_refs, **kwargs)

    # 1. All 4 ops are in the future, unreported, and unhandled -> 0 ledger.load calls, assessed == 4, risk_count == 0.
    with monkeypatch.context() as patch:
        patch.setattr(ExecutionLedgerService, "load", tracked_load)
        resp_all_future = client.get(ROOT)
    assert resp_all_future.status_code == 200, resp_all_future.get_json()
    actual_cat_0 = resp_all_future.get_json()["data"]["categories"]["actual"]
    assert actual_cat_0["state"] == "loaded"
    assert actual_cat_0["assessed_count"] == 4
    assert actual_cat_0["risk_count"] == 0
    assert loaded_batches == []

    # 2. Record an active report on op_future_rep and handle op_future_handled via real API (at 2026-09-12T11:00:00).
    machine_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND active=1"
    ).fetchone()[0]
    operator_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND active=1"
    ).fetchone()[0]
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    WorkbenchProductionReportService(conn, clock=lambda: NOW).execute(
        "create",
        task_future_rep,
        {
            "actual_start": "2026-09-10T08:00:00",
            "actual_end": "2026-09-10T11:30:00",
            "completed_quantity": 2,
            "effective_processing_hours": 3.0,
            "actual_machine_ref": machine_ref,
            "actual_operator_ref": operator_ref,
            "remark": "early-reported-hours-overrun",
        },
        request_key="s52-3-future-report-01",
        admit_context=lambda *_: noop,
    )
    current_clock[0] = datetime(2026, 9, 12, 11, 0, 0)
    future_items = client.get(ROOT, query_string={"category": "actual", "size": 20}).get_json()["data"]["items"]
    handled_item = next(item for item in future_items if item["source"]["task_ref"] == task_future_handled)
    trans = client.post(
        ROOT + "/items/" + handled_item["item_ref"] + "/transition",
        json={
            "request_key": "s52-3-handle-future-01",
            "write_token": handled_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert trans.status_code == 200, trans.get_json()

    # 3. At NOW (2026-09-10T12:00:00), only past + reported + stored ops are loaded; future idle op is skipped!
    current_clock[0] = NOW
    get_read_cache(app).clear()
    loaded_batches.clear()
    with monkeypatch.context() as patch:
        patch.setattr(ExecutionLedgerService, "load", tracked_load)
        resp_mixed = client.get(ROOT, query_string={"category": "actual", "size": 20})
    assert resp_mixed.status_code == 200, resp_mixed.get_json()
    assert len(loaded_batches) == 1
    assert set(loaded_batches[0]) == {op_past_ref, op_future_rep_ref, op_future_handled_ref}
    assert op_future_idle_ref not in loaded_batches[0]
    mixed_data = resp_mixed.get_json()["data"]
    assert mixed_data["categories"]["actual"]["assessed_count"] == 4
    listed_ops = {item["source"]["operation_ref"] for item in mixed_data["items"]}
    assert listed_ops == {op_past_ref, op_future_rep_ref, op_future_handled_ref}
    assert op_future_idle_ref not in listed_ops
