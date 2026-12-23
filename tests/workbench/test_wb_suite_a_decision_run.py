"""排产运行、多目标候选、策略卡、决策对比、部分采用、偏好持久化与决策历史高杠杆业务套件。"""

from __future__ import annotations

import logging
import shutil
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import ensure_schema
from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.enums import RunCandidateStrategyRole
from core.models.workbench_batch_material import normalize_material_changes
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.run.decision import CORE_COVERAGE, CORE_METRIC_KEYS
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.runtime_config_defaults import default_snapshot_values
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_BASE as ADOPT_BASE
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import SCHEDULING_BASE as SCHED_BASE
from tests.workbench.wb_run_support import JobCase, compute, compute_two_objectives
from tests.workbench.wb_run_support import candidate_adopt_api as adopt_api
from tests.workbench.wb_run_support import candidate_adopt_service as adoption_service
from tests.workbench.wb_run_support import candidate_api as decision_api
from tests.workbench.wb_run_support import candidate_connect as connect
from tests.workbench.wb_run_support import pf as pf  # noqa: F401
from tests.workbench.wb_run_support import preflight_payload as pf_payload
from tests.workbench.wb_run_support import run_job_service as run_service
from tests.workbench.wb_trial_support import HISTORY_BASE, copy_case, four_source_case, history_api, history_read
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes
from web.runtime_host import install_wall_clock

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
PREF_ROOT = "/api/workbench/v1/scheduling/preferences"


@pytest.fixture(scope="module")
def _run_template_db(tmp_path_factory):
    tpl = tmp_path_factory.mktemp("wb_suite_a_run_tpl") / "template.sqlite"
    ensure_schema(str(tpl), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    conn = connect(tpl)
    try:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
            ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
        )
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Original lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Original operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
        for key, value in default_snapshot_values().items():
            conn.execute(
                "INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value))
            )
        case: Any = JobCase(conn)
        case.batch("B1")
        case.operation()
        case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
        conn.commit()
    finally:
        conn.close()
    return tpl


@pytest.fixture
def run_case(_run_template_db, tmp_path):
    path = tmp_path / "run_case.sqlite"
    shutil.copyfile(_run_template_db, path)
    conn = connect(path)
    obj: Any = JobCase(conn)
    obj.path = path
    obj.op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' ORDER BY id LIMIT 1").fetchone()[0]
    obj.app = Flask("wb-suite-a-decision-run")
    install_wall_clock(obj.app, datetime.now)
    obj.app.extensions["aps.ensure_request_db"] = lambda: g.db
    obj.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with obj.app.app_context():
        yield obj
    conn.close()


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


def _require_missing_material(case, batch_id: str, op_id: int) -> None:
    case.conn.execute("INSERT OR IGNORE INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        bref = case.ref("batch", batch_id)
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=bref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            bref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": case.ref("material", "STEEL"),
                            "required_quantity": 3,
                            "available_quantity": 0,
                            "operation_ref": _op_ref(case.conn, op_id),
                            "arrivals": [],
                        }
                    ],
                }
            ),
        )


