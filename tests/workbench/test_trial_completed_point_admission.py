"""当前侧完工点按建稿准入的工作取证：候选生成后经批次维护改了定额或批量，从旧候选与新正式版建试调结论一致。"""

from contextlib import nullcontext
from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.models.duration import HOUR_US
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.trial_support import create, read_draft, read_scenario, service, written_scenario
from tests.workbench.trial_support import trial_case as trial_case
from web.routes.workbench.batches import register_batch_routes
from web.runtime_host import install_wall_clock

_POINT = {"event_kind": "point", "duration_seconds": 0, "occupies_resources": False}
#: B2 在两次排产起日（09-10）之前的这一刻零时长报齐，整批结案，草稿按这次完工实绩固定它。
_DONE_AT = "2026-09-09T10:00:00"


def _candidate_ref(case, key, *, start_date):
    """B1、B2 按 ``start_date`` 起日真实排产，返回这次运行的候选。"""
    accepted = case.accept(key=key, settings=case.settings("B1", "B2", start_date=start_date))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def _adopt(case, candidate_ref):
    """经公开候选采用成为新一版正式计划，返回版本号。"""
    checked = candidate_adoption(case.conn).preview(candidate_ref)
    assert checked["validation"]["can_adopt"], checked["validation"]
    outcome = candidate_adoption(case.conn).adopt(
        candidate_ref, checked["write_context"]["write_token"], "completed-point-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _maintain_b2(case, action, payload):
    """经公开批次维护路由改 B2：先读批次详情取写令牌，再提交 ``batch.<action>``。"""
    app = Flask("trial-completed-point-batch")
    install_wall_clock(app, datetime.now)
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    blueprint = Blueprint("workbench", __name__)
    register_batch_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", "B2")
    token = client.get(path).get_json()["data"]["write_context"]["write_token"]
    response = client.post(path + "/" + action, json={
        "request_key": "completed-point-" + action, "write_token": token, "input": payload})
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()


def _four_reads(case, intent, key):
    """建稿返回、草稿重读、保存返回与方案重开四个公开出口。"""
    draft = create(case, intent, key=key + "-create")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"], {"name": key}, reread["write_context"]["write_token"], key + "-save"))
    return draft, reread, saved, read_scenario(case.conn, saved["scenario_ref"])


@pytest.mark.parametrize(
    ("old_unit_hours", "new_unit_hours", "new_quantity", "point"),
    [
        pytest.param(1, 0, 3, True, id="unit-hours-1-to-0"),
        pytest.param(0, 1, 3, False, id="unit-hours-0-to-1"),
        pytest.param(0, 0, 5, True, id="zero-hours-batch-3-to-5"),
    ],
)
def test_completed_point_reads_the_work_its_draft_admitted(trial_case, old_unit_hours, new_unit_hours, new_quantity,
                                                           point):
    """B2 只有一道准备工时为 0 的自制工序（3 件，M2/O2），B1 不报工留作兄弟批次。先按旧工作排出候选，再在首次正式采用前
    经批次维护改 B2 的单件工时或批量，按新工作排产并采用为正式版，按新目标量在 09-09 10:00 零时长报齐。

    从旧候选和从新正式版建试调，当前侧都按建稿准入的工作取证：新工作是零工时就带点事件三键，否则三键全无而零跨度完工锚
    照常保留；四个出口一致。旧候选的原侧仍是候选自己的原安排与原需求：原单件工时 1 的是 3 小时正时段，原零工时的是原点，
    原需求量仍是 3 件。"""
    case = trial_case
    case.batch("B2")
    target = operation_ref(
        case, case.operation("B2", setup_us=0, unit_us=old_unit_hours * HOUR_US, machine_id="M2", operator_id="O2"))
    case.conn.commit()
    old_candidate = _candidate_ref(case, "completed-point-old-run", start_date="2026-09-10")
    if new_unit_hours != old_unit_hours:
        _maintain_b2(case, "operation_update", {"operation_ref": target, "fields": {"unit_hours": new_unit_hours}})
    else:
        _maintain_b2(case, "update", {"fields": {"quantity": new_quantity}})
    version = _adopt(case, _candidate_ref(case, "completed-point-new-run", start_date="2026-09-10"))
    task_ref, = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=? AND operation_ref=?", (version, target)).fetchone()
    reported = case.command("create", task_ref, case.values(
        new_quantity, actual_start=_DONE_AT, actual_end=_DONE_AT, effective_processing_hours=0,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert reported["result"] == "committed", reported

    sources = {"candidate": {"base": {"candidate_ref": old_candidate}}, "plan": {"base": {"plan_ref": case.plan_ref(version)}}}
    for name, intent in sources.items():
        for data in _four_reads(case, intent, "completed-point-" + name):
            task = next(task for task in data["tasks"] if task["operation_ref"] == target)
            anchor = task["execution_anchor"]
            assert (anchor["basis"], anchor["start"], anchor["end"]) == ("completed_actuals", _DONE_AT, _DONE_AT), task
            assert (task["start"], task["end"], task["machine_ref"], task["operator_ref"]) == (
                _DONE_AT, _DONE_AT, case.ref("machine", "M2"), case.ref("operator", "O2")), task
            assert task["execution"]["target_quantity"] == new_quantity, task
            if point:
                assert {key: task[key] for key in _POINT} == _POINT, (name, task)
            else:
                assert not set(_POINT) & set(task), (name, task)
            if name == "candidate":
                original = task["original"]
                assert task["hours"]["quantity"] == 3, task
                if old_unit_hours:
                    assert original["start"] < original["end"] and not set(_POINT) & set(original), original
                    assert task["hours"]["total_hours"] == 3, task
                else:
                    assert original["start"] == original["end"], original
                    assert {key: original[key] for key in _POINT} == _POINT, original


@pytest.mark.parametrize("source", ["candidate", "plan"])
def test_exited_completed_point_reads_its_frozen_execution_in_every_read(trial_case, source):
    """B2 只有一道零工时自制工序（3 件）。按 09-09 起日排产采用的正式版把它排成点；之后它在 M2/O2 报 09:00–10:00 完工，再
    排出把它当执行种子 09:00–10:00 的候选，然后这笔报工更正为 10:00 零时长完工。从候选或 v1 建稿，当前侧都按 10:00 零时长完工固定。

    建稿后这笔报工经公开冲销、B2 撤出当前正式计划再经公开批量删除，B2 退出本次试调有效范围：草稿重读、保存返回与方案重开
    三个出口都按建稿冻结的执行结算这一行，执行仍是建稿时的 10:00 零时长完工，当前侧仍是点事件，工时仍是 0 小时、3 件。"""
    case = trial_case
    case.batch("B2")
    target = operation_ref(case, case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2"))
    case.conn.commit()
    version = _adopt(case, _candidate_ref(case, "exited-point-first-run", start_date="2026-09-09"))
    task_ref, = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=? AND operation_ref=?", (version, target)).fetchone()
    created = case.command("create", task_ref, case.values(
        3, actual_start="2026-09-09T09:00:00", actual_end=_DONE_AT, effective_processing_hours=1,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert created["result"] == "committed", created
    report = created["data"]["rows"][-1]
    intent = ({"base": {"candidate_ref": _candidate_ref(case, "exited-point-second-run", start_date="2026-09-09")}} if source == "candidate"
              else {"base": {"plan_ref": case.plan_ref(version)}})
    corrected = case.command("correct", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "actual_start": _DONE_AT, "effective_processing_hours": 0,
        "reason": "零工时工序按完工时刻登记"})
    assert corrected["result"] == "committed", corrected

    draft = create(case, intent, key="exited-point-create-" + source)
    frozen = next(task for task in draft["tasks"] if task["operation_ref"] == target)
    assert {key: frozen[key] for key in _POINT} == _POINT, frozen
    assert (frozen["hours"]["total_hours"], frozen["hours"]["quantity"]) == (0, 3), frozen
    voided = case.command("report_void", report["report_ref"], {
        "original_revision_ref": corrected["data"]["rows"][-1]["revision_ref"], "reason": "误报",
        "declared_operator": "班组长"})
    assert voided["result"] == "committed", voided
    withdraw_batch(case.conn, "B2")
    delete_batch(case.conn, "B2")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "exited point " + source},
                                    reread["write_context"]["write_token"], "exited-point-save-" + source))
    for data in (reread, saved):
        task = next(task for task in data["tasks"] if task["operation_ref"] == target)
        assert task["execution"] == frozen["execution"], task
        assert (task["start"], task["end"]) == (_DONE_AT, _DONE_AT), task
        assert {key: task[key] for key in _POINT} == _POINT, task
        assert task["occupancy"] == [], task
        assert task["duration_reason"] is None, task
        assert (task["hours"]["total_hours"], task["hours"]["quantity"]) == (0, 3), task
        assert task["original"] == frozen["original"], task
