"""试调工作台高杠杆业务场景套件：草稿生命周期、一键保存并采用、冲突/重叠/顺延校验、多方案历史、暂停冻结与阶段待料。"""

from __future__ import annotations

import logging
import shutil
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from flask import Flask

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.resource.entities import WorkbenchResourceService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from data.repositories.operator_machine_repo import OperatorMachineRepository
from tests._support.runtime_config_defaults import default_snapshot_values
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import ensure_schema
from tests.workbench.wb_catalog_support import publish_official_plan
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import JobCase
from tests.workbench.wb_run_support import candidate_adopt_service as candidate_adoption_service
from tests.workbench.wb_trial_support import (
    official,
    read_draft,
    read_scenario,
    trial_adoption_service,
    trial_service,
    written_scenario,
)
from tests.workbench.wb_trial_support import trial_adoption_api as adoption_api
from tests.workbench.wb_trial_support import trial_candidate as candidate
from tests.workbench.wb_trial_support import trial_changed as changed
from tests.workbench.wb_trial_support import trial_connect as connect
from tests.workbench.wb_trial_support import trial_create as create
from tests.workbench.wb_trial_support import trial_snapshot as snapshot
from web.runtime_host import install_wall_clock

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
DRAFT_BASE = "/api/workbench/v1/trial/drafts/"
SAVE_ADOPT_INPUT = {"name": "试调保存并采用", "reason": "人工试调确认", "declared_operator": "计划员甲"}


@pytest.fixture(scope="module")
def _trial_template_db(tmp_path_factory):
    """模块级模板库：schema + 3 机台 3 人员 + B1 基础数据只建一次，每用例 copyfile 秒级隔离。"""
    tpl = tmp_path_factory.mktemp("wb_suite_a_trial_tpl") / "template.sqlite"
    ensure_schema(str(tpl), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    conn = connect(tpl)
    try:
        conn.execute(
            "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
            ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
        )
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
        for i in (1, 2, 3):
            conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (f"M{i}", f"Lathe {i}"))
            conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (f"M{i}",))
            conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (f"O{i}", f"Operator {i}"))
            conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (f"O{i}", f"M{i}"))
        for key, value in default_snapshot_values().items():
            conn.execute(
                "INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value))
            )
        case: Any = JobCase(conn)
        case.batch("B1")
        case.operation(setup_us=0, unit_us=HOUR_US)
        case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
        conn.commit()
    finally:
        conn.close()
    return tpl


@pytest.fixture
def case(_trial_template_db, tmp_path):
    path = tmp_path / "trial_case.sqlite"
    shutil.copyfile(_trial_template_db, path)
    conn = connect(path)
    obj: Any = JobCase(conn)
    obj.path = path
    obj.op_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='B1' ORDER BY id LIMIT 1").fetchone()[0]
    obj.app = Flask("wb-suite-a-trial")
    install_wall_clock(obj.app, datetime.now)
    obj.app.config["DATABASE_PATH"] = str(path)
    obj.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with obj.app.app_context():
        yield obj
    conn.close()


def _adopt_official_v1(case):
    cand_ref = candidate(case)["base"]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"] is True, preview
    adopter.adopt(cand_ref, preview["write_context"]["write_token"], "suite-trial-official-v1", INTENT)
    return {"base": {"plan_ref": case.plan_ref(1)}}


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


