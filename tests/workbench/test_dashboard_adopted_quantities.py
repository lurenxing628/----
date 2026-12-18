"""Dashboard task quantities come from real adopted work, not today's batch."""

from contextlib import nullcontext

import pytest
from flask import Blueprint

from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.piece_chain_support import adopt_candidate, adopt_trial, piece_candidate, saved_trial
from tests.workbench.point_downstream_support import ACTUAL, FIELD, app_for, read, read_body
from tests.workbench.trial_support import snapshot
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.dashboard import register_dashboard_routes

QUANTITY_FIELDS = ("quantity", "batch_quantity", "quantity_basis", "quantity_reason")
DASHBOARD = "/api/workbench/v1/dashboard"


def _client(case):
    app = app_for(case)
    blueprint = Blueprint("adopted_quantity_dashboard", __name__)
    register_dashboard_routes(blueprint)
    app.register_blueprint(blueprint)
    return app.test_client()


def _read_quantities(client, case, plan_ref):
    before = snapshot(case.conn)
    plan = read(client, "/api/workbench/v1/plans/" + plan_ref + "/workspace")["data"]
    actual = read_body(client, ACTUAL, plan_ref=plan_ref)["data"]
    field = read_body(client, FIELD + "/tasks", plan_ref=plan_ref, size=100)["data"]
    merged = read(client, DASHBOARD, size=100)["data"]
    standalone = read(client, DASHBOARD + "/analysis", plan_ref=plan_ref, section="timeline", size=100)["data"]
    assert merged["analysis_error"] is None
    assert merged["analysis"]["tasks"] == [] and merged["analysis"]["pagination"]["totals"]["tasks"] == 8
    assert actual["task_count"] == 8 and "items_complete" not in actual and "availability" not in actual
    assert plan["tasks_complete"] is True and plan["task_count"] == 8
    task_sets = {
        "plan": plan["tasks"], "actual": [item["task"] for item in actual["items"]],
        "field": field["tasks"],
        "standalone": standalone["tasks"],
    }
    result = {}
    for name, tasks in task_sets.items():
        assert len(tasks) == len({task["task_ref"] for task in tasks}) == 8, name
        assert len({task["operation_ref"] for task in tasks}) == 8, name
        assert all(task["plan_ref"] == plan_ref for task in tasks), name
        result[name] = {task["task_ref"]: (task["operation_ref"], task["piece_id"],
                        *(task[key] for key in QUANTITY_FIELDS)) for task in tasks}
    assert snapshot(case.conn) == before
    return result


@pytest.mark.parametrize("adoption", ["candidate", "trial"])
def test_dashboard_retains_adopted_piece_and_common_quantities_after_live_batch_edit(trial_case, adoption):
    case = trial_case
    _, _, candidates = piece_candidate(case)
    if adoption == "candidate":
        receipt = adopt_candidate(case, candidates[0])
        quantity_basis = "run_admission"
    else:
        _, _, saved = saved_trial(case, {"candidate_ref": candidates[0]})
        receipt = adopt_trial(case, saved)
        quantity_basis = "trial_creation"
    plan_ref = receipt["data"]["official_plan"]["plan_ref"]
    client = _client(case)
    original = _read_quantities(client, case, plan_ref)
    adopted = original["plan"]
    assert sum(row[1] is None for row in adopted.values()) == 2
    assert sum(row[1] is not None for row in adopted.values()) == 6
    for row in adopted.values():
        assert row[2:] == (3 if row[1] is None else 1, 3, quantity_basis, None)
    for name, rows in original.items():
        assert rows == adopted, name

    # This fixture changes only current batch master data.
    # It does not change any captured run, adopted audit, task, or plan row;
    # an older adopted task must retain its original work even after such drift.
    case.conn.execute("UPDATE Batches SET quantity=5 WHERE batch_id='B1'")
    case.conn.commit()
    assert case.conn.execute("SELECT quantity FROM Batches WHERE batch_id='B1'").fetchone()[0] == 5
    refreshed = _read_quantities(client, case, plan_ref)
    for name, rows in refreshed.items():
        assert rows == adopted, name


def test_trial_adoption_writes_t1_remaining_quantity_after_t0_to_t1_completion(trial_case):
    """#20：T0 候选生成时剩 3 件，T1 建试调前窗口内已完工剩 0 件，试调采用落库应写入 T1 remaining_quantity=0。"""
    from datetime import datetime

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import service as trial_adopter
    from tests.workbench.trial_support import create
    from tests.workbench.trial_support import service as trial_service

    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", unit_us=3_600_000_000)
    case.conn.commit()
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = candidate_adopter(case.conn)

    # T0：B1 与 B2 均未报工（剩余 3 件），生成正式计划 V1 与候选 C0。
    run_v1 = worker.execute(
        case.accept(key="q20-v1-run-req-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True)
    )
    cand_t0 = run_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(cand_t0)
    v1 = adopter.adopt(cand_t0, v1_prev["write_context"]["write_token"], "q20-v1-adopt-req-01", INTENT)["data"]["official_plan"]

    # T0 -> T1：B1 在窗口内报工完工 3 件（剩余量变为 0）。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0),
    )

    # T1：基于 T0 候选 C0 建试调、保存并采用；新正式计划 B1 必须记录 T1 的 remaining_quantity=0。
    draft = create(case, {"base": {"candidate_ref": cand_t0}}, key="q20-trial-create-01")
    saved = trial_service(case.conn).save(
        draft["draft_ref"],
        {"name": "T1 remaining zero"},
        draft["write_context"]["write_token"],
        "q20-trial-save-0001",
    )["data"]
    t_adopter = trial_adopter(case.conn)
    prev = t_adopter.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is True, prev
    adopted = t_adopter.adopt(
        saved["scenario_ref"],
        prev["write_context"]["write_token"],
        "q20-trial-adopt-001",
        INTENT,
    )
    assert adopted["result"] == "committed", adopted
    new_version = adopted["data"]["official_plan"]["version"]
    (remaining,) = case.conn.execute(
        "SELECT remaining_quantity FROM Schedule WHERE version=? AND op_id=?",
        (new_version, case.op_id),
    ).fetchone()
    assert remaining == 0