def test_multi_objective_decision_summary_full_details_and_exports_align(run_case):
    case = run_case
    run_ref, refs = compute_two_objectives(case)
    assert len(refs) == 2
    client = decision_api(case)

    full_resp = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision",
        query_string={"reference_candidate_ref": refs[-1], "selected_candidate_ref": refs[0]},
    )
    summary_resp = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/summary",
        query_string={"reference_candidate_ref": refs[-1], "selected_candidate_ref": refs[0]},
    )
    assert full_resp.status_code == 200 and summary_resp.status_code == 200
    assert full_resp.headers["Cache-Control"] == "no-store"
    assert summary_resp.headers["Cache-Control"] == "no-store"

    full = full_resp.get_json()["data"]
    summary = summary_resp.get_json()["data"]
    assert summary["recommendation"] == full["recommendation"]
    assert summary["selection_basis"] == full["selection_basis"]
    assert len(full["candidates"]) == 2
    for core, complete in zip(summary["candidates"], full["candidates"]):
        assert set(core["metrics"]) == set(CORE_METRIC_KEYS)
        assert set(core["coverage"]) == set(CORE_COVERAGE)
        for key in CORE_METRIC_KEYS:
            assert core["metrics"][key] == complete["metrics"][key]

    # 明细视角（operations / batches / preparation / resource / export）全部返回 200 且数据非空
    for sub in ("operations", "batches", "preparation"):
        resp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/{sub}",
            query_string={"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]},
        )
        assert resp.status_code == 200, (sub, resp.get_json())
        assert resp.get_json()["data"]["items"]

    res_resp = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/resources",
        query_string={"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]},
    )
    assert res_resp.status_code == 200, res_resp.get_json()
    assert res_resp.get_json()["data"]

    snap = full_resp.get_json()["meta"]["snapshot_ref"]
    for fmt in ("csv", "xlsx"):
        exp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/export",
            query_string={
                "snapshot_ref": snap,
                "selected_candidate_ref": refs[0],
                "reference_candidate_ref": refs[-1],
                "section": "overview",
                "format": fmt,
            },
        )
        assert exp.status_code == 200 and len(exp.data) > 0


def test_partial_run_stage_deferral_adopts_and_unmasked_skip_blocks(run_case):
    case = run_case
    op2 = case.operation("B1", seq=2)
    _require_missing_material(case, "B1", op2)

    # 1. 仅按阶段待料 -> state == partial 且可采用
    accepted = case.accept(key="suite-partial-run-0001", settings=case.settings("B1", material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result["state"] == "partial"
    cand_ref = result["candidates"][0]["candidate_ref"]
    client = adopt_api(case)
    preview = client.post(ADOPT_BASE + cand_ref + "/adopt-preview", json={})
    assert preview.status_code == 200
    preview_data = preview.get_json()["data"]
    assert preview_data["validation"]["can_adopt"] is True
    assert preview_data["task_count"] == 1

    adopted = client.post(
        ADOPT_BASE + cand_ref + "/adopt",
        json={
            "write_token": preview_data["write_context"]["write_token"],
            "request_key": "suite-partial-adopt-01",
            "input": INTENT,
        },
    )
    assert adopted.status_code == 200, adopted.get_json()
    assert [row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=1")] == [case.op_id]

    # 2. 另加缺资源跳过批次 B2 -> 待料不掩盖 B2 跳过，采用预检以 candidate_incomplete 拒绝
    case.batch("B2")
    case.operation("B2", machine_id=None)
    case.conn.commit()
    acc2 = case.accept(
        key="suite-partial-run-0002",
        settings=case.settings("B1", "B2", material_strategy="stage", missing_resource_policy="exclude"),
    )
    res2 = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        acc2["run_ref"], admit_claim=nullcontext(True)
    )
    denied = adoption_service(case.conn).preview(res2["candidates"][0]["candidate_ref"])
    assert denied["validation"]["can_adopt"] is False
    assert [item["code"] for item in denied["validation"]["issues"]] == ["candidate_incomplete"]


def test_strategy_cards_after_official_v1_expose_valid_roles_and_winners(run_case):
    case = run_case
    run_now = datetime(2026, 9, 9, 7, 30, 0)
    # 先发布 V1（含 B1）
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="suite-sc-v1-run-0001")
    adopter = adoption_service(case.conn, clock=lambda: run_now)
    v1_prev = adopter.preview(v1_refs[0])
    assert v1_prev["validation"]["can_adopt"] is True
    adopter.adopt(v1_refs[0], v1_prev["write_context"]["write_token"], "suite-sc-v1-adopt-01", INTENT)

    # 新增急单 B2，基于已有正式版重排产生策略卡
    case.batch("B2", due_date="2026-09-09", priority="urgent")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2", start_date="2026-09-09"),
        material_day=date.today().isoformat(),
        evaluated_at=run_now,
    )
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)[0]
    rsvc = run_service(case.conn, clock=lambda: run_now)
    rprev = rsvc.preview(admit_preflight_input_token(input_ref), now=run_now)
    acc = rsvc.accept(input_ref, rprev["write_context"]["write_token"], "suite-sc-v2-run-0001")
    comp = WorkbenchRunWorker(case.conn, clock=lambda: run_now, solve_host=SHARED_SOLVE_HOST).execute(
        acc["run_ref"], admit_claim=nullcontext(True)
    )
    assert comp["state"] == "complete" and comp["candidates"]

    client = decision_api(case)
    summary = client.get(f"{SCHED_BASE}/runs/{acc['run_ref']}/decision/summary").get_json()["data"]
    valid_roles = {role.value for role in RunCandidateStrategyRole} | {None}
    assert all(cand.get("strategy_role") in valid_roles for cand in summary["candidates"])
    basis = summary["selection_basis"]
    assert basis["selected_candidate_ref"] in {cand["candidate_ref"] for cand in summary["candidates"]}
    assert set(basis["objective_winners"]) == set(basis["target_objectives"])