@pytest.mark.parametrize("kind", ["official", "candidate"])
def test_trial_draft_change_reopen_save_and_discard_lifecycle(case, kind):
    intent = _adopt_official_v1(case) if kind == "official" else candidate(case)
    draft = create(case, intent, key="suite-trial-create-" + kind)
    assert draft["validation"]["constraints_status"] == "valid"

    reopened = read_draft(case.conn, draft["draft_ref"])
    assert reopened["capacity"] == draft["capacity"] and reopened["base_identity"] == draft["base_identity"]

    updated = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="suite-trial-chg-" + kind
    )
    task = updated["tasks"][0]
    assert (task["start"], task["end"], task["task_ref"]) == (
        "2026-09-09T13:00:00",
        "2026-09-09T16:00:00",
        draft["tasks"][0]["task_ref"],
    )
    assert (task["machine_ref"], task["operator_ref"]) == (case.ref("machine", "M2"), case.ref("operator", "O2"))
    assert updated["validation"]["constraints_status"] == "valid"
    assert len(updated["change_history"]) == 1
    draft_entry = updated["change_history"][0]
    assert (draft_entry["before"]["machine_code"], draft_entry["before"]["operator_code"]) == ("M1", "O1")
    assert (draft_entry["after"]["machine_code"], draft_entry["after"]["operator_code"]) == ("M2", "O2")

    other_conn = connect(case.path)
    try:
        restored = read_draft(other_conn, draft["draft_ref"])
        assert restored["tasks"] == updated["tasks"]
        assert restored["change_history"] == updated["change_history"]
        saved = written_scenario(
            trial_service(other_conn),
            trial_service(other_conn).save(
                draft["draft_ref"],
                {"name": "Saved " + kind},
                restored["write_context"]["write_token"],
                "suite-trial-save-" + kind,
            ),
        )
        assert saved["scenario_ref"] != draft["draft_ref"]
        assert saved["tasks"][0]["task_ref"] != task["task_ref"]
        assert len(saved["change_history"]) == 1
        saved_entry = saved["change_history"][0]
        assert (saved_entry["before"]["machine_code"], saved_entry["before"]["operator_code"]) == ("M1", "O1")
        assert (saved_entry["after"]["machine_code"], saved_entry["after"]["operator_code"]) == ("M2", "O2")

        after_save = read_draft(other_conn, draft["draft_ref"])
        assert after_save["status"] == "editing" and after_save["write_context"]["write_token"] is not None

        discarded = trial_service(other_conn).discard(
            draft["draft_ref"],
            {"confirm": True},
            after_save["write_context"]["write_token"],
            "suite-trial-discard-" + kind,
        )["data"]
        assert discarded["status"] == "discarded"
        assert read_draft(other_conn, draft["draft_ref"])["write_context"]["write_token"] is None

        with pytest.raises(WorkbenchCommandRejected):
            trial_service(other_conn).discard(
                draft["draft_ref"],
                {"confirm": True},
                after_save["write_context"]["write_token"],
                "suite-discard-stale-" + kind,
            )
    finally:
        other_conn.close()


def test_save_and_adopt_atomic_commit_replay_and_blocker_rejection(case):
    draft = create(case, official(case), key="suite-sa-create-0001")
    moved = changed(case, draft, start="2026-09-09T13:00:00", machine="M2", operator="O2", key="suite-sa-change-0001")
    client = adoption_api(case)
    path = DRAFT_BASE + moved["draft_ref"]

    before = snapshot(case.conn)
    preview_resp = client.post(path + "/save-and-adopt-preview", json={"expected_revision": moved["revision"]})
    assert preview_resp.status_code == 200, preview_resp.get_json()
    preview_data = preview_resp.get_json()["data"]
    assert preview_data["validation"]["can_adopt"] is True
    assert preview_data["write_context"]["capabilities"] == {"trial.save_and_adopt": True}
    assert snapshot(case.conn) == before

    key = "suite-sa-commit-0001"
    body = {"write_token": preview_data["write_context"]["write_token"], "request_key": key, "input": SAVE_ADOPT_INPUT}
    commit_resp = client.post(path + "/save-and-adopt", json=body)
    assert commit_resp.status_code == 200, commit_resp.get_json()
    committed = commit_resp.get_json()
    assert committed["result"] == "committed" and committed["replayed"] is False
    scenario_ref = committed["data"]["scenario_ref"]
    assert committed["data"]["official_plan"]["version"] == 2
    assert committed["data"]["official_plan"]["source_scenario_ref"] == scenario_ref

    # 同 request_key 幂等重放
    replay = client.post(path + "/save-and-adopt", json=body)
    assert replay.status_code == 200
    assert replay.get_json()["replayed"] is True
    assert replay.get_json()["data"]["scenario_ref"] == scenario_ref

    # 正式排程、方案、历史条目与采用历史一致
    sched = case.conn.execute(
        "SELECT machine_id, operator_id, start_time, end_time FROM Schedule WHERE version=2 AND op_id=?",
        (case.op_id,),
    ).fetchone()
    assert tuple(sched) == ("M2", "O2", "2026-09-09T13:00:00", "2026-09-09T16:00:00")
    assert read_scenario(case.conn, scenario_ref)["tasks"][0]["start"] == "2026-09-09T13:00:00"
    history, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        scenario_ref, status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    assert history["total_adoptions"] == 1
    assert history["items"][0]["adoption"]["declared_operator"] == SAVE_ADOPT_INPUT["declared_operator"]

    # 基于最新 V2 建新草稿拿合法写票，再停用 O2 触发 409 阻断，不得新增方案或版本
    draft_v2 = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="suite-sa-v2-create-01")
    path_v2 = DRAFT_BASE + draft_v2["draft_ref"]
    next_preview = client.post(
        path_v2 + "/save-and-adopt-preview", json={"expected_revision": draft_v2["revision"]}
    ).get_json()["data"]
    assert next_preview["validation"]["can_adopt"] is True and next_preview["write_context"]["write_token"]
    case.conn.execute("UPDATE Operators SET status='inactive' WHERE operator_id='O2'")
    case.conn.commit()
    before_blocked = snapshot(case.conn)
    blocked = client.post(
        path_v2 + "/save-and-adopt",
        json={
            "write_token": next_preview["write_context"]["write_token"],
            "request_key": "suite-sa-blocked-0001",
            "input": SAVE_ADOPT_INPUT,
        },
    )
    assert blocked.status_code == 409
    assert snapshot(case.conn) == before_blocked