def test_scheduling_preferences_save_replay_and_stale_token_rejection(pf):
    def _read():
        resp = pf.get(PREF_ROOT)
        assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-store"
        return resp.get_json()["data"]

    initial = _read()
    token = initial["write_context"]["write_token"]
    pref_input = pf_payload(pf, hold_window=None, material_strategy="stage")
    first = pf.post(PREF_ROOT, json={"request_key": "suite-pref-save-0001", "write_token": token, "input": pref_input})
    assert first.status_code == 200, first.get_json()
    assert first.get_json()["result"] == "committed" and first.get_json()["replayed"] is False

    replay = pf.post(PREF_ROOT, json={"request_key": "suite-pref-save-0001", "write_token": token, "input": pref_input})
    assert replay.status_code == 200 and replay.get_json()["replayed"] is True

    stale = pf.post(PREF_ROOT, json={"request_key": "suite-pref-save-0002", "write_token": token, "input": pref_input})
    assert stale.status_code == 409

    after = _read()
    assert after["input"]["material_strategy"] == "stage"


@pytest.fixture(scope="module")
def _history_template(tmp_path_factory):
    with four_source_case(tmp_path_factory.mktemp("suite-a-history-tpl")) as case:
        yield case


def test_decision_history_timelines_metrics_and_exports(_history_template, tmp_path):
    case: Any = copy_case(_history_template, tmp_path)
    try:
        with case.app.app_context():
            client = history_api(case)
            official = history_read(client, timeline="official")["data"]
            assert official["entries"]
            run_timeline = history_read(client, timeline="run")["data"]
            assert run_timeline["entries"]

            snap = history_read(client, timeline="official")["meta"]["snapshot_ref"]
            for fmt in ("csv", "xlsx"):
                exp = client.get(
                    HISTORY_BASE + "/export",
                    query_string={"timeline": "official", "section": "entries", "format": fmt, "snapshot_ref": snap},
                )
                assert exp.status_code == 200 and len(exp.data) > 0
    finally:
        case.conn.close()


def test_run_jobs_http_preview_accept_and_status_read(run_case):
    from types import SimpleNamespace

    case = run_case
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: None)
    bp = Blueprint("suite_a_jobs", __name__)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind():
        g.db = case.conn

    client = case.app.test_client()
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1"), material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 9, 7, 30)
    )
    input_ref = issue_preflight_input_token(prepared)[0]
    prev = client.post(SCHED_BASE + "/runs/preview", json={"input_ref": input_ref})
    assert prev.status_code == 200, prev.get_json()
    token = prev.get_json()["data"]["write_context"]["write_token"]

    acc = client.post(
        SCHED_BASE + "/runs",
        json={"request_key": "suite-run-http-accept01", "write_token": token, "input_ref": input_ref},
    )
    assert acc.status_code == 202, acc.get_json()
    run_ref = acc.get_json()["run_ref"]
    status_resp = client.get(f"{SCHED_BASE}/runs/{run_ref}")
    assert status_resp.status_code == 200
    assert status_resp.get_json()["data"]["run_ref"] == run_ref