def test_trial_validation_editable_conflict_resource_overlap_and_cascade(case):
    # 1. 未授权人员冲突仍可继续编辑并修复
    draft = create(case, official(case), key="suite-trial-val-0001")
    conflicted = changed(case, draft, operator="O1", key="suite-trial-val-chg01")
    assert "machine_authorization_missing" in {i["code"] for i in conflicted["validation"]["issues"]}
    assert conflicted["validation"]["constraints_status"] == "blocked"
    assert conflicted["tasks"][0]["edit_context"]["can_change"] is True
    fixed = changed(case, conflicted, machine="M2", operator="O2", key="suite-trial-val-chg02")
    assert fixed["validation"]["constraints_status"] == "valid"

    # 2. 同批多工序顺延（cascade_downstream=True）与跨批资源重叠拦截
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B2", quantity=1)
    op_b2 = case.operation("B2", seq=1, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op2,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T14:00:00",
            },
            {
                "op_id": op_b2,
                "machine_id": "M3",
                "operator_id": "O3",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T09:00:00",
            },
        ],
    )
    case.conn.commit()

    draft2 = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="suite-cascade-create01")
    t_b1_1 = next(t for t in draft2["tasks"] if t["batch_id"] == "B1" and t["sequence"] == 1)
    t_b2 = next(t for t in draft2["tasks"] if t["batch_id"] == "B2")
    outcome = trial_service(case.conn).change(
        draft2["draft_ref"],
        {
            "task_ref": t_b1_1["task_ref"],
            "start": "2026-09-09T10:00:00",
            "machine_ref": t_b1_1["machine_ref"],
            "operator_ref": t_b1_1["operator_ref"],
            "cascade_downstream": True,
        },
        draft2["write_context"]["write_token"],
        "suite-cascade-move-01",
    )
    assert outcome["ok"] is True
    after_cascade = read_draft(case.conn, draft2["draft_ref"])
    cascaded_2 = next(t for t in after_cascade["tasks"] if t["batch_id"] == "B1" and t["sequence"] == 2)
    assert cascaded_2["start"] >= "2026-09-09T13:00:00"
    assert next(t for t in after_cascade["tasks"] if t["batch_id"] == "B2")["start"] == t_b2["start"]
    assert len(after_cascade["change_history"]) == 1
    cascade_entry = after_cascade["change_history"][0]
    assert (cascade_entry["before"]["machine_code"], cascade_entry["before"]["operator_code"]) == ("M1", "O1")
    assert (cascade_entry["after"]["machine_code"], cascade_entry["after"]["operator_code"]) == ("M1", "O1")
    assert len(cascade_entry["cascaded"]) == 1
    cascaded_hist = cascade_entry["cascaded"][0]
    assert (cascaded_hist["before"]["machine_code"], cascaded_hist["before"]["operator_code"]) == ("M2", "O2")
    assert (cascaded_hist["after"]["machine_code"], cascaded_hist["after"]["operator_code"]) == ("M2", "O2")

    # 制造资源重叠（把 B2 拖到 M1/O1 10:00 与 B1 seq1 重叠）
    overlapped = trial_service(case.conn).change(
        after_cascade["draft_ref"],
        {
            "task_ref": t_b2["task_ref"],
            "start": "2026-09-09T10:00:00",
            "machine_ref": case.ref("machine", "M1"),
            "operator_ref": case.ref("operator", "O1"),
            "cascade_downstream": False,
        },
        after_cascade["write_context"]["write_token"],
        "suite-overlap-move-01",
    )
    assert overlapped["ok"] is True
    overlapped_view = read_draft(case.conn, draft2["draft_ref"])
    assert overlapped_view["validation"]["constraints_status"] == "blocked"
    assert overlapped_view["validation"]["issues"]


def test_trial_multi_scenario_and_stage_material_deferral(case):
    # 多方案保存独立 & 阶段待料不误报 trial_base_incomplete
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        b1_ref = case.ref("batch", "B1")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b1_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": case.ref("material", "STEEL"),
                            "required_quantity": 3,
                            "available_quantity": 0,
                            "operation_ref": _op_ref(case.conn, op2),
                            "arrivals": [],
                        }
                    ],
                }
            ),
        )

    accepted = case.accept(key="suite-partial-run-0001", settings=case.settings("B1", material_strategy="stage"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "partial"
    cand_ref = run["candidates"][0]["candidate_ref"]

    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="suite-partial-trial-01")
    assert len(draft["tasks"]) == 1
    assert not any(i["code"] == "trial_base_incomplete" for i in draft["validation"]["issues"])
    assert len(draft["unplanned_operations"]) == 1

    # 同一草稿先后保存两份独立方案并采用第二份
    s1 = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            draft["draft_ref"], {"name": "Scenario A"}, draft["write_context"]["write_token"], "suite-trial-ms-0001"
        ),
    )
    moved = changed(
        case,
        read_draft(case.conn, draft["draft_ref"]),
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="suite-trial-ms-chg01",
    )
    s2 = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            moved["draft_ref"], {"name": "Scenario B"}, moved["write_context"]["write_token"], "suite-trial-ms-0002"
        ),
    )
    assert s1["scenario_ref"] != s2["scenario_ref"]
    assert s1["tasks"][0]["start"] != s2["tasks"][0]["start"]

    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(s2["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked
    adopted = adopter.adopt(
        s2["scenario_ref"], checked["write_context"]["write_token"], "suite-trial-ms-adopt1", INTENT
    )
    assert adopted["result"] == "committed"


def test_trial_respects_paused_execution_segment_constraint(case):
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1440000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1_intent = _adopt_official_v1(case)
    assert (
        case.command(
            "create",
            case.task(1, case.op_id),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:00:00",
                "completed_quantity": 5,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": case.ref("machine", "M1"),
                "actual_operator_ref": case.ref("operator", "O1"),
            },
        )["result"]
        == "committed"
    )
    p1 = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 0)).register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "让急单", "declared_operator": "调度员"},
        request_key="suite-trial-pause-001",
    )
    assert p1["result"] == "committed"

    draft = create(case, v1_intent, key="suite-trial-pause-dr1")
    task = draft["tasks"][0]
    assert task["edit_context"]["pause_constraint"] is not None


def _delete_resource(conn, kind: str, ref: str, code: str) -> None:
    reader = WorkbenchResourceQueryService(conn, kind)
    domain = WorkbenchResourceService(conn, kind)
    with TransactionManager(conn).transaction(begin_immediate=True):
        preparation = reader.preparation(refs=(ref,), machine_authorizations=(kind == "machine"))
        checked = preparation.states(kind, (code,))[code]
        change = domain.prepare("delete", {}, checked, preparation)
        outcome = domain.apply_prepared(change, now=datetime(2026, 9, 9, 12, 0))
    assert outcome.result == "committed"


def test_trial_change_history_preserves_deleted_intermediate_resource_codes(case):
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M_TMP','Temp Lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_TMP','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O_TMP','Temp Operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O_TMP','M_TMP')")
    case.conn.commit()
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")
    m_tmp_ref, o_tmp_ref = case.ref("machine", "M_TMP"), case.ref("operator", "O_TMP")
    m2_ref, o2_ref = case.ref("machine", "M2"), case.ref("operator", "O2")

    draft = create(case, official(case), key="suite-hist-del-create")
    step1 = changed(
        case,
        draft,
        start="2026-09-09T12:00:00",
        machine="M_TMP",
        operator="O_TMP",
        key="suite-hist-del-step1",
    )
    step2 = changed(
        case,
        step1,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="suite-hist-del-step2",
    )

    with TransactionManager(case.conn).transaction(begin_immediate=True):
        OperatorMachineRepository(case.conn).remove("O_TMP", "M_TMP")
    _delete_resource(case.conn, "operator", o_tmp_ref, "O_TMP")
    _delete_resource(case.conn, "machine", m_tmp_ref, "M_TMP")

    reopened = read_draft(case.conn, step2["draft_ref"])
    saved = written_scenario(
        trial_service(case.conn),
        trial_service(case.conn).save(
            reopened["draft_ref"],
            {"name": "Saved after intermediate resource delete"},
            reopened["write_context"]["write_token"],
            "suite-hist-del-save",
        ),
    )

    for view in (reopened, saved):
        assert len(view["change_history"]) == 2
        assert m_tmp_ref not in {r["ref"] for r in view["resources"]["machines"]}
        assert o_tmp_ref not in {r["ref"] for r in view["resources"]["operators"]}
        first, second = view["change_history"]
        assert (
            first["before"]["machine_ref"],
            first["before"]["machine_code"],
            first["before"]["operator_ref"],
            first["before"]["operator_code"],
        ) == (m1_ref, "M1", o1_ref, "O1")
        assert (
            first["after"]["machine_ref"],
            first["after"]["machine_code"],
            first["after"]["operator_ref"],
            first["after"]["operator_code"],
        ) == (m_tmp_ref, "M_TMP", o_tmp_ref, "O_TMP")
        assert (
            second["before"]["machine_ref"],
            second["before"]["machine_code"],
            second["before"]["operator_ref"],
            second["before"]["operator_code"],
        ) == (m_tmp_ref, "M_TMP", o_tmp_ref, "O_TMP")
        assert (
            second["after"]["machine_ref"],
            second["after"]["machine_code"],
            second["after"]["operator_ref"],
            second["after"]["operator_code"],
        ) == (m2_ref, "M2", o2_ref, "O2")
